---
description: Review a branch, committed diff or GitHub pull request with independent finders and checks by the other model family.
argument-hint: "[base..head | PR number]"
---

Use the bundled executable at "${CLAUDE_PLUGIN_ROOT}/scripts/review-verify".
The plugin path is substituted when this skill loads. Quote it and pass
user-provided paths and options as literal shell arguments.

Use the requested Git base and head. For a branch, compare it with its
intended base, for example `main..feature`. For a committed diff, pass
`--range BASE..HEAD` with its two refs or SHAs. The tool reviews the diff
from their merge base to the head, using a fresh checkout of that commit.
Ask for the intended refs if the request supplies only an uncommitted diff
or patch file. For a GitHub pull request, pass `--pr NUMBER` in place of
`--range`. This uses the GitHub CLI.

Run with Bash's `run_in_background: true`. On macOS, if Claude Code's Bash
sandbox is enabled, use Bash with `dangerouslyDisableSandbox: true` so the
bundled review runner can use launchd to track each agent's processes.
Claude Code still applies its normal permission checks, and the review
tool sets the agents' sandboxes.

```bash
"${CLAUDE_PLUGIN_ROOT}/scripts/review-verify" -C "/path/to/checkout" --range main..feature
```

Use `--context PATH` for relevant design docs or briefs and `--scope FILE`
to tell the finders what matters. Use absolute paths for context files
outside the reviewed commit. Preserve the default cross-family verification.
The default checks up to 10 groups of medium severity or higher. It lists
the rest as unchecked. The default review uses both Codex and Claude
allowances.

Read the Markdown report at the printed path when the background task
finishes. Include the reviewed head, the checked findings and their
verdicts, and any unchecked or failed checks. Exit 0 means complete,
1 partial or failed, 2 a setup error, and 130 interrupted. A partial or
interrupted run can still leave a report.
