---
name: claude-job
description: Run Claude Code as a background job from a brief or prompt, wait for its report, or list, steer, interrupt, stop or continue Claude jobs.
---

The executable is `../../scripts/claude-job`, a path relative to the folder that
holds this SKILL.md. Resolve it to an absolute path and run it with Python 3.9
or later. Quote it, and pass user-provided paths and messages as literal shell
arguments.

Run it outside the Codex sandbox (ask for escalated permissions): on macOS a
job starts through launchd, and Claude Code needs the network. The job's own
Claude sandbox is set by `-s`: `read-only` for inspection, `workspace-write`
for edits inside the checkout and any `--add-dir` folders, and
`danger-full-access` only when the user asks for it. A Claude job uses the
user's Claude login and allowance.

For a new job, use a unique label of up to 60 lowercase letters, digits and
hyphens. Give the user the label so they can refer to it later. Resolve the
checkout and brief to absolute paths:

```bash
python3 "/abs/path/to/scripts/claude-job" start update-parser -C "/path/to/checkout" \
  --brief "/path/to/brief.md" -s workspace-write
```

For instructions supplied as text, use `--prompt` in place of `--brief`. Pass
`-m MODEL` (for example `opus`, `sonnet` or `haiku`) and `--effort LEVEL`
(`low`, `medium`, `high`, `xhigh` or `max`) when requested. A new job uses
`CLAUDE_JOB_MODEL` or `opus`. The owner label comes from `--lead`,
`ARESX_LEAD` or `local`, in that order. Use the same owner label when
listing jobs.

To wait, run `wait LABEL --timeout 300 --json` and repeat it while it exits
with 3 (still running). Exit 0 means completed, 1 failed, 2 interrupted or
stopped. Read the report to summarize the result.

The job goes on while commands or subagents that Claude left in the
background run, and what Claude says about them is added to the report at the
end. It gives up after 600 seconds in which none of them started or ended and
no subagent took a step.
Pass `--background-wait SECONDS` to `start` or `continue` when the brief asks
for a longer command, such as a slow test suite. If `unfinished` in the `wait`
output isn't empty, those tasks were cut off while they ran or before Claude
had reported on them: tell the user, and don't report their work as done.

| Request | Arguments to pass to the executable |
| --- | --- |
| List jobs (Codex and Claude) | `list`, or `list --all` for all owner labels |
| See progress | `status LABEL` or `logs LABEL --tail 20` |
| Add to the running turn | `send LABEL "message"` or `send LABEL --file "/path/to/message.md"` |
| Queue a follow-up turn | `send LABEL --after "message"` |
| Replace the current direction | `redirect LABEL "message"` |
| Interrupt the turn | `interrupt LABEL` |
| Stop the job and its processes | `stop LABEL` |
| Continue the same conversation | `continue LABEL "message"`, then wait |
| Read a finished turn | `report LABEL` |

A message sent while a turn runs reaches Claude at its next tool result. If
Claude is already writing its final answer, the message is held and runs in a
turn of its own right after, together with any others held by then;
`status LABEL --json` shows which turn took it.
