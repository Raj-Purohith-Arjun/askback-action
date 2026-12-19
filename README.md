# askback-action

Runs [askback](https://github.com/Raj-Purohith-Arjun/askback) in a workflow and fails the job on
its exit code.

```yaml
- uses: Raj-Purohith-Arjun/askback-action@v3
  with:
    config: askback.yaml
```

Check your repository out first, and start the agent your config points at, or point it at a
deployed one. askback has been validated against very little real traffic: read its README's
Status table before relying on a green run.

## What passes and what fails

| Exit | Meaning | Job |
|---:|---|---|
| 0 | passed | green |
| 1 | a case or gate failed, or `fail-on-unmeasured` did | red |
| 2 | regression against `baseline` | red |
| 3 | could not be judged: bad config or input, install failed, reports missing | red |

A report being written says nothing about the result: a failed run writes one too.

**A green check is not "everything was checked".** The job summary states how many checks ran and
how many checks, cases and samples were not measured, and the run carries a warning when any were.
Not measured does not by itself fail the job: read the count, or set `fail-on-unmeasured: "true"`.

## Inputs

| Input | Default | |
|---|---|---|
| `config` | required | Without one askback would grade its own demo agent. |
| `suites` | all the config selects | Comma, space or newline separated. |
| `format` | `json,html` | `json,html,xlsx,md,junit,sarif`. `json` and `md` are always written. `xlsx` needs the `excel` extra in `askback-package`. |
| `redaction` | `ci` | `ci` or `metrics_only`. `full` is refused. Overrides the config. |
| `baseline` | none | A baseline file; a regression against it is exit 2. |
| `fail-on-unmeasured` | `false` | askback's `--fail-on-unmeasured`: exit 1 for a run that would pass with anything unmeasured. Needs askback 0.2.1 or later. |
| `upload-sarif` | `false` | Needs `security-events: write`; fails on a pull request from a fork. |
| `pr-comment` | `false` | One comment per pull request and `comment-key`, updated on each run. Needs `pull-requests: write`. Not posted on a fork's pull request when its token is read-only. |
| `comment-key` | a hash of workflow, job, `working-directory` and `config` | Keeps two askback steps' comments apart. A matrix must set it. |
| `github-token` | `github.token` | For the comment. |
| `working-directory` | `.` | Where askback runs. `config` and `baseline` are read from here; paths inside the config start at the config's folder. |
| `python-version` | `3.12` | For askback only; the job's Python is unchanged. |
| `askback-package` | `askback[http]==0.9.0` | What pip installs. |

`ci` redaction does **not** promise that a reply excerpt is free of internal content, and the log of
a public repository is public. Where the answer itself is sensitive, use `metrics_only`.

## The pull request comment

```yaml
permissions:
  contents: read
  pull-requests: write   # pr-comment: one comment, updated on each run
```

One comment per pull request and `comment-key`, found by a hidden marker and updated on each run.

The comment starts with a hidden marker that carries `comment-key` and the run number. A run
updates the marked comment posted by its own token's login, and never one posted by anyone else.
If an older run finishes after a newer one, it leaves the newer result in place. A token whose
login cannot be looked up (`GET /user` fails, as it does for a GitHub App's token) posts nothing,
and the log and job summary say so: it could not tell its own comment from someone else's.
`github.token` is recognised without the lookup. Comments from v2.2.0 and earlier carry no marker
and are left alone.

Two runs on one pull request at the same time can both create a comment. After a create, a run
lists the comments again, keeps the oldest marked one with the newest run's result in it, and
deletes the others. A `concurrency` group per pull request makes that rare:

```yaml
concurrency:
  group: askback-${{ github.event.pull_request.number || github.ref }}
```

If the comment cannot be posted (on a pull request from a fork, the token is usually read-only),
the job log and summary say so, and the job's result is askback's either way. On a refused write (403) the line names a cause
only when the run shows one: a pull request from a fork, or a run started by Dependabot.
Commenting on a fork's pull request is not supported: testing a fork's change under
`pull_request_target` would run the fork's code and config with a write token.

## Outputs

`exit-code`, `pass-rate` (0 to 1, empty when there is none), `report-path` (the JSON report, in
the runner's temporary directory) and `comment-path` (the pull request comment's text without its
marker line, set when `pr-comment` is `"true"` and askback ran, on a pull request or not). To keep the reports:

```yaml
- uses: Raj-Purohith-Arjun/askback-action@v3
  id: askback
  with:
    config: askback.yaml
- if: ${{ !cancelled() && steps.askback.outputs.report-path != '' }}
  uses: actions/upload-artifact@v7
  with:
    name: askback-report
    path: ${{ steps.askback.outputs.report-path }}
```

## Which askback

The default is askback 0.9.0 from PyPI. Do not go back to 0.1.0: checks in it passed without their
input. askback's dependencies are resolved at run time and are not pinned.

Linux runners are what CI tests.

## Upgrading from v2

`@v3` installs askback 0.9.0, where `@v2` stays at v2.3.1 and installs 0.8.1. The Action's inputs and
outputs are unchanged. What can change is the exit code, and **a run that passed can exit 3**.

A cross-conversation check is now unmeasured unless `{session_id}` is in `agent.request_template`.
This is a turn that checks for the run's `{{run.token}}` in a case that never sends it, such as
`memory-control` in askback's bundled smoke suite. An unmeasured case counts against the pass rate.
Measured on `suites: smoke` with a scripted agent, with no `{session_id}` in the template:

| The agent | `@v2` (0.8.1) | `@v3` (0.9.0) |
|---|---:|---:|
| passes, with one other case already unmeasured | 0 | **3** |
| the same, with `baseline` set and `suite_pass_rate: 0.5` | 0 | **2** |
| brings a code word from one conversation into another | 1 | 3 |
| sends no status, and repeats a figure from the question | 1 | 3 |

**To fix the first three rows, send askback's conversation id:** add `{session_id}` to
`agent.request_template`, under the key your agent reads a conversation id from. The check is then
graded again: the passing agent exits 0, and the one that carries the code word over exits 1. An
adapter of your own sets `sends_conversation_id = True` if it sends the id.

The last row is a different change. In a `no_answer` check that names invented terms, such as
`outside-any-source` in the smoke suite, a figure the question holds is no longer read as a claim
when the agent sends no status and its reply has no decline that askback recognises.

`askback init` and `askback scan` no longer accept a `2xx` with no reply text. The Action runs
neither, so this moves none of its exit codes. If you run them yourself, they try the next request
body, and `init` writes no config when no body gets a reply with text.

## Upgrading from v1

`@v2` installs askback 0.8.1 (0.7.0 in v2.3.0, 0.6.0 in v2.2.0, 0.5.1 in v2.1.1, 0.5.0 in v2.1.0, 0.4.1 before it), where `@v1` installed 0.2.2.
To go to `@v3`, read the section above too.
Three changes in askback can change what a workflow sees; `@v1` is untouched and keeps installing
0.2.2.

1. **Paths inside the config start at the config's folder**, not at `working-directory`. A config
   that is not in the project's root, with paths written from the root, needs them rewritten from
   its own folder, often with `../`. A suite that is not found is exit 3.
2. **A pass rate below the required rate with no failed case is exit 3, not 1.** If every case
   that missed was an error or unmeasured, askback reports "not judged" instead of a failure of
   the agent. One failed case keeps it exit 1.
3. **The report's `summary.failed` counts only failures.** Errored and unmeasured cases are counted
   separately (`errors`, `unmeasured`). A script reading `failed` as "did not pass" should use
   `total - passed`. The action itself does not read `failed`.

Two more breaking changes in askback 0.3.0 can reach a workflow; both are in its CHANGELOG. A
`response_mapping` now reads only the keys the config declares, and `response_mapping.text` is
required for the `http` and `socketio` adapters (exit 3 without it). And an undeclared
`side_effecting_tools` leaves that check unmeasured instead of failing it, so a run that was red
only on it can now exit 0; `fail-on-unmeasured: "true"` keeps it red.

## Changes

### v3.0.0

Installs askback 0.9.0, where v2.3.1 installed 0.8.1. A new major version because a run that passed
can exit 3 with no change to the workflow: see [Upgrading from v2](#upgrading-from-v2). The Action's
inputs and outputs are unchanged. What changed is in askback's
[0.9.0 CHANGELOG](https://github.com/Raj-Purohith-Arjun/askback/blob/main/CHANGELOG.md#090---2026-12-18).

### v2.3.1

Installs askback 0.8.1, where v2.3.0 installed 0.7.0. Its Markdown summary, which the comment
carries, now gives a sentence under each gate verdict saying why it decided, and labels a verdict
read from the reply's wording. A run narrowed by `suites` now names the suites requested,
"Suites graded: `smoke`.", where v2.3.0 said "Partial run: only a selection of the suites was
graded." even when the config had no other suite. The Action's inputs and outputs are unchanged.
One exit code can move: in askback's bundled smoke suite, three cases now read the reply's wording when the agent
sends no status, so a `suites: smoke` run that exited 3 under v2.3.0 can exit 1. What changed is
in askback's [0.8.0 and 0.8.1 CHANGELOG](https://github.com/Raj-Purohith-Arjun/askback/blob/main/CHANGELOG.md#081---2026-12-18).

### v2.3.0

Installs askback 0.7.0, where v2.2.0 installed 0.6.0; its Markdown summary, which the comment
carries, now lists the gate verdicts. `pr-comment` keeps one comment per pull request and
`comment-key`, updated on each run, where v2.2.0 added a new comment on every run. A comment that
cannot be posted is now a warning and a job-summary line, and no longer fails the job. New: the
`comment-key` input and the `comment-path` output. No input or output is renamed or removed.
One exit code can move: askback 0.7.0 refuses a CSV or XLSX suite with a filled `generated`
column (exit 3), which 0.6.0 loaded. What changed is in askback's
[0.7.0 CHANGELOG](https://github.com/Raj-Purohith-Arjun/askback/blob/main/CHANGELOG.md#070---2026-12-16).

### v2.2.0

Installs askback 0.6.0, where v2.1.1 installed 0.5.1. A failing `pip install` of askback is retried,
up to 4 attempts with 10, 30 and 60 s waits between them, thanks to @AKRASH-Nadeem (#3). The Action's
inputs, outputs and exit codes are unchanged. Verdicts can move: what changed is in askback's
[0.6.0 CHANGELOG](https://github.com/Raj-Purohith-Arjun/askback/blob/main/CHANGELOG.md#060---2026-12-15).

### v2.1.1

Installs askback 0.5.1, where v2.1.0 installed 0.5.0. The Action's inputs, outputs and exit codes
are unchanged. Verdicts can move toward fail: askback 0.5.1's leak checks read integers again, so a
reply that passed under v2.1.0 can fail, and the run's exit code with it. What changed is in the
0.5.1 Changed section of askback's
[CHANGELOG](https://github.com/Raj-Purohith-Arjun/askback/blob/main/CHANGELOG.md).

### v2.1.0

Installs askback 0.5.0, where v2.0.x installed 0.4.1. The Action's inputs, outputs and exit codes
are unchanged. Verdicts can move: askback 0.5.0 changes what some checks read, so the same agent
can pass or fail differently, and a run's exit code can change with them. What changed and in
which direction is in the Changed section of askback's
[CHANGELOG](https://github.com/Raj-Purohith-Arjun/askback/blob/main/CHANGELOG.md).

## Releasing

Push a `vX.Y.Z` tag. The release workflow runs the tests and then moves `vX` to it.
