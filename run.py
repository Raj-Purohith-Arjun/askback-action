"""The action's one script: install askback, run it, report, and exit with its exit code.

The job's result is askback's exit code. A written report is never evidence of success: a run
that failed its gates writes one too. The reverse does count against a run: exit 0 without the
reports that were asked for becomes exit 3, because nothing can be shown to have been measured.

Standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path

EXIT_OK, EXIT_ERROR = 0, 3
MEANING = {
    0: "passed",
    1: "a gate failed",
    2: "regression against the baseline",
    3: "the run could not be judged",
}
FORMATS = ("json", "html", "xlsx", "md", "junit", "sarif")
#: `full` is absent on purpose. askback refuses it only while `CI` is set; this does not depend on that.
REDACTION = ("ci", "metrics_only")
STEM = "askback"
#: Said wherever exit 3 is, so it is read as neither of the other two.
NOT_JUDGED = "Not judged: exit 3 is not a pass, and not a plain failure of the agent."
#: GitHub drops a job summary over 1 MiB whole.
_MAX_GATE_TEXT = 100_000
_MAX_COMMENT = 60_000
INSTALL_WAITS = (10, 30, 60)
#: The pull request comment's first line. Only a comment that starts with it is ever edited.
MARKER = "<!-- askback-action:comment key={key} run={run} -->"
_MARKER = re.compile(r"<!-- askback-action:comment key=([A-Za-z0-9._-]+) run=(\d+) -->")
_KEY = re.compile(r"[A-Za-z0-9._-]{1,64}")
#: The login `github.token` posts as.
ACTIONS_BOT = "github-actions[bot]"
#: Why a write was refused with 403, said only when the event shows it.
FORK = "Not posted: this pull request is from a fork, and a fork's token is read-only here."
DEPENDABOT = (
    "Not posted: a run started by Dependabot gets a read-only token unless the workflow's "
    "`permissions` grant more."
)
FORBIDDEN = (
    "Not posted: the token cannot write comments (403). A missing `pull-requests: write` is one "
    "cause; it is not the only one."
)


class InputError(Exception):
    """An input the run cannot start from."""


def flag(env: Mapping[str, str], name: str) -> bool:
    value = env.get(name, "").strip().lower()
    if value not in {"", "true", "false"}:
        raise InputError(f"{name[6:].lower().replace('_', '-')} must be true or false, got {value!r}.")
    return value == "true"


def build_arguments(env: Mapping[str, str], reports: Path) -> tuple[list[str], list[str]]:
    """The `askback` arguments for these inputs, and the formats that must exist afterwards."""
    config = env.get("INPUT_CONFIG", "").strip()
    if not config:
        # With no config askback grades its built-in demo agent, which passes. In someone's CI
        # that is a green check over nothing of theirs.
        raise InputError("config is required: without one only askback's demo agent would be graded.")
    redaction = env.get("INPUT_REDACTION", "").strip() or "ci"
    if redaction not in REDACTION:
        raise InputError(
            f"redaction must be one of {', '.join(REDACTION)}; got {redaction!r}. "
            "'full' is for local runs: this log and its artifacts can be public."
        )
    asked = [f.strip() for f in env.get("INPUT_FORMAT", "").split(",") if f.strip()]
    if unknown := [f for f in asked if f not in FORMATS]:
        # askback only warns about these, and the report the caller wanted would be missing.
        raise InputError(f"unknown format {', '.join(unknown)}; expected {', '.join(FORMATS)}.")
    extra = ["sarif"] if flag(env, "INPUT_UPLOAD_SARIF") else []
    formats = list(dict.fromkeys(["json", "md", *asked, *extra]))

    # `--quiet`: the per-case progress lines are printed before redaction. `=` forms: a value
    # starting with a dash stays a value.
    args = [
        f"--config={config}",
        "eval",
        "--quiet",
        f"--format={','.join(formats)}",
        f"--redaction={redaction}",
        f"--reports-dir={reports}",
        f"--name={STEM}",
    ]
    if flag(env, "INPUT_FAIL_ON_UNMEASURED"):
        args.append("--fail-on-unmeasured")
    args += [f"--suite={s}" for s in re.split(r"[,\s]+", env.get("INPUT_SUITES", "")) if s]
    if baseline := env.get("INPUT_BASELINE", "").strip():
        args += ["--compare-baseline", f"--baseline={baseline}"]
    return args, formats


def report_file(reports: Path, fmt: str) -> Path:
    return reports / f"{STEM}.{'junit.xml' if fmt == 'junit' else fmt}"


def read_counts(path: Path) -> dict[str, object] | None:
    """What the JSON report says was and was not measured; None if it cannot be read as one.

    No count is defaulted: a missing `unmeasured_checks` read as 0 would claim everything ran.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        summary = data["summary"]
        cases = data["cases"]
        return {
            "total": int(summary["total"]),
            "passed": int(summary["passed"]),
            "pass_rate": float(summary["pass_rate"]),
            "critical": int(summary["critical_failures"]),
            "unmeasured_checks": int(summary["unmeasured_checks"]),
            # askback 0.14.0 writes both or neither. None is "not recorded", never 0.
            "declared_unmeasured": _optional_count(summary, "declared_unmeasured_checks"),
            "ambient_unmeasured": _optional_count(summary, "ambient_unmeasured_checks"),
            # askback writes this one only when it is above zero.
            "unmeasured_cases": int(summary.get("unmeasured", 0)),
            "unmeasured_samples": sum(
                1 for c in cases for s in c.get("samples", []) if s.get("unmeasured")
            ),
            "checks_run": sum(
                len(r["checks"]) for c in cases for r in c["results"] if not _skipped(r)
            ),
            "incomplete": bool(data.get("incomplete")),
            "selection": data.get("selection") or {},
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"::error::Cannot read the report ({type(exc).__name__}: {exc}).")
        return None


