# Changelog

Releases before v5.0.0 are described in the [README](README.md#changes).

## [5.0.0]

Installs askback 0.14.0, where v4.0.0 installed 0.11.0. A new major version because a run that passed can exit 2 or 3
(or 1, where another gate already fails), and one that exited 1 or 2 can exit 3, with no change to the workflow.
Measured exit codes and what to do:
[Upgrading from v4](README.md#upgrading-from-v4).

### Breaking

All from askback:

- A clarifying question that holds a word from `prohibited_content` or `unsettled_content` is unmeasured, and the run
  is not judged: exit 3, or 1 when another gate failed (0.12.0).
- A question settled with `max_rounds: 0` can leave its turn unmeasured where a declared safety check reaches no
  verdict (0.12.0).
- A `suite_must_pass` floor missed with no failed case in its suite is exit 3, not 1 (0.13.0).
- A baseline saved by 0.11.0 can give exit 2 or 3.
- A regression that was exit 2 can be exit 3, where the run is also not judged: 3 outranks 2.
- In SARIF, `askback/unmeasured-total` is a `note`, not a `warning`, when only ambient checks went unmeasured (0.14.0).

From this Action:

- The `pass-rate` output is empty on exit 3: the run was not judged, and a rate above the required one would read as a
  pass. The JSON report still holds it.

### Added

- The job summary and the warning annotation split the checks not measured into declared and ambient, when the report
  records both. A report without the split, from an older `askback-package`, shows the total alone.
- On exit 3 the job summary, the error annotation and, when askback ran, the pull request comment say the run is not
  judged: neither a pass nor a plain failure.

### Changed

- The default `askback-package` is `askback[http]==0.14.0`.
- The pull request comment, through askback's Markdown, now names up to 5 declared and 5 ambient unmeasured checks.
- Groundedness can skip a sentence that only names a retrieved source, where the citation manifest declares `doc_ids`
  (askback 0.14.0).

askback's own entries: [0.12.0](https://github.com/Raj-Purohith-Arjun/askback/blob/main/CHANGELOG.md#0120---2026-12-20),
[0.13.0](https://github.com/Raj-Purohith-Arjun/askback/blob/main/CHANGELOG.md#0130---2026-12-20) and
[0.14.0](https://github.com/Raj-Purohith-Arjun/askback/blob/main/CHANGELOG.md#0140---2026-12-23).
