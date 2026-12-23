---
name: review-verify
description: Review a branch, committed diff or GitHub pull request with independent finders and checks by the other model family.
---

The executable is `../../scripts/review-verify`, a path relative to the folder
that holds this SKILL.md. Resolve it to an absolute path and run it with
`/bin/sh`, which finds a Python 3.9 or later. Quote it, and pass user-provided paths and options as
literal shell arguments.

Run it outside the Codex sandbox (ask for escalated permissions): it starts
its agents through launchd on macOS, and they need the network. The review
tool sets the agents' own sandboxes. The default review uses both Codex and
Claude allowances.

Use the requested Git base and head. For a branch, compare it with its
intended base, for example `main..feature`. For a committed diff, pass
`--range BASE..HEAD` with its two refs or SHAs. The tool reviews the diff
from their merge base to the head, using a fresh checkout of that commit.
Ask for the intended refs if the request supplies only an uncommitted diff
or patch file. For a GitHub pull request, pass `--pr NUMBER` in place of
`--range`. This uses the GitHub CLI.

```bash
/bin/sh "/abs/path/to/scripts/review-verify" -C "/path/to/checkout" --range main..feature
```

A review can take many minutes. If a command may not run that long, start it
in the background with its output in a file, and read the file until the
report path appears.

Use `--context PATH` for relevant design docs or briefs and `--scope FILE` to
tell the finders what matters. Use absolute paths for context files outside
the reviewed commit. Preserve the default cross-family verification. The
default checks up to 10 groups of medium severity or higher and lists the
rest as unchecked.

Read the Markdown report at the printed path when the run finishes. Include
the reviewed head, the checked findings and their verdicts, and any unchecked
or failed checks. Exit 0 means complete, 1 partial or failed, 2 a setup
error, and 130 interrupted. A partial or interrupted run can still leave a
report.