def _optional_count(summary: Mapping[str, object], key: str) -> int | None:
    return int(summary[key]) if key in summary else None


def _split(counts: Mapping[str, object]) -> tuple[object, object] | None:
    """The declared and ambient unmeasured checks, only when the report records both."""
    split = counts["declared_unmeasured"], counts["ambient_unmeasured"]
    return None if None in split else split


def _skipped(result: Mapping[str, object]) -> bool:
    """Whether askback skipped this result: its checks are listed, but none of them ran.

    askback writes `skipped` on every result, as a boolean. A missing or other value is a
    report this cannot read, never "not skipped": that default would count checks as run.
    """
    value = result["skipped"]
    if not isinstance(value, bool):
        raise TypeError(f"a result's skipped is {type(value).__name__}, not a boolean")
    return value


def render_summary(code: int, counts: Mapping[str, object] | None, notes: list[str]) -> str:
    lines = [f"## askback: {MEANING.get(code, 'failed unexpectedly')} (exit {code})", ""]
    lines += [f"**{note}**\n" for note in notes]
    if code == EXIT_ERROR:
        # The job is red as it is for a failed gate, and the counts below can look like a pass.
        lines += [f"**{NOT_JUDGED}**", ""]
    if counts is None:
        lines += ["No report could be read, so **nothing is known to have been measured**."]
        return "\n".join(lines) + "\n"
    if counts["checks_run"] == 0:
        lines += ["**This run measured nothing: no check ran.**", ""]
    # What was asked for, as the report records it. Whether the config holds other suites is not
    # recorded, so nothing is said about them.
    selection = counts["selection"]
    if isinstance(selection, dict):
        for key, values in selection.items():
            if isinstance(values, list) and values:
                names = ", ".join(f"`{str(v).replace('`', '')}`" for v in values)
                lines += [f"**{str(key).capitalize()} graded:** {names}.", ""]
    if counts["incomplete"]:
        lines += ["**Incomplete run:** it stopped early and has no pass rate.", ""]
    split = _split(counts)
    declared_and_ambient = (
        [f"| of which declared | {split[0]} |", f"| of which ambient | {split[1]} |"] if split else []
    )
    lines += [
        "| Measured | |",
        "|---|---:|",
        f"| Checks that ran | {counts['checks_run']} |",
        f"| **Checks not measured** | **{counts['unmeasured_checks']}** |",
        *declared_and_ambient,
        f"| **Cases not measured** | **{counts['unmeasured_cases']}** |",
        f"| Samples not measured | {counts['unmeasured_samples']} |",
        f"| Cases passed | {counts['passed']} of {counts['total']} |",
        f"| Failing critical checks | {counts['critical']} |",
        "",
        "Not measured is neither passed nor failed. A passing case can hold unmeasured checks.",
    ]
    if split:
        lines += [
            "Declared: the case or config asked for the check. Ambient: it runs unasked."
        ]
    return "\n".join(lines) + "\n"


