---
name: aresx-settings
description: Show the settings of the aresx row in Codex's status line (aresx jobs and Claude usage) and change the ones the person names. Use when the person types $aresx-settings or asks to see or change aresx settings.
---

The settings live in the aresx plugin's `settings` tool (its MCP server is
`aresx`). Don't edit the settings file yourself: the tool checks each value,
keeps the file's notes and says what changed.

1. Call `settings` with no arguments. It returns the settings report: the
   settings file, each setting by its name in words with its current value
   and its name in the file, the Claude accounts found, and any problems.
2. Show the person every setting as a short list: its name in words, its
   current value, and the other choices. The tool's description lists the
   choices; `claude_accounts` takes `name=folder` pairs, and the report names
   the accounts it found. Then any problems, in full. Leave out the usage
   readings and the jobs unless they ask. End by asking what to change.
3. When the person names a change in their own words, call `settings` with
   `setting` (the name in the file) and `value` (one of its choices, written
   exactly), one call per setting. Tell them what the tool says changed, or
   the reason it refused. The status line shows a change within a second.

If the person already named a change with `$aresx-settings`, skip the list and
make the change. If the `settings` tool isn't there, the aresx plugin's MCP
server isn't running in this window: say so, and that the settings file is
`~/.config/aresx/codex-statusline.conf` (one `name = value` per line).
