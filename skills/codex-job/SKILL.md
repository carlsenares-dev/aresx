---
description: Run a Codex job from a brief, wait for its result, or list, steer, interrupt, stop or continue existing Codex jobs.
argument-hint: "[start | list | send | redirect | interrupt | stop | continue | status | wait]"
---

Use the bundled executable at "${CLAUDE_PLUGIN_ROOT}/scripts/codex-job" for every
command below. The plugin path is substituted when this skill loads. Quote it
and pass user-provided paths and messages as literal shell arguments.

On macOS, if Claude Code's Bash sandbox is enabled, use Bash with
`dangerouslyDisableSandbox: true` so the job can start through launchd. This
uses Claude Code's normal permission checks. The job's own Codex sandbox is
set by `-s`. Use `read-only` for inspection and `workspace-write` for edits.

For a new job, use a unique label of up to 60 lowercase letters, digits and
hyphens. Give the user the label so they can refer to it in follow-ups. Resolve
the checkout and brief to absolute paths. Start the job with Bash's
`run_in_background: true` so its wait can finish without blocking requests
to steer or stop it:

```bash
"${CLAUDE_PLUGIN_ROOT}/scripts/codex-job" start update-parser -C "/path/to/checkout" \
  --brief "/path/to/brief.md" -s workspace-write --wait
```

For instructions supplied as text, use `--prompt` in place of `--brief`.
Pass `-m MODEL` and `--effort EFFORT` when requested. A new job uses
`CODEX_JOB_MODEL` or `gpt-6.2-sol` if no model is supplied. The owner label
comes from `--lead`, `ARESX_LEAD` or `local`, in that order. Use the same
owner label when listing jobs.

Follow the background task's completion notification to get the exit status
and report path. For a job already started, run `wait LABEL --json` in the
background. Exit 0 means completed, 1 means failed, 2 means interrupted or
stopped, and 3 means the wait timed out and the job is still running. Read
the report to summarize the result.

| Request | Arguments to pass to the bundled executable |
| --- | --- |
| List jobs | `list`, or `list --all` for all owner labels |
| See progress | `status LABEL` or `logs LABEL --tail 20` |
| Steer the active turn | `send LABEL "message"` or `send LABEL --file "/path/to/message.md"` |
| Queue a follow-up | `send LABEL --after "message"` |
| Replace the current direction | `redirect LABEL "message"` |
| Interrupt the turn | `interrupt LABEL` |
| Stop the job and its processes | `stop LABEL` |
| Continue on the saved thread | `continue LABEL "message" --wait` in the background |
| Read a finished turn | `report LABEL` |