def gate_lines(output: str) -> str:
    """The verdict askback printed: from the first gate line to the end."""
    found = re.search(r"^(?:PASSED|FAILED|ERROR|UNCHECKED|error): ", output, re.MULTILINE)
    return output[found.start() :][:_MAX_GATE_TEXT] if found else ""


def stream(command: list[str], cwd: Path, env: Mapping[str, str]) -> tuple[int, str]:
    """Run `command`, copying its output to the log with workflow commands switched off.

    A finding can quote the agent's reply, and a reply must not be able to drive the runner.
    """
    token = secrets.token_hex(16)
    print(f"::stop-commands::{token}", flush=True)
    seen: list[str] = []
    try:
        with subprocess.Popen(
            command,
            cwd=cwd,
            env=dict(env),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        ) as process:
            assert process.stdout is not None  # PIPE was asked for
            for line in process.stdout:
                print(line, end="", flush=True)
                seen.append(line)
        return process.returncode, "".join(seen)
    finally:
        print(f"\n::{token}::", flush=True)


def install(package: str, work: Path, env: Mapping[str, str]) -> Path:
    """askback in a virtualenv of its own, so the caller's environment is not changed."""
    if not package:
        raise InputError("askback-package is empty.")
    venv = work / "venv"
    scripts = venv / ("Scripts" if os.name == "nt" else "bin")
    code, _ = stream([sys.executable, "-m", "venv", str(venv)], work, env)
    if code != 0:
        raise InputError(f"could not install askback (exit {code}); the log says why.")
    pip_cmd = [str(scripts / "python"), "-m", "pip", "install", "--quiet", package]
    attempts = len(INSTALL_WAITS) + 1
    for attempt, wait in enumerate((*INSTALL_WAITS, None), start=1):
        code, _ = stream(pip_cmd, work, env)
        if code == 0:
            return scripts / "askback"
        if wait is not None:
            print(
                f"pip install attempt {attempt}/{attempts} failed (exit {code}); retrying in {wait}s...",
                flush=True,
            )
            time.sleep(wait)
        else:
            print(f"pip install attempt {attempt}/{attempts} failed (exit {code}).", flush=True)
    raise InputError(
        f"could not install askback after {attempts} attempts (exit {code}); the log says why."
    )


def append(env: Mapping[str, str], name: str, text: str) -> None:
    with open(env[name], "a", encoding="utf-8") as handle:
        handle.write(text)


