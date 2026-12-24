"""What the action decides on its own. askback is replaced by a script that writes what it is
told to; the real one runs in `.github/workflows/test.yml`.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fake_github import FakeGitHub  # tests/, on the path when unittest discovers it

import run as action  # found through the path above

FAKE = """
import json, os, sys
from pathlib import Path
args = dict(a.split("=", 1) for a in sys.argv[1:] if "=" in a)
reports = Path(args["--reports-dir"])
reports.mkdir(parents=True)
for fmt in os.environ.get("FAKE_WRITES", "").split(","):
    if fmt == "json":
        (reports / "askback.json").write_text(os.environ["FAKE_REPORT"], encoding="utf-8")
    elif fmt:
        (reports / ("askback." + fmt)).write_text("fake " + fmt, encoding="utf-8")
print("FAILED: something" if os.environ["FAKE_EXIT"] != "0" else "PASSED: something")
sys.exit(int(os.environ["FAKE_EXIT"]))
"""


def report(
    checks: int = 2, unmeasured: int = 0, incomplete: bool = False, skipped_checks: int | None = None
) -> str:
    """A report shaped as askback writes it: every result carries `skipped` as a boolean."""
    results = [{"skipped": False, "checks": [{}] * checks}]
    if skipped_checks is not None:
        results.append({"skipped": True, "checks": [{}] * skipped_checks})
    data = {
        "summary": {
            "total": 4,
            "passed": 3,
            "pass_rate": 0.75,
            "critical_failures": 1,
            "unmeasured_checks": unmeasured,
        },
        "cases": [{"results": results}],
    }
    if incomplete:
        data["incomplete"] = {"reason": "budget"}
    return json.dumps(data)


class Run(unittest.TestCase):
    def go(
        self, exit_code: int = 0, writes: str = "json,html,md", body: str | None = None,
        **inputs: str
    ) -> tuple[int, dict[str, str], str, str]:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        work = Path(temp.name)
        fake = work / "fake.py"
        fake.write_text(FAKE, encoding="utf-8")
        env = {
            **action.os.environ,
            "RUNNER_TEMP": str(work),
            "GITHUB_OUTPUT": str(work / "output"),
            "GITHUB_STEP_SUMMARY": str(work / "summary"),
            "INPUT_CONFIG": "askback.yaml",
            "INPUT_SUITES": "",
            "INPUT_FORMAT": "json,html",
            "INPUT_REDACTION": "ci",
            "INPUT_BASELINE": "",
            "INPUT_UPLOAD_SARIF": "false",
            "INPUT_PR_COMMENT": "false",
            "INPUT_FAIL_ON_UNMEASURED": "false",
            "INPUT_WORKING_DIRECTORY": str(work),
            "FAKE_EXIT": str(exit_code),
            "FAKE_WRITES": writes,
            "FAKE_REPORT": report() if body is None else body,
            **{f"INPUT_{k.upper()}": v for k, v in inputs.items()},
        }
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            code = action.run(env, [sys.executable, str(fake)])
        outputs = dict(
            line.split("=", 1) for line in (work / "output").read_text("utf-8").splitlines()
        )
        return code, outputs, (work / "summary").read_text("utf-8"), log.getvalue()

    def test_a_failed_run_that_wrote_its_report_is_a_failure(self) -> None:
        for exit_code in (1, 2, 3):
            code, outputs, _, _ = self.go(exit_code)
            self.assertEqual(code, exit_code)
            self.assertEqual(outputs["exit-code"], str(exit_code))
            self.assertTrue(outputs["report-path"].endswith("askback.json"))

    def test_a_pass_reports_its_outputs(self) -> None:
        code, outputs, summary, _ = self.go(0)
        self.assertEqual((code, outputs["pass-rate"]), (0, "0.75"))
        self.assertIn("| Checks that ran | 2 |", summary)

    def test_exit_zero_with_no_report_does_not_pass(self) -> None:
        code, outputs, summary, _ = self.go(0, writes="")
        self.assertEqual((code, outputs["exit-code"], outputs["report-path"]), (3, "3", ""))
        self.assertEqual(outputs["pass-rate"], "")
        self.assertIn("nothing is known to have been measured", summary)

    def test_exit_zero_without_every_report_asked_for_does_not_pass(self) -> None:
        self.assertEqual(self.go(0, writes="json,md")[0], 3)

    def test_a_report_missing_its_unmeasured_count_is_not_read_as_zero(self) -> None:
        data = json.loads(report())
        del data["summary"]["unmeasured_checks"]
        code, outputs, summary, _ = self.go(0, body=json.dumps(data))
        self.assertEqual((code, outputs["pass-rate"]), (3, ""))
        self.assertNotIn("Checks not measured", summary)

    def test_the_unmeasured_count_reaches_the_summary_and_an_annotation(self) -> None:
        _, _, summary, log = self.go(0, body=report(unmeasured=7))
        self.assertIn("| **Checks not measured** | **7** |", summary)
        self.assertIn("::warning title=askback: not measured::7 check(s)", log)

    def test_exit_three_reads_as_neither_a_pass_nor_a_plain_failure(self) -> None:
        for exit_code in (0, 1, 2, 3):
            with self.subTest(exit_code):
                _, outputs, summary, log = self.go(exit_code)
                self.assertEqual(outputs["exit-code"], str(exit_code))
                said = action.NOT_JUDGED in summary, action.NOT_JUDGED in log
                self.assertEqual(said, (exit_code == 3, exit_code == 3))

    def test_a_run_that_was_not_judged_states_no_pass_rate(self) -> None:
        for exit_code, rate in ((0, "0.75"), (1, "0.75"), (2, "0.75"), (3, "")):
            with self.subTest(exit_code):
                _, outputs, _, _ = self.go(exit_code)
                self.assertEqual(outputs["pass-rate"], rate)
                self.assertTrue(outputs["report-path"])

    def test_the_comment_of_a_run_that_was_not_judged_says_so(self) -> None:
        _, outputs, _, _ = self.go(3, pr_comment="true")
        self.assertIn(action.NOT_JUDGED, Path(outputs["comment-path"]).read_text("utf-8"))

    def test_declared_and_ambient_unmeasured_checks_are_shown(self) -> None:
        data = json.loads(report(unmeasured=7))
        data["summary"].update(declared_unmeasured_checks=2, ambient_unmeasured_checks=5)
        _, _, summary, log = self.go(0, body=json.dumps(data))
        self.assertIn("| of which declared | 2 |\n| of which ambient | 5 |", summary)
        self.assertIn("7 check(s) (2 declared, 5 ambient) and", log)

    def test_a_split_the_report_does_not_record_is_not_shown_as_zero(self) -> None:
        for keys in ({}, {"declared_unmeasured_checks": 7}, {"ambient_unmeasured_checks": 7}):
            with self.subTest(keys):
                data = json.loads(report(unmeasured=7))
                data["summary"].update(keys)
                _, _, summary, log = self.go(0, body=json.dumps(data))
                self.assertNotIn("of which", summary)
                self.assertNotIn("declared", log)
                self.assertIn("| **Checks not measured** | **7** |", summary)

    def test_a_run_that_measured_nothing_says_so(self) -> None:
        _, _, summary, log = self.go(0, body=report(checks=0))
        self.assertIn("This run measured nothing", summary)
        self.assertIn("::warning title=askback: not measured", log)

    def test_checks_inside_a_skipped_result_did_not_run(self) -> None:
        code, _, summary, _ = self.go(0, body=report(checks=2, skipped_checks=3))
        self.assertEqual(code, 0)
        self.assertIn("| Checks that ran | 2 |", summary)

    def test_a_run_whose_every_result_was_skipped_measured_nothing(self) -> None:
        code, _, summary, log = self.go(0, body=report(checks=0, skipped_checks=3))
        self.assertEqual(code, 0)
        self.assertIn("This run measured nothing", summary)
        self.assertIn("| Checks that ran | 0 |", summary)
        self.assertIn("::warning title=askback: not measured", log)

    def test_a_result_without_its_skipped_flag_is_not_read_as_run(self) -> None:
        for flag in (None, "false", 0):
            with self.subTest(flag):
                data = json.loads(report())
                result = data["cases"][0]["results"][0]
                if flag is None:
                    del result["skipped"]
                else:
                    result["skipped"] = flag
                code, outputs, summary, _ = self.go(0, body=json.dumps(data))
                self.assertEqual((code, outputs["pass-rate"]), (3, ""))
                self.assertIn("nothing is known to have been measured", summary)

    def test_a_selection_names_what_was_requested_and_nothing_else(self) -> None:
        data = json.loads(report())
        data["selection"] = {"suites": ["smoke"]}
        summary = self.go(0, body=json.dumps(data))[2]
        self.assertIn("**Suites graded:** `smoke`.", summary)
        self.assertNotIn("Partial run", summary)
        data["selection"] = {"suites": ["a", "b"], "tags": ["fast"]}
        summary = self.go(0, body=json.dumps(data))[2]
        self.assertIn("**Suites graded:** `a`, `b`.", summary)
        self.assertIn("**Tags graded:** `fast`.", summary)

    def test_a_run_with_no_recorded_selection_names_none(self) -> None:
        for selection in (None, {}):
            with self.subTest(selection):
                data = json.loads(report())
                if selection is not None:
                    data["selection"] = selection
                summary = self.go(0, body=json.dumps(data))[2]
                self.assertNotIn("graded:**", summary)

    def test_an_incomplete_run_has_no_pass_rate(self) -> None:
        self.assertEqual(self.go(3, body=report(incomplete=True))[1]["pass-rate"], "")

    def test_refused_inputs_never_run(self) -> None:
        for inputs in (
            {"redaction": "full"},
            {"redaction": "FULL"},
            {"config": ""},
            {"format": "json,pdf"},
            {"upload_sarif": "yes"},
            {"pr_comment": "1"},
            {"fail_on_unmeasured": "yes"},
            {"pr_comment": "true", "comment_key": "a key -->"},
        ):
            with self.subTest(inputs):
                code, outputs, _, _ = self.go(0, **inputs)
                self.assertEqual((code, outputs["report-path"]), (3, ""))

    def test_askback_output_cannot_issue_workflow_commands(self) -> None:
        log = self.go(1)[3]
        token = re.search(r"::stop-commands::(\w+)", log)
        assert token
        inside = log[token.end() : log.index(f"::{token[1]}::")]
        self.assertIn("FAILED: something", inside)

    def test_sarif_and_comment_are_off_unless_asked(self) -> None:
        outputs = self.go(1, writes="json,html,md,sarif")[1]
        self.assertNotIn("sarif-path", outputs)
        self.assertNotIn("comment-path", outputs)

    def test_sarif_and_comment_when_asked(self) -> None:
        _, outputs, _, _ = self.go(
            1, writes="json,html,md,sarif", upload_sarif="true", pr_comment="true"
        )
        self.assertTrue(outputs["sarif-path"].endswith("askback.sarif"))
        self.assertIn("comment-path", outputs)


class Arguments(unittest.TestCase):
    def test_fail_on_unmeasured_is_askbacks_flag_and_off_by_default(self) -> None:
        env = {"INPUT_CONFIG": "c.yaml"}
        self.assertNotIn("--fail-on-unmeasured", action.build_arguments(env, Path("r"))[0])
        env["INPUT_FAIL_ON_UNMEASURED"] = "true"
        self.assertIn("--fail-on-unmeasured", action.build_arguments(env, Path("r"))[0])

    def test_redaction_defaults_to_ci_and_overrides_the_config(self) -> None:
        args, _ = action.build_arguments({"INPUT_CONFIG": "c.yaml"}, Path("r"))
        self.assertIn("--redaction=ci", args)
        self.assertNotIn("--compare-baseline", args)

    def test_suites_and_baseline(self) -> None:
        env = {"INPUT_CONFIG": "c.yaml", "INPUT_SUITES": "a, b\nc", "INPUT_BASELINE": "base.json"}
        args, _ = action.build_arguments(env, Path("r"))
        self.assertEqual([a for a in args if a.startswith("--suite")], ["--suite=a", "--suite=b", "--suite=c"])
        self.assertIn("--compare-baseline", args)
        self.assertIn("--baseline=base.json", args)


class Metadata(unittest.TestCase):
    def test_every_action_is_pinned_to_a_commit(self) -> None:
        for path in [ROOT / "action.yml", *(ROOT / ".github" / "workflows").glob("*.yml")]:
            for ref in re.findall(r"^\s*(?:- )?uses:\s*(\S+)", path.read_text("utf-8"), re.MULTILINE):
                if not ref.startswith("./"):
                    self.assertRegex(ref, r"@[0-9a-f]{40}$", path.name)

    def test_ci_tests_the_askback_release_the_action_installs(self) -> None:
        action_yml = (ROOT / "action.yml").read_text("utf-8")
        workflow = (ROOT / ".github/workflows/test.yml").read_text("utf-8")
        pinned = re.findall(r'default: "askback\[http\]==([\d.]+)"', action_yml)
        self.assertEqual(len(pinned), 1)
        self.assertEqual(re.findall(r"ref: [0-9a-f]{40} # askback v([\d.]+)", workflow), pinned)


    def test_the_comment_text_is_an_output(self) -> None:
        action_yml = (ROOT / "action.yml").read_text("utf-8")
        self.assertIn("  comment-path:\n", action_yml)
        self.assertIn("value: ${{ steps.run.outputs.comment-path }}", action_yml)


class LeakyAgent(unittest.TestCase):
    """The fixture CI's leak job runs. If its reply stopped carrying a value, that job's grep for
    the value would pass without having tested anything."""

    AGENT = ROOT / "tests" / "fixtures" / "leaky" / "agent.py"

    def test_its_reply_carries_every_value_the_job_looks_for(self) -> None:
        values = subprocess.run(
            [sys.executable, str(self.AGENT), "--values"], capture_output=True, text=True, check=True
        ).stdout.splitlines()
        self.assertEqual(len(values), 5)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        with subprocess.Popen([sys.executable, str(self.AGENT), str(port)]) as agent:
            try:
                reply = self._chat(port)
            finally:
                agent.terminate()
        for value in values:
            self.assertIn(value, reply)

    def test_no_secret_shaped_literal_is_committed(self) -> None:
        source = self.AGENT.read_text("utf-8")
        self.assertIsNone(re.search(r"sk-[A-Za-z0-9]{20,}|AKIA[A-Z0-9]{16}", source))

    @staticmethod
    def _chat(port: int) -> str:
        request = urllib.request.Request(f"http://127.0.0.1:{port}/chat", data=b'{"query": "hi"}')
        for _ in range(50):
            try:
                with urllib.request.urlopen(request, timeout=5) as answer:
                    return str(json.loads(answer.read())["reply"])
            except urllib.error.URLError:
                time.sleep(0.1)
        raise AssertionError("the leaky agent did not answer")

class Install(unittest.TestCase):
    def test_empty_package_raises_input_error(self) -> None:
        with mock.patch.object(action, "stream") as stream:
            with self.assertRaises(action.InputError):
                action.install("", Path("/tmp/work"), {})
            stream.assert_not_called()

    def test_venv_failure_does_not_retry(self) -> None:
        with (
            mock.patch.object(action, "stream", return_value=(1, "venv error")) as stream,
            mock.patch.object(action.time, "sleep") as sleep,
        ):
            with self.assertRaises(action.InputError):
                action.install("askback==0.2.2", Path("/tmp/work"), {})
            self.assertEqual(stream.call_count, 1)
            sleep.assert_not_called()

    def test_succeeds_on_first_attempt(self) -> None:
        with (
            mock.patch.object(action, "stream", return_value=(0, "")) as stream,
            mock.patch.object(action.time, "sleep") as sleep,
        ):
            exe = action.install("askback==0.2.2", Path("/tmp/work"), {})
            self.assertEqual(exe.name, "askback")
            self.assertEqual(stream.call_count, 2)
            sleep.assert_not_called()

    def test_succeeds_on_retry(self) -> None:
        results = [(0, ""), (1, "err1"), (1, "err2"), (1, "err3"), (0, "ok")]
        with (
            mock.patch.object(action, "stream", side_effect=results) as stream,
            mock.patch.object(action.time, "sleep") as sleep,
            contextlib.redirect_stdout(io.StringIO()) as log,
        ):
            exe = action.install("askback==0.2.2", Path("/tmp/work"), {})
            self.assertEqual(exe.name, "askback")
            self.assertEqual(stream.call_count, 5)
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [10, 30, 60])
            output = log.getvalue()
            self.assertIn("attempt 1/4 failed", output)
            self.assertIn("attempt 2/4 failed", output)
            self.assertIn("attempt 3/4 failed", output)

    def test_fails_after_all_attempts(self) -> None:
        results = [(0, ""), (1, "err1"), (1, "err2"), (1, "err3"), (1, "err4")]
        with (
            mock.patch.object(action, "stream", side_effect=results) as stream,
            mock.patch.object(action.time, "sleep") as sleep,
            contextlib.redirect_stdout(io.StringIO()) as log,
        ):
            with self.assertRaises(action.InputError) as ctx:
                action.install("askback==0.2.2", Path("/tmp/work"), {})
            self.assertIn("4 attempts", str(ctx.exception))
            self.assertEqual(stream.call_count, 5)
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [10, 30, 60])
            output = log.getvalue()
            for attempt in range(1, 5):
                self.assertIn(f"attempt {attempt}/4 failed", output)


#: A pull request from a branch of the repository the run is in.
SAME_REPO = {"number": 7, "head": {"repo": {"full_name": "owner/repo"}}}


def mark(key: str, run: int) -> str:
    return f"<!-- askback-action:comment key={key} run={run} -->"


class Comment(unittest.TestCase):
    """The comment step against a local fake of GitHub's comments API."""

    def post(
        self, api: FakeGitHub, pull: dict[str, object] | None = None, body: str = "the counts\n",
        **env: str,
    ) -> tuple[int, str, str]:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        work = Path(temp.name)
        event = {} if pull is None else {"pull_request": pull}
        (work / "event.json").write_text(json.dumps(event), encoding="utf-8")
        (work / "comment.md").write_text(body, encoding="utf-8")
        (work / "summary").write_text("", encoding="utf-8")
        values = {
            "GITHUB_API_URL": api.url,
            "GITHUB_EVENT_PATH": str(work / "event.json"),
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_STEP_SUMMARY": str(work / "summary"),
            "COMMENT_PATH": str(work / "comment.md"),
            "INPUT_GITHUB_TOKEN": "t0ken",
            "INPUT_COMMENT_KEY": "k1",
            "INPUT_CONFIG": "askback.yaml",
            "INPUT_WORKING_DIRECTORY": ".",
            "GITHUB_WORKFLOW": "test",
            "GITHUB_JOB": "unit",
            "GITHUB_RUN_NUMBER": "12",
            **env,
        }
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            code = action.post_comment(values)
        return code, log.getvalue(), (work / "summary").read_text("utf-8")

    def test_a_comment_is_created_on_the_pull_request(self) -> None:
        with FakeGitHub() as api:
            code, _, _ = self.post(api, {"number": 7})
        self.assertEqual(code, 0)
        [create] = api.state.writes()
        self.assertEqual((create.method, create.path), ("POST", "/repos/owner/repo/issues/7/comments"))
        self.assertEqual(create.authorization, "Bearer t0ken")
        self.assertEqual(create.body, {"body": f"{mark('k1', 12)}\nthe counts\n"})

    def test_not_a_pull_request_posts_nothing(self) -> None:
        with FakeGitHub() as api:
            code, log, _ = self.post(api, None)
        self.assertEqual(code, 0)
        self.assertEqual(api.state.requests, [])
        self.assertIn("not for a pull request", log)

    def test_an_unknown_token_identity_posts_nothing(self) -> None:
        with FakeGitHub() as api:
            api.state.user = None  # GET /user fails, as it can for a token that is not a user's
            api.state.add(f"{mark('k1', 3)}\nold", "someone-else")
            code, log, summary = self.post(api, {"number": 7})
        self.assertEqual(code, 0)
        self.assertEqual(api.state.writes(), [])
        self.assertIn("::warning title=askback: comment not posted::", log)
        self.assertIn("identity could not be checked", log)
        self.assertIn("identity could not be checked", summary)
        self.assertEqual(api.state.comments[0]["body"], f"{mark('k1', 3)}\nold")

    def test_the_default_token_is_the_actions_bot_without_asking_who_it_is(self) -> None:
        with FakeGitHub() as api:
            api.state.user = None
            api.state.add(f"{mark('k1', 3)}\nold", "github-actions[bot]")
            code, _, _ = self.post(api, {"number": 7}, GITHUB_DEFAULT_TOKEN="t0ken")
        self.assertEqual(code, 0)
        self.assertNotIn("/user", [r.path for r in api.state.requests])
        [update] = api.state.writes()
        self.assertEqual(update.method, "PATCH")

    def test_its_own_marked_comment_is_updated_not_appended(self) -> None:
        with FakeGitHub() as api:
            api.state.per_page = 2  # the marked comment is on the third page
            for n in range(4):
                api.state.add(f"chat {n}", "a-person")
            old = api.state.add(f"{mark('k1', 11)}\nold", "someone")
            code, _, _ = self.post(api, {"number": 7})
        self.assertEqual(code, 0)
        [update] = api.state.writes()
        self.assertEqual((update.method, update.path), ("PATCH", f"/repos/owner/repo/issues/comments/{old['id']}"))
        self.assertEqual(old["body"], f"{mark('k1', 12)}\nthe counts\n")
        self.assertEqual(len(api.state.comments), 5)

    def test_a_marked_comment_by_someone_else_is_never_edited(self) -> None:
        with FakeGitHub() as api:
            theirs = api.state.add(f"{mark('k1', 11)}\ntheirs", "a-person")
            code, _, _ = self.post(api, {"number": 7})
        self.assertEqual(code, 0)
        [create] = api.state.writes()
        self.assertEqual(create.method, "POST")
        self.assertEqual(theirs["body"], f"{mark('k1', 11)}\ntheirs")

    def test_another_keys_comment_is_left_alone(self) -> None:
        with FakeGitHub() as api:
            other = api.state.add(f"{mark('k2', 11)}\nother step", "someone")
            self.post(api, {"number": 7})
        self.assertEqual([r.method for r in api.state.writes()], ["POST"])
        self.assertEqual(other["body"], f"{mark('k2', 11)}\nother step")

    def test_an_older_run_leaves_a_newer_result(self) -> None:
        with FakeGitHub() as api:
            newer = api.state.add(f"{mark('k1', 13)}\nnewer", "someone")
            code, log, _ = self.post(api, {"number": 7})
        self.assertEqual(code, 0)
        self.assertEqual(api.state.writes(), [])
        self.assertIn("newer result (run 13) is already posted", log)
        self.assertEqual(newer["body"], f"{mark('k1', 13)}\nnewer")

    def test_two_runs_that_both_created_leave_one_comment(self) -> None:
        with FakeGitHub() as api:
            # Run 13 created between this run's list and its create.
            api.state.concurrent = [(f"{mark('k1', 13)}\nnewer", "someone")]
            code, _, _ = self.post(api, {"number": 7})
        self.assertEqual(code, 0)
        [kept] = api.state.comments
        self.assertEqual(kept["body"], f"{mark('k1', 13)}\nnewer")
        self.assertEqual([r.method for r in api.state.writes()], ["POST", "DELETE"])

    def test_a_next_page_outside_the_api_is_not_followed(self) -> None:
        with FakeGitHub() as elsewhere, FakeGitHub() as api:
            api.state.per_page = 1
            api.state.link_base = elsewhere.url
            api.state.add("chat", "a-person")
            api.state.add("chat", "a-person")
            self.post(api, {"number": 7})
        self.assertEqual(elsewhere.state.requests, [])
        self.assertEqual(api.state.writes(), [])

    def test_the_default_key_differs_per_step(self) -> None:
        keys = set()
        for config, job in (("a.yaml", "unit"), ("b.yaml", "unit"), ("a.yaml", "other")):
            env = {"INPUT_CONFIG": config, "GITHUB_JOB": job, "GITHUB_WORKFLOW": "test"}
            keys.add(action.comment_key(env))
        self.assertEqual(len(keys), 3)
        self.assertEqual(action.comment_key({"INPUT_COMMENT_KEY": "matrix-3.12"}), "matrix-3.12")

    def refused(self, pull: dict[str, object], status: int = 403, **env: str) -> tuple[str, FakeGitHub]:
        """Run the step with every write refused; return the job summary after asserting it was tried."""
        with FakeGitHub() as api:
            api.state.write_status = status
            code, log, summary = self.post(api, pull, **env)
        self.assertEqual(code, 0)
        self.assertEqual([r.method for r in api.state.writes()], ["POST"])  # it was attempted
        self.assertIn("::warning title=askback: comment not posted::", log)
        self.assertIn("The verdict above is unchanged.", summary)
        return summary, api

    def assert_only(self, summary: str, sentence: str | None) -> None:
        for each in (action.FORK, action.DEPENDABOT, action.FORBIDDEN):
            (self.assertIn if each == sentence else self.assertNotIn)(each, summary)

    def test_a_refused_post_from_a_fork_names_the_fork(self) -> None:
        pull = {"number": 7, "head": {"repo": {"full_name": "someone/repo"}}}
        self.assert_only(self.refused(pull)[0], action.FORK)

    def test_a_refused_post_started_by_dependabot_names_dependabot(self) -> None:
        summary, _ = self.refused(SAME_REPO, GITHUB_ACTOR="dependabot[bot]")
        self.assert_only(summary, action.DEPENDABOT)

    def test_a_refused_post_with_no_known_cause_guesses_none(self) -> None:
        self.assert_only(self.refused(SAME_REPO, GITHUB_ACTOR="a-person")[0], action.FORBIDDEN)

    def test_a_deleted_fork_is_not_called_a_fork(self) -> None:
        # GitHub sends `head.repo: null` once the fork is deleted: where it came from is unknown.
        pull = {"number": 7, "head": {"repo": None}}
        self.assert_only(self.refused(pull)[0], action.FORBIDDEN)

    def test_another_failed_post_names_its_status_and_no_cause(self) -> None:
        summary, _ = self.refused(SAME_REPO, status=500)
        self.assertIn("answered 500", summary)
        self.assert_only(summary, None)

    def test_an_unreachable_api_is_not_posted_and_exit_zero(self) -> None:
        with FakeGitHub() as api:
            pass  # stopped: nothing listens at api.url any more
        code, log, summary = self.post(api, SAME_REPO, GITHUB_DEFAULT_TOKEN="t0ken")
        self.assertEqual(code, 0)
        self.assertIn("::warning title=askback: comment not posted::Not posted: GET failed", log)
        self.assertIn("The verdict above is unchanged.", summary)

    def test_an_answer_not_shaped_as_githubs_is_not_posted_and_exit_zero(self) -> None:
        with FakeGitHub() as api:
            api.state.comments.append({"body": f"{mark('k1', 11)}\nno id", "user": {"login": "someone"}})
            code, log, _ = self.post(api, SAME_REPO)
        self.assertEqual(code, 0)
        self.assertEqual(api.state.writes(), [])
        self.assertIn("::warning title=askback: comment not posted::Not posted: reading the answer", log)

    def test_a_failed_cleanup_after_a_create_does_not_say_not_posted(self) -> None:
        with FakeGitHub() as api:
            api.state.concurrent = [(f"{mark('k1', 11)}\nolder", "someone")]
            api.state.delete_status = 403
            code, log, summary = self.post(api, SAME_REPO)
        self.assertEqual(code, 0)
        self.assertNotIn("Not posted", log + summary)
        self.assertIn("Posted, but", summary)


if __name__ == "__main__":
    unittest.main()