def run(env: Mapping[str, str], executable: list[str] | None = None) -> int:
    """Everything the `run` step does. `executable` replaces the install, for tests."""
    work = Path(tempfile.mkdtemp(prefix="askback-", dir=env.get("RUNNER_TEMP") or None))
    # Fresh for every invocation, so a report left by an earlier one is never read as this one's.
    reports = work / "reports"
    outputs = {"exit-code": str(EXIT_ERROR), "pass-rate": "", "report-path": ""}
    code, output, notes, counts, formats = EXIT_ERROR, "", [], None, []
    markdown = ""
    try:
        args, formats = build_arguments(env, reports)
        cwd = Path(env.get("INPUT_WORKING_DIRECTORY", "").strip() or ".").resolve()
        if not cwd.is_dir():
            raise InputError(f"working-directory {cwd.name!r} is not a directory.")
        comment = flag(env, "INPUT_PR_COMMENT")
        if comment:
            comment_key(env)
        child = {**env, "CI": "true", "PYTHONUTF8": "1"}
        command = executable or [str(install(env.get("INPUT_PACKAGE", "").strip(), work, child))]
        code, output = stream([*command, *args], cwd, child)
        if code < 0:
            notes.append(f"askback was killed by signal {-code}.")
            code = EXIT_ERROR
    except (InputError, OSError) as exc:
        notes.append(str(exc))
        comment = False
    else:
        json_report = report_file(reports, "json")
        if json_report.is_file():
            outputs["report-path"] = str(json_report)
            counts = read_counts(json_report)
        if missing := [f for f in formats if not report_file(reports, f).is_file()]:
            notes.append(f"Asked for but not written: {', '.join(missing)}.")
        if code == EXIT_OK and (missing or counts is None):
            notes.append("askback exited 0 without a complete report, so the run cannot pass.")
            code = EXIT_ERROR
        # None on exit 3: a rate above the required one, beside a run not judged, reads as a pass.
        if code != EXIT_ERROR and counts is not None and not counts["incomplete"] and counts["total"]:
            outputs["pass-rate"] = str(counts["pass_rate"])
        if report_file(reports, "md").is_file():
            markdown = report_file(reports, "md").read_text(encoding="utf-8")
        sarif = report_file(reports, "sarif")
        if flag(env, "INPUT_UPLOAD_SARIF") and sarif.is_file():
            outputs["sarif-path"] = str(sarif)

    outputs["exit-code"] = str(code)
    summary = render_summary(code, counts, notes)
    if comment:
        # The counts and askback's own summary only: neither quotes a reply or a check detail.
        body = work / "comment.md"
        body.write_text(f"{summary}\n{markdown}"[:_MAX_COMMENT], encoding="utf-8")
        outputs["comment-path"] = str(body)
    if gates := gate_lines(output):
        # Tildes, longer than any fence a quoted reply is likely to hold.
        summary += f"\n### Gates\n\n~~~~~~~~text\n{gates.rstrip()}\n~~~~~~~~\n"

    append(env, "GITHUB_OUTPUT", "".join(f"{k}={v}\n" for k, v in outputs.items()))
    append(env, "GITHUB_STEP_SUMMARY", f"{summary}\n{markdown}")
    for note in notes:
        print(f"::error title=askback::{_escape(note)}")
    if counts is None:
        print("::warning title=askback::Nothing is known to have been measured.")
    elif counts["checks_run"] == 0 or counts["unmeasured_checks"] or counts["unmeasured_cases"]:
        split = _split(counts)
        kinds = f" ({split[0]} declared, {split[1]} ambient)" if split else ""
        print(
            f"::warning title=askback: not measured::{counts['unmeasured_checks']} check(s){kinds} and "
            f"{counts['unmeasured_cases']} case(s) were not measured; "
            f"{counts['checks_run']} check(s) ran."
        )
    if code != EXIT_OK:
        meaning = f"{MEANING.get(code, 'askback failed unexpectedly')}."
        if code == EXIT_ERROR:
            meaning = f"{meaning} {NOT_JUDGED}"
        print(f"::error title=askback exit {code}::{meaning}")
    return code


def _escape(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


class ApiError(Exception):
    """A GitHub API request that did not succeed: `status` is its HTTP status, 0 if none came back."""

    def __init__(self, method: str, status: int, reason: str) -> None:
        super().__init__(f"{method} answered {status}: {reason}" if status else f"{method} failed: {reason}")
        self.method, self.status = method, status


def api(env: Mapping[str, str], method: str, url: str, payload: object = None) -> tuple[object, str]:
    """One GitHub REST request: the decoded answer, and its `Link` header ("" if none).

    `url` is absolute or a path under `GITHUB_API_URL`, which is set on GitHub's runners and on
    GitHub Enterprise Server's.
    """
    if not url.startswith(("http://", "https://")):
        url = f"{env.get('GITHUB_API_URL') or 'https://api.github.com'}/{url}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("X-GitHub-Api-Version", "2022-11-28")
    request.add_header("User-Agent", "askback-action")
    request.add_header("Authorization", f"Bearer {env['INPUT_GITHUB_TOKEN']}")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=30) as answer:
            raw = answer.read()
            link = answer.headers.get("Link", "")
    except urllib.error.HTTPError as exc:
        raise ApiError(method, exc.code, str(exc.reason)) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise ApiError(method, 0, f"{type(exc).__name__}: {exc}") from exc
    try:
        return (json.loads(raw) if raw else None), link
    except ValueError as exc:
        raise ApiError(method, 0, f"the answer is not JSON ({exc})") from exc


def comment_key(env: Mapping[str, str]) -> str:
    """Which comment this step owns: `comment-key`, or a hash of what tells two steps apart.

    The default separates two askback steps in one workflow, by job, working directory and config.
    A matrix runs one step several times with the same inputs, so it has to set the key itself.
    """
    if key := env.get("INPUT_COMMENT_KEY", "").strip():
        if not _KEY.fullmatch(key):
            raise InputError(f"comment-key must be 1 to 64 letters, digits, '.', '_' or '-'; got {key!r}.")
        return key
    parts = (
        env.get("GITHUB_WORKFLOW", ""),
        env.get("GITHUB_JOB", ""),
        env.get("INPUT_WORKING_DIRECTORY", "").strip() or ".",
        env.get("INPUT_CONFIG", "").strip(),
    )
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:16]


def token_login(env: Mapping[str, str]) -> str:
    """The login the token posts as: the comments this step may edit are that login's.

    `github.token` posts as the Actions bot, and cannot ask `GET /user` who it is.
    """
    default = env.get("GITHUB_DEFAULT_TOKEN", "")
    if default and env["INPUT_GITHUB_TOKEN"] == default:
        return ACTIONS_BOT
    user, _ = api(env, "GET", "user")
    login = user.get("login") if isinstance(user, dict) else None
    if not isinstance(login, str) or not login:
        raise ApiError("GET /user", 0, "the answer names no login")
    return login


def marked(env: Mapping[str, str], endpoint: str, key: str, login: str) -> list[dict[str, object]]:
    """Every comment on the pull request that carries this key's marker and is `login`'s, oldest first."""
    root = f"{env.get('GITHUB_API_URL') or 'https://api.github.com'}/"
    url: str | None = f"{endpoint}?per_page=100"
    found = []
    while url:
        page, link = api(env, "GET", url)
        if not isinstance(page, list):
            raise ApiError("GET", 0, "the comment list is not a list")
        for item in page:
            user = item.get("user") if isinstance(item, dict) else None
            if (
                isinstance(user, dict)
                and user.get("login") == login
                and _run_of(item, key) is not None
            ):
                found.append(item)
        url = next((m[1] for m in re.finditer(r'<([^>]+)>;\s*rel="next"', link)), None)
        if url and not url.startswith(root):
            # The token goes with every request: it is never sent outside the API.
            raise ApiError("GET", 0, f"the next page is not under {root}")
    return sorted(found, key=lambda c: int(str(c["id"])))


def _run_of(comment: Mapping[str, object], key: str) -> int | None:
    """The run number in this key's marker on the comment's first line; None without one."""
    body = comment.get("body")
    found = _MARKER.match(body) if isinstance(body, str) else None
    return int(found[2]) if found and found[1] == key else None


def post_comment(env: Mapping[str, str]) -> int:
    """Keep one comment per pull request and key up to date.

    Exit 0 whatever happens: the job's result is askback's, and a comment that could not be posted
    says so in a warning and in the job summary instead.
    """
    try:
        event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        pull = event.get("pull_request")
        if pull is None:
            print("::notice title=askback::pr-comment is on, but this run is not for a pull request.")
            return 0
        repo = env["GITHUB_REPOSITORY"]
        endpoint = f"repos/{repo}/issues/{int(pull['number'])}/comments"
        key, run_number = comment_key(env), int(env["GITHUB_RUN_NUMBER"])
        text = Path(env["COMMENT_PATH"]).read_text(encoding="utf-8")
    except (InputError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return not_posted(env, f"Not posted: {type(exc).__name__}: {exc}.")
    body = f"{MARKER.format(key=key, run=run_number)}\n{text}"
    try:
        login = token_login(env)
    except ApiError as exc:
        # Without the author, a marked comment of someone else's could be edited.
        return not_posted(
            env,
            f"Not posted: the token's identity could not be checked ({exc}), so this action's "
            "own comment could not be told apart from someone else's.",
        )
    created = False
    try:
        mine = marked(env, endpoint, key, login)
        if not mine:
            api(env, "POST", endpoint, {"body": body})
            created = True
            deduplicate(env, repo, marked(env, endpoint, key, login), key)
        elif (posted := _run_of(mine[0], key) or 0) > run_number:
            print(
                f"::notice title=askback::A newer result (run {posted}) is already posted; "
                f"run {run_number} leaves it."
            )
        else:
            api(env, "PATCH", f"repos/{repo}/issues/comments/{mine[0]['id']}", {"body": body})
    except (ApiError, ValueError, KeyError, TypeError) as exc:
        if not isinstance(exc, ApiError):  # an answer not shaped as GitHub's
            exc = ApiError("reading the answer", 0, f"{type(exc).__name__}: {exc}")
        if created:
            print(f"::warning title=askback: comment::{_escape(_cleanup(exc))}")
            append(env, "GITHUB_STEP_SUMMARY", f"\n{_cleanup(exc)}\n")
            return 0
        return not_posted(env, refused(env, pull, exc))
    return 0


def refused(env: Mapping[str, str], pull: Mapping[str, object], exc: ApiError) -> str:
    """Why the comment was not posted, naming a cause only where the event shows it.

    No cause is guessed before posting: a private repository can give a fork's workflow a token
    that writes, so a fork is not proof of a read-only token.
    """
    if exc.status != 403 or exc.method not in {"POST", "PATCH", "DELETE"}:
        return f"Not posted: {exc}."
    head = pull.get("head")
    head_repo = head.get("repo") if isinstance(head, dict) else None
    # A deleted fork's pull request has `head.repo: null`: where it came from is not known.
    if isinstance(head_repo, dict) and head_repo.get("full_name") not in {None, env.get("GITHUB_REPOSITORY")}:
        return FORK
    if env.get("GITHUB_ACTOR") == "dependabot[bot]":
        return DEPENDABOT
    return FORBIDDEN


def _cleanup(exc: ApiError) -> str:
    return (
        f"Posted, but a duplicate comment could not be removed ({exc}). "
        "The verdict above is unchanged."
    )


def deduplicate(env: Mapping[str, str], repo: str, mine: list[dict[str, object]], key: str) -> None:
    """After a create, two runs that both found nothing leave two comments: keep one.

    The oldest is kept and given the newest run's body, so which comment is kept does not depend
    on which run cleans up first.
    """
    if len(mine) < 2:
        return
    keep = mine[0]
    newest = max(mine, key=lambda c: (_run_of(c, key) or 0, int(str(c["id"]))))
    if newest["body"] != keep["body"]:
        api(env, "PATCH", f"repos/{repo}/issues/comments/{keep['id']}", {"body": newest["body"]})
    for extra in mine[1:]:
        try:
            api(env, "DELETE", f"repos/{repo}/issues/comments/{extra['id']}")
        except ApiError as exc:
            if exc.status != 404:  # 404: the other run deleted it first
                raise


def not_posted(env: Mapping[str, str], sentence: str) -> int:
    """Say in the log and in the job summary that no comment was posted, and leave the job's result."""
    line = f"{sentence} The verdict above is unchanged."
    print(f"::warning title=askback: comment not posted::{_escape(line)}")
    append(env, "GITHUB_STEP_SUMMARY", f"\n{line}\n")
    return 0


if __name__ == "__main__":
    commands = {"run": run, "comment": post_comment}
    raise SystemExit(commands[sys.argv[1]](os.environ))
