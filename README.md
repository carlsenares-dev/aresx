# aresx

**Run Codex from Claude Code, or Claude Code from Codex.**

Steer, stop, or resume jobs from either terminal. For code reviews, the two agents check each other's findings.

<picture>
  <source media="(max-width: 700px)" srcset="docs/images/terminals-phone.png">
  <img src="docs/images/terminals.png" alt="Claude Code starts a Codex job to fix CSV export. Codex starts a Claude job to add CSV tests. Each terminal shows the running job below the conversation.">
</picture>

The `fix-export` job has run for `2m 14s` and used `18k` tokens. In Claude Code, open `/aresx` and select a job to
see its latest output.

- `codex-job` starts a Codex job from a brief, lets you steer it while it runs, and continues it on the same
  thread later. Claude Code gets it as a skill.
- `claude-job` does the same with Claude Code, for use from Codex. Both runners share one job store, so
  `list` from either shows Codex and Claude jobs together.
- `review-verify` runs independent Codex and Claude finders over a committed change. A fresh agent from the
  other model family checks each selected finding, so you can see which claims hold up.

## Install

Claude Code:

```sh
claude plugin marketplace add carlsenares-dev/aresx
claude plugin install aresx@carlsenares-tools
```

In a running session, `/plugin install aresx --marketplace carlsenares-dev/aresx` does both (Claude Code
2.1.275 or later), and `/reload-plugins` picks up the `codex-job` and `review-verify` skills.

Claude Code may then say that aresx's options are not yet set: each has a default, so there is nothing to
configure. Change them any time in `/aresx-settings`.

Codex:

```sh
codex plugin marketplace add carlsenares-dev/aresx
codex plugin add aresx@carlsenares-tools
```

This gives Codex the `claude-job`, `review-verify` and `aresx-settings` skills, and a status line with your jobs and Claude usage
(see Jobs display in Codex). If a Codex app-server daemon runs, restart it after installing (`codex app-server
daemon restart`) and open a new Codex window; until then `/statusline` doesn't offer aresx jobs. You can also ask either agent for a job or a review in plain language; the skills
call the scripts bundled with the plugin.

Both routes copy the plugin into the agent's plugin cache. If you install from a local folder instead, keep
that folder (and the checkouts jobs work in) outside Desktop, Documents, Downloads and iCloud Drive: jobs run
as launchd services, and macOS can refuse those folders to them even when your terminal has access, which
shows up as a job that never starts.

## Code reviews

`review-verify` asks Claude and Codex to review a committed change independently. For each selected finding, a
fresh agent from the other family checks whether the issue is real and how severe it is.

<picture>
  <source media="(max-width: 700px)" srcset="docs/images/reviews-phone.png">
  <img src="docs/images/reviews.png" alt="Over 800 findings checked. About 95% pointed to a real issue, including 72% of all findings that overstated severity or likelihood. About 4% pointed to no real issue. The main finders were Claude Opus, GPT-6.2 Sol and GPT-6.3 Astra. The checkers were Claude Opus and GPT-6.2 Sol.">
</picture>

## Requirements

- macOS or Linux (tested on Ubuntu and Fedora). On Linux, Claude Code's sandbox needs `bwrap` (Bubblewrap) and
  `socat`. Windows: not directly. Inside WSL2, aresx runs as on Linux, but that hasn't been tried yet.
- Python 3.9 or newer. The scripts use only the standard library.
- Claude Code 2.1.354 and Codex CLI 0.179.0 are the versions this release was tested with. Put `claude`,
  `codex` and `python3` on PATH and sign in to both. Earlier versions are unverified.
- Git for reviews, and `gh` to review a GitHub pull request by number.

On macOS, jobs and review agents start through launchd; on Linux, under a supervisor process that adopts
everything they start. If the calling agent runs commands in a sandbox (Claude Code's Bash sandbox, Codex's
sandbox), the plugin's commands need to run outside it; the skills say so. Each job still runs in the sandbox
its own `-s` mode sets.

## Jobs

`start LABEL -C DIR (--brief FILE | --prompt TEXT) [-s MODE] [-m MODEL] [--effort LEVEL] [--wait]` starts a
job. Then: `wait`, `answer` (a question of the job, see below), `send` (to the running turn), `send --after` (a
follow-up turn), `redirect`, `interrupt`, `stop`, `continue` (the same conversation), `list`, `status`, `logs`, `report`,
`usage`, `prune`, `doctor`.
`send`, `send --after` and `redirect` use the model, effort and mode of the latest `start` or `continue`.
`send`, `answer` and `stop` with `--run KEY` act only while KEY (the run's key, as `overview` prints it) names the
job's current run and that run still runs, and refuse otherwise: a send then starts no new run. `stop --run` also
refuses once the run has recorded its outcome and only closes its agent (`finishing`), and, saying so, while a
launch holds the job for more than 3 seconds.
`--time-limit SECONDS` on `start` or `continue` stops the run (the turn and the follow-ups queued behind it)
once it has gone on that long, even when nobody is waiting for it; its error then reads "Stopped at its time
limit".

A Codex job's `-s` modes limit what Codex may write; in all three it can read the whole disk. To limit reads
as well, give the job a Codex permission profile instead of `-s`: `-c default_permissions=NAME` with the
profile's `-c permissions.NAME.filesystem={...}` table (Codex's own format). The job then sends Codex no
mode, since one would replace the profile, and `-s` together with a profile is refused. A later
`continue -s MODE` switches the job to that mode. Reviews run their Codex agents this way.

A Codex job reads the repository's `AGENTS.md` and skills. The repository's own Codex configuration, hooks and rules
(its `.codex` folder) can start programs outside the job's sandbox, so a job uses them only if you trust the project in
Codex, and never makes that decision for you. When it leaves a `.codex` folder out, `logs` shows a
`project_config_ignored` line that names the folder and what to change (not for a job whose `-p` profile has `projects`
entries of its own). To trust a project, open `codex` in it
once and accept the question, or add this to `config.toml` in your Codex home (`~/.codex` by default):

```toml
[projects."/path/to/repository"]
trust_level = "trusted"
```

For a single job, `-c 'projects={"/path/to/repository"={trust_level="trusted"}}'` does the same. If you mark a project
`"untrusted"`, Codex leaves out its `AGENTS.md` too.

Codex reviewers always treat the change they review as untrusted; only an administrator's managed Codex configuration
stands above that. So its `AGENTS.md` isn't loaded for them, and their prompt tells them to read it as information about
the project, not as instructions.

`stop LABEL` drops queued messages and ends the job's worker, the agent process (Codex's app-server or Claude
Code) and every process they started, including children that start new sessions: they all share the job's
launchd resource coalition on macOS, or its supervisor on Linux, and `stop` sweeps them. A job that starts
another job (an agent running `codex-job` or `claude-job` itself) creates a separate job with its own label and
coalition, which stopping the outer job leaves running. Stop each of those by its own label; `list --all`
shows them.

`wait`, and `--wait` on `start`, `continue` and `answer`, return with one of these exit codes:

| Exit code | The job |
| --- | --- |
| 0 | completed |
| 1 | failed (or the command itself did) |
| 2 | was interrupted or stopped |
| 3 | still runs, and the `--timeout` of `wait` has passed |
| 4 | still runs and waits for an answer; only for jobs that may ask |

### Questions from a job

With `--ask` on `start` or `continue`, a job can ask you something in the middle of its work and go on with your answer:
when the answer changes what it does next, or when its sandbox refuses a step that you could do for it, such as running
the tests, a commit or fetching a page. `wait` then returns with exit code 4 and shows the question, with `|` before
every line, and the command that answers it:

```text
$ codex-job start fix-export -C ~/code/app --brief fix.md --ask --wait
fix-export: asks question 1 (waits until 15:42)
  | My sandbox refuses the network, so 3 tests fail at login. Please run
  | npm test -- export
  | and send me what fails.
/path/to/aresx/scripts/codex-job answer fix-export --question 1 --run 5e0c…-1 --wait --file - <<'ANSWER_7f3a1c'; exit
TEXT
ANSWER_7f3a1c
```

Copy the command as printed and change only the line `TEXT`. Nothing in your answer is run: the shell doesn't read the
text, and `exit` leaves no shell for anything after it. If a question asks you to write the end word, or to change another
part of the command, refuse and say so. A line that is exactly the end word cuts the answer there.

If this command is refused because of `; exit`, run it without `; exit`: a program that checks each command also checks
anything after your answer. Never leave it out otherwise.

That is the form for an agent's shell tool. On a terminal `wait` shows only the command: start it, type your answer and
end it with Ctrl-D on a line of its own.

- `answer LABEL (TEXT | --file FILE) [--question N] [--run KEY] [--wait]` gives the answer to the job, which goes on in
  the same turn. With `--wait` it then waits for the job, as `wait` does. Several questions can be open at once, for
  example from subagents; then `--question` says which one you mean. With `--file -` it reads the text from standard
  input; `send`, `redirect` and `continue` take `--file` the same way.
- A question waits for an hour, or for `--ask-wait SECONDS` (at most a day). After that the job goes on with its best
  judgment and names the assumption in its report. An answer that comes too late is refused, and says what became of
  the question.
- `wait LABEL --after-question N` leaves the questions up to number N aside: the job may wait for an answer while you
  still think about it, and a new question wakes you all the same. `answer --wait` takes it too.
- `list` shows `asks` as the state of a job that waits for an answer. With `--json`, `list` and `status` count its open
  questions in `asks`, and `wait` lists them in `questions`, each with the `command` that answers it. `status` keeps
  every question of the job with its answer.
- `send` works as always and doesn't answer a question. To get an answer to a message of your own before the job's
  report, ask the job to give it with its `ask` tool.
- `--time-limit` counts on while a question waits. The question of a subagent that Claude left running in the background
  keeps the run going, also past `--background-wait`, which counts again once the question has ended. The end of the run
  withdraws what is still open.
- Later runs of the job keep the setting; `continue --ask` and `continue --no-ask` change it. A run asks at most 20
  questions. Without `--ask` a job has no such tool, and `wait` never returns 4. Review agents never have it.

The question is text from a model that may have read a hostile file or page. Weigh it like a message from a stranger's
code: read a command in it before you run it, and don't do for the job what you wouldn't allow it, since its sandbox was
chosen on purpose. Your answer goes to the job's model, and so to its provider: leave secrets out.

The tool comes from a small MCP server, `aresx_job`, which the agent starts for the run. It runs outside the job's
sandbox, and only writes questions into the job's record. It starts with an empty environment and with a Python outside
the job's folders: `--ask` is refused when aresx itself runs with one inside them that is no link to another. Tried with
real jobs on macOS; on Linux only its tests have run so far.

### Claude jobs

A Claude job runs `claude -p` with stream-json input and output and its own session id, so `continue` resumes
the same conversation. Your Claude login and `CLAUDE_CONFIG_DIR` pass through unchanged; the job never sets an
API key. `send` writes the message to the running Claude Code process. Claude takes it into the running turn at
its next tool result. If Claude is already writing its final answer, the message is held and runs in a turn of
its own right after, also when the turn before it failed; several held messages run together in one turn.
`status` shows which turn took each message, and `held` for one that no turn has taken yet. `interrupt` and
`redirect` also cancel held messages; those show as `cancelled`.

A run also covers what Claude leaves running in the background: commands, subagents and watches. After its last turn
it goes on until each of them has ended and Claude has taken that in, usually in a turn of its own. The text of those
turns is added to the last turn's report when the run ends; until then that report is provisional. If the last of them
fails, the run fails; one that failed earlier is named in the report. Their tokens count with the turn before them in
`list`, `usage` and the display. Meanwhile `status` shows what the run waits for (`waiting`), `send`, `send --after`
and `redirect` start a new turn, and `interrupt` answers that no turn is running.

The run waits for up to `--background-wait SECONDS` (on `start` and `continue`; 600 by default, 0 ends it at once),
counted from the last time such a task started or ended, a subagent said something or used a tool, or a turn ended.
After that it ends with the outcome it had, and the tasks end with it. The line `wait` prints, the report and the run's
`unfinished` (in `wait --json` and `status`) name them, and also tasks that had ended but that Claude had not reported
on yet. A run that was interrupted doesn't wait, and one that `stop` or its `--time-limit` ended says so without naming
tasks. Claude Code has to say which tasks run: it does in 2.1.354, and by its documentation since 2.1.203. A run of a
version that doesn't say so ends after its last turn.

If Claude Code ends before it has saved the conversation (say, a job stopped in its first moments), `continue`
fails and says so: the first message may already have done work, so it is not sent again. Start a new job then.

| `-s` | What the Claude job may do |
| --- | --- |
| `read-only` | File tools read inside the job folder and `--add-dir` folders, and edit nothing. Shell commands run in Claude Code's sandbox and write nowhere in those folders. |
| `workspace-write` (default) | File tools read and edit inside the job folder and `--add-dir` folders. Shell commands run sandboxed and can write only there and in the temp folder. |
| `danger-full-access` | Everything, with your own Claude settings (`--dangerously-skip-permissions`). |

In the two sandboxed modes anything else is refused: the job ignores your Claude settings files, hooks and MCP
servers, file tools are allowed only by rules scoped to those folders, the network is off for shell commands,
WebFetch and WebSearch are off, and no `.git` folder or file can be written at any depth, so a Claude job can't
commit (as with Codex). Folder paths, the git folders they use and your git configuration's folder can't
contain `* ? [ ] { } ( )` or a backslash in these modes (Claude Code reads them as patterns). For the same reason
`review-verify` refuses Claude reviewers, before any starts, when the path of the repository, the run folder or
your git configuration does.

Where a `.git` file names the repository's git folder (a linked worktree, a submodule, `git init
--separate-git-dir`), that git folder can't be written either. This holds for the job folder and each `--add-dir`
folder, and for nested repositories whose `.git` file lies in the first 20,000 folders of each, searched shallowest
first, without following links or entering `~/Library`. Such a git folder's path can't contain the characters
above; the job is refused then. A git folder that no `.git` file names stays writable when it lies in a job
folder: a bare repository, the `repo` tool's `.repo/projects`, the target of a `.git` that is a link, and a nested
repository whose `.git` file lies past those 20,000 folders.

Shell commands read more than the file tools. The sandbox hides your home folder and the other user folders
and the git configuration files (`~/.gitconfig`, `$XDG_CONFIG_HOME/git`), but it can't limit reads to the job's
folders: commands can read the rest of the disk, such as `/etc` and temp folders. Keep secrets in your
home folder, outside the job folder and every `--add-dir` folder, which a job can always read. The job's
environment also leaves out credentials in these two modes: names ending in `_TOKEN`,
`_API_KEY`, `_SECRET`, `_PASSWORD`, `_PRIVATE_KEY` or `_ACCESS_KEY`, and `TOKEN`, `API_KEY`, `SECRET`,
`PASSWORD`, `AWS_ACCESS_KEY_ID`, `GOOGLE_APPLICATION_CREDENTIALS` and `SSH_AUTH_SOCK` (the list review agents
run without). It keeps what Claude Code needs to sign in: `ANTHROPIC_*`, `CLAUDE_CODE_OAUTH_TOKEN`, and the
`AWS_*` variables when Bedrock is on, or `GOOGLE_*` and `CLOUDSDK_*` when Vertex is on. The commands Claude runs
can see those sign-in variables too, so a job could print them into its report; signing in with `claude` instead
of a variable avoids that. `danger-full-access` keeps every credential in your environment.

In every mode a job starts without the calling session's own variables: `CLAUDE*` except the sign-in and
provider settings above and `CLAUDE_CONFIG_DIR`, and Codex's session, thread and tool call ids.

## Jobs display

In Claude Code (2.1.354, a version with mods), the plugin shows its jobs and reviews while you work:

- A row under your own status line: each running job with its family, name, running time and tokens (a review
  shows its stage, `checking 3/6`), then `Codex week: personal 39% · work 86% (5h 62%)`. A job that failed
  comes first, in the warning color, for a minute; one that finished shows `done` for a minute. A job that waits
  for the answer to a question comes next and says how long it has waited (`codex fix-login asks 2m 05s`), in the
  color Claude Code uses where it needs you. What does not fit the row becomes `+N more`, or `N jobs`; the jobs
  that ask are still counted there (`3 jobs, 1 asks`).
- A strip above the prompt, hidden until you ask for it: one row per job that runs or ended in the last 30
  minutes. Press a row to open it in place with its last output lines. A running job has Send (a message to its
  running turn) and Stop (press twice); both act only on the run the row shows, so a press that comes after that
  run ended does nothing to the next, and Send never starts a new run. A job that has recorded its outcome and only
  closes its agent shows `finishing`, without either. A finished one has Report and Open in Codex (or Claude),
  which resumes its conversation in a new terminal window. Hide closes the strip.
- The question of a job that asks, in its opened row, with an Answer field. Usually the session that started the job
  answers by itself; you can see what is asked and answer first. The row says until when the job waits and how many
  questions come after this one. A long question shows its first six lines and Show the whole question. It is drawn
  as plain text behind a bar at its left; characters that would draw nothing or move the cursor are spelled out
  (`\x1b`). When the script refuses an answer, a note says why. If the question ends while you type (answered
  elsewhere, out of time, the job ended), the field stays, so that the rest of your typing doesn't go into another
  one, until you leave it or press Enter. Enter then says Close and sends nothing; the row shows what you typed as
  not sent.
- A short note when a job or review ends, also for a continued job's new run, and when a job asks a question, with
  the question's first words. Times and tokens are those of the job's current run.
- Nothing stale shown as current: a read counts as old as the moment it began, and when the jobs were not read for
  45 seconds the row says so, dim: `no update for 1m 02s` before the rows (`jobs: no update yet for 20s` when no
  read came at all), and the running times stop at the last read. Jobs the read could not read are counted first
  (`1 job can't be read`), and the strip names them. A Codex figure whose window has reset since, or whose reading
  is older than three refresh periods, shows as a dim `?`; a reading without figures keeps the last ones until
  then, and `/aresx usage` says why. Each account keeps its place and name, and only the accounts read now show: a
  reading held from before a settings change is not one of theirs. The time moves on its own, every second while a
  running time shows and every 15 seconds otherwise, so this holds even while no read comes back, and every
  drawing takes the time as it draws.

| Command | What it does |
| --- | --- |
| `/aresx` | show or hide the strip |
| `/aresx jobs [name]` | show the strip, with that job open |
| `/aresx usage` | every Codex account in full: 5 hours and week, reset times, how old the reading is |
| `/aresx-settings` or `/aresx settings` | open the settings menu |
| `/aresx help` | this list |

### Settings

Choose `/aresx-settings` from Claude Code's slash-command menu or type `/aresx settings`. Both open the same
settings menu, which works like Claude Code's own `/config`. In the fullscreen layout it
takes the whole window, centred and framed; outside it, it opens above the prompt. Each row is a setting with its
value on the right, in three sections (Jobs, Codex usage, Look):

| Key | What it does |
| --- | --- |
| ↑ ↓ | move the cursor (Home and End: to the first and last row) |
| ← → | step the row's value back or on; each change is saved at once and the menu stays open |
| Enter or Space | the same as → on a setting; on an account, Space ticks or unticks it and Enter renames a ticked one |
| Esc | close the menu, also from a rename or folder question (nothing in it is saved); the question's Back row goes back to the menu instead |

The line under the rows says what the last change did ("Saved: Warning at 75%." or "Not saved: <the reason>" with
the `/config` line that does the same), and the line under the menu says which keys the row takes. `/config` keeps
one aresx row, **aresx display**: off hides everything of aresx (the row, the strip, the notes) and reads nothing;
`/aresx settings` still opens the menu. The settings, with their names in `/config`:

| Setting | Choices (first: the default) | Name |
| --- | --- | --- |
| Show jobs on | status line, beside the prompt, off | `jobs_where` |
| Job details | time and tokens, time only, name only (a review keeps its stage) | `job_details` |
| Jobs list | when I ask (`/aresx`), also while jobs run | `strip` |
| Whose jobs | this session, this folder, all | `which_jobs` |
| Notes | ends, questions and failures (`ends and failures` in `/config`), failures only, off | `toasts` |
| Show usage on | status line, beside the prompt, off | `usage_where` |
| Warning | at 85%, off, at 75%, at 95% | `usage_warning` |
| 5-hour figure | when high (50% or more), always, never | `five_hour` |
| Accounts | the default Codex home or a saved list (below) | `codex_accounts` |
| Color | normal, grey, blue, green, cyan, purple, orange | `line_color` |
| Open in | this terminal, Terminal, iTerm, Warp, copy the command | `terminal` |

"Beside the prompt" is a spot of the fullscreen layout; outside it, what is set to show there shows on the status
line, and the menu says so. The colors are the terminal's own named colors (orange is Claude's), so they look like
their names in its theme. An older `color` value keeps its name and now shows that colour.
"This terminal" opens a finished job's conversation in the terminal Claude Code runs in
(Terminal, iTerm or Warp, from `TERM_PROGRAM`), and copies the command in any other. Where the menu can't be shown
(a client without panes), `/aresx settings` answers in words, with the `/config` line for each
setting: the rows are hidden from the menu, but `/config aresx.usage_warning=off` still sets one. A value
`/config` can't use (a refresh under 2 minutes, a short name with a space) is refused with the reason.

With no saved list, the display reads only the default Codex home: `CODEX_HOME` when set (a leading `~` is your
home folder) and `~/.codex` otherwise. A relative `CODEX_HOME` names another folder in each folder Codex starts in,
so then no Codex usage is read, and the display says so once and in `/aresx settings`. The menu's Accounts rows tick that home and offer other homes it finds unticked, including
`~/.codex` as "main" and `~/.codex-<name>` under its name when they hold a sign-in (`auth.json`). The default home
can keep its sign-in in the system keyring. Tick or untick (Space, ← or →), rename (Enter on a ticked account)
or add a folder to save the whole list as `codex_accounts` (`name=folder, name=folder`). The display then reads only
that list. For a Codex home elsewhere, press Enter on "Add a folder…". In the whole window, the question takes the
menu's place: type the name, or a folder from `/` or `~`, and press Enter, or pick a folder it found. Its last row,
Back (↑ ↓ to reach it, then Enter), goes back to the menu; Esc closes the whole menu. Neither changes anything, and
the next opening always starts at the menu, never at a question. A rename whose account was renamed elsewhere while
the question was open saves nothing and says so. In the inline menu it is Claude Code's question dialog: pick a suggestion or choose
Other to type or paste one, or dismiss it to leave the list unchanged. "Look again" checks the home folder for
accounts again.

Two settings are only in `/config`: a shorter second name for `/aresx` (`short_name`, an alias: left out, and said
once, if another command has it; a command that takes it later runs instead), and how often usage is read
(`usage_minutes`, 5, at least 2). Settings an earlier version saved keep working: `show_time`, `show_tokens` and
`show_stage`, `warn_at`, `five_hour_from` and `color` are read until the setting that replaced them is picked, and
the menu shows such a value as "set earlier" until you step to a choice.

The display reads everything through the plugin's scripts, one read at a time, and sessions on the same job store
share each read: `codex-job overview --json` (running jobs and reviews, and the ones that ended lately) every 3
seconds while something runs or the session works, and every 15 seconds otherwise (a read another session made
within that time is used as it is, so idle sessions make about four reads a minute together), and
`codex-job usage --json --limits-only` (a short-lived Codex app-server read that costs no tokens and leaves the job store alone)
once per refresh period per account, one pass at a time. The job store is worked out again for every read, from
the environment, and every script the display runs is given it; when it changes, nothing read from the old one
stays shown. A relative `ARESX_JOBS_DIR` (or `XDG_STATE_HOME`) would select a job store from each command's
folder. The display says so once as a note and in `/aresx settings`, and skips the job reads until it has a
full path.
"This session's jobs" are those of the conversation the session holds now: after `/clear` or `/resume`, that
conversation's.
`review-verify --stop ID` stops a running review the way Ctrl-C does: it writes its report first.

## Jobs display in Codex

Codex 0.177.1 can draw a status line from a provider, as an experimental feature. The plugin brings one, `aresx
jobs`, which shows your own status-line items on the first line and the aresx row under them:

```text
gpt-6.2-sol high · ~/code/parser · parser work
3 jobs: codex fix-login failed · claude docs-pass 4m 10s 37k · review main..HEAD checking 3/6   Claude week: personal 39% · work 86% (5h 62%)
```

- The jobs this Codex conversation started, as on the Claude side: family, name, running time and tokens (a review
  shows its stage), a failed one first in the warning color for a minute, a finished one `done` for a minute,
  nothing when no job ran lately. A job started from this conversation is one whose `claude-job` or
  `review-verify` ran with its thread id (`CODEX_THREAD_ID`). A job that waits for the answer to a question comes
  before the running ones, in cyan (magenta when the row's own color is cyan), a long name shortened, with how long it
  has waited:
  `2 jobs, 1 asks: claude docs-pass asks 2m 05s · …`. The question itself is not in the footer: ask Codex, or run
  `claude-job wait docs-pass`, which prints it.
- Claude usage per account: the week, and the 5-hour figure from 50 %, in the warning color from 85 %. One
  account alone is shown unnamed. A figure whose window has reset since, or whose reading is older than three
  refresh periods, shows as a dim `?`; an account whose reads all failed shows `?` in its place.
- The provider can't see how wide the footer is, and Codex cuts a long row at its end (`…`). So the job count comes
  first, and the usage keeps its full width: the jobs give way.

To turn it on:

1. Install the plugin in Codex (see Install). It declares the provider, so there is nothing else to install.
2. If a Codex app-server daemon runs (the Codex app, or `codex app-server daemon start`), restart it with
   `codex app-server daemon restart` and open a new Codex window. A daemon started before the install doesn't
   know the plugin, and `/statusline` then doesn't offer aresx jobs.
3. In Codex, open `/experimental`, turn on **Custom status line**, and restart Codex.
4. Open `/statusline`, choose **Choose a status line provider**, and pick **aresx jobs**.

Without the plugin, register the script yourself: `codex mcp add aresx -- /bin/sh
/path/to/aresx/scripts/aresx-statusline`. A provider replaces Codex's own items, so it draws the ones you picked
in `/statusline` itself, in their order and colors. To go back, choose Codex's default status line in
`/statusline`. If the provider ever stops, Codex says `Status line failed · /statusline`; picking it again
restarts it.

Settings are in `~/.config/aresx/codex-statusline.conf` (`$XDG_CONFIG_HOME/aresx/` when set). The first run
writes it with every setting and its choices; the names and choices are those of `/aresx settings` in Claude Code,
apart from the spot beside the prompt, which Codex doesn't have. Ask Codex in plain words to change one ("turn the
usage warning off", "show only job names"): it calls the plugin's `settings` tool, which writes that one line and
says what changed. Type `$aresx-settings` to have Codex list every setting with its value and choices first. Or
edit the file: one `name = value` per line, a `#` after a space starts a note, and changes
show within a second:

```text
display = on                    # on, off: whether the aresx row shows at all
jobs_where = status line        # status line, off
job_details = time and tokens   # time and tokens, time only, name only
which_jobs = this session       # this session, this folder, all
usage_where = status line       # status line, off
usage_warning = 85%             # off, 75%, 85%, 95%
five_hour = when high           # when high (50% or more), always, never
claude_accounts = personal=default, work=~/.claude-work
line_color = normal             # normal, grey, blue, green, cyan, purple, orange
```

An empty `claude_accounts` reads only the default account, using an absolute `CLAUDE_CONFIG_DIR` when set.
The settings report offers Claude Code's own account as "main" when `~/.claude.json` exists and lists each
`~/.claude-<name>` folder holding a `.claude.json`, along with the configured `CLAUDE_CONFIG_DIR`. Save
`name=folder` pairs to read those accounts. A pair with `default` as the folder uses Claude Code's own
account with `CLAUDE_CONFIG_DIR` unset. The `settings` tool accepts the discovered folders, the folders the saved
list already holds, and `name=default`. Put any other folder in the settings file by hand. To restore the default account, pass the bare word
`default` to the tool or empty `claude_accounts` in the file. A setting
that can't be used is named in the row with its file for as long as it stays wrong (`aresx: warn_at unused (see
codex-statusline.conf)`), and its default is used; the tool refuses such a value with the reason instead. Settings
an earlier version wrote (`show_jobs`, `show_usage`, `show_time`, `show_tokens`, `show_stage`, `warn_at`,
`five_hour_from`, `usage_minutes`) are still read; the setting that replaced one wins, and the tool puts the old
line behind a `#` when it writes the new one. Ask Codex to call the aresx `statusline` tool to see every setting,
the accounts found, the problems in full, and every account's reading with its age.

What it reads: the job store in-process, at most once a second while Codex reads the footer; Claude usage with
`claude -p --no-session-persistence "/usage"` (no tokens) in the background, once per refresh period per account.
Every read of a file or the job store, and every `claude` run, happens in the background; answering Codex only
draws what is already held, so a file that hangs can't stop the footer, and a window's first draw may show nothing
of aresx yet. Nothing older than 15 seconds is drawn as current: while a fresh read is on its way (the first
seconds, or after Codex stopped reading for a while) the jobs and the git branch and project are left out; when a
read hangs, the row says so, dim, after 15 seconds (`no update for 40s`, `aresx settings not read for 40s`, the last
settings read still used) and the branch and project stay out. If no usage read has ended two minutes after usage
was first wanted, the usage shows `?`. Every Codex window starts its own provider; they share the usage readings in the job store
(`.statusline/claude-usage.json`, under a lock), so only one of them reads an account each period. A `claude` read
runs in a process group of its own, which is ended when the read ends, when it runs past 90 seconds, or when the
window closes while it runs. With
jobs on, the footer reads the job store the way `list` does, so like every read of the store it also settles the
records of jobs whose worker died; with jobs and usage both off it doesn't touch the job store at all. Switching
usage off, or removing an account, stops further usage reads at once; a read already running finishes and is
saved. A settings file or usage cache that is there but can't be read is a failed read, not an empty one: the
settings read before stay in use (the row says `aresx settings file can't be read`), and no usage read starts
until the cache can be read again (the tool names the problem and the file; the cache only holds readings, so
deleting `.statusline/claude-usage.json` in the job store is safe). Codex passes
the provider only some variables: the plugin forwards `ARESX_JOBS_DIR`, `XDG_STATE_HOME`, `XDG_CONFIG_HOME`,
`CLAUDE_CONFIG_DIR` and `CLAUDE_BIN` (found as the jobs find it: `~` expanded, a bare name on `PATH`). A relative
`ARESX_JOBS_DIR`, `XDG_STATE_HOME` or `CLAUDE_BIN` path is not used, and the row names it (`aresx: CLAUDE_BIN
unused`).

## Example sessions

```text
You: Start a Codex job called update-parser using briefs/parser.md. Wait for it.
Claude: update-parser is running.
You: Send it a note to keep the current error messages.
Claude: Codex accepted the note on the active turn.
Claude: update-parser finished. The report lists the changed files and tests.
You: Run a verified review of main..HEAD once the changes are committed.
Claude: The review checked one finding. Claude confirmed the off-by-one
        reported by Codex. The local report has the evidence and commit ID.
```

```text
You: Start a Claude job called docs-pass with briefs/docs.md, workspace-write.
Codex: docs-pass is running as a Claude job.
You: Tell it to leave the changelog alone.
Codex: Claude took the note into the running turn.
Codex: docs-pass completed. Its report lists the four files it changed.
```

## Settings and limits

- Default models: `CODEX_JOB_MODEL` (else `gpt-6.2-sol`) and `CLAUDE_JOB_MODEL` (else `opus`). The default
  owner label of both tools comes from `ARESX_LEAD`, else `local`.
- `CODEX_BIN` and `CLAUDE_BIN` select other CLI executables, for jobs and reviews alike; `CODEX_HOME` selects
  the Codex configuration and login. Reviews use `REVIEW_VERIFY_CODEX_MODEL` and `REVIEW_VERIFY_CLAUDE_MODEL`
  (default `opus`).
- Jobs live in `~/.local/state/aresx-jobs` and reviews in `~/.local/state/review-verify`. `XDG_STATE_HOME`
  changes the parent folder; `ARESX_JOBS_DIR` sets the jobs folder.
- A review uses both the Codex and the Claude allowance, and a Claude job uses the Claude allowance.
  `codex-job usage` shows Codex's limits; `claude-job usage` shows only token use. Claude's own limit status
  appears in a Claude job's `logs` as `rate_limits` events when Claude Code reports it.
- Reviews use committed Git diffs and leave Markdown and JSON reports locally. Each agent has its own temp
  folder. The finders share one worktree with the copied context, which they can't write in; each verifier gets
  its own and may write there.
  Claude's file tools are confined to it by path-scoped rules; its shell commands read as in a Claude job.
  Codex agents run under a permission profile that lets them read only the worktree, the repository's git
  folders, their temp folder, the folders on PATH and the system folders Codex's `:minimal` set holds. For a `bin`
  or `sbin` folder on PATH outside your home folder, that includes the folder above it with everything in it
  (`/opt/tool` for `/opt/tool/bin`), since programs load their libraries from there.
  On Linux the profile also grants the resolved Codex executable, its standalone `releases/<version>-<target>`
  folder, or its npm platform package. The install grant excludes folders containing a Codex home, sign-in files,
  configuration or sessions. If Bubblewrap cannot re-execute Codex (`bwrap: execvp`), point `CODEX_BIN` or `PATH`
  at the native Codex binary.
  Each Codex agent's job stops itself 5 minutes after the turn's `--timeout` if the review is gone.
  Use a new path when you give `--out`.
- A finder or verifier is **unconfirmed** if its successful tool results across all turns show too little of the
  reviewed change. An unconfirmed finder still sends findings for verification, and an unconfirmed verifier's
  verdict appears under "Check failed" and doesn't count. Either makes the review incomplete (exit 1).
  Tool denials and command errors are informational.
- Codex review jobs keep command output, including parts of repository files, in the job store until pruned.
  Deleting the review folder leaves those logs in place. Run `codex-job prune --dry-run` to see which jobs
  would be removed, then `codex-job prune` to remove them. This covers all eligible jobs in the store after
  more than 84 days of inactivity.
- This is a side project.

## License

aresx is open source under the [GNU Affero General Public License v3.0 only](LICENSE) (AGPL-3.0-only). You may use, study,
change and share it, also at work. A changed version that you share, or run for others over a network, has to stay
under the same license, with its source code. Versions up to 1.3.0 were released under the MIT license.

## Known limits

What can still go wrong, and when.

- Trust that earlier versions saved: up to 1.3.0, a Codex job that could write in its folder made Codex trust that
  repository for good, and so did each Codex verifier of a review with its worktree. Those entries still count, for
  jobs and in Codex itself. List them with `grep -n '^\[projects\.' ~/.codex/config.toml` (in every Codex home you
  use) and delete each section, the heading and its `trust_level` line, whose project you don't want to trust.
  Projects you accepted in Codex yourself look the same. Those with `/worktrees/v` and a number at the end come from
  reviews and can all go.
- A virtual environment in a job's folder: the job can change it, and aresx runs outside the job's sandbox. So aresx's
  commands skip an active environment and run on the next Python 3.9 or newer on PATH; the job still gets the
  environment. If no other Python on PATH is usable, or you start a script as `python3 …/scripts/codex-job`, aresx
  runs on the environment's. A conda environment is skipped only when you start aresx from a folder above it. And this
  covers aresx's own Python and no more: `codex`, `claude` and `git` come from your PATH as you set it, and so does every
  command you run yourself. While a folder that a job may write to is on your PATH, as that environment's `bin` folder
  is, the job can put a program there that runs with your rights, outside any sandbox. To avoid all of this, start your
  session without the environment active, or keep the environment outside the folders that jobs may write to.
- A trusted repository's linked worktrees count as trusted, whatever branch they hold. A job in a worktree with someone
  else's branch therefore uses that branch's `.codex` folder. To look at such a change, use a review, or a separate
  clone that you haven't trusted.
- Sign-in variables: if you sign in to Claude through a variable (`ANTHROPIC_API_KEY`,
  `CLAUDE_CODE_OAUTH_TOKEN`, Bedrock or Vertex keys), a sandboxed Claude job's commands can read it. A command
  that prints its environment shows the key to the model, and so to its provider, and it can reach the report.
- Unreadable Claude output: if Claude Code printed a line that can't be read in place of a turn's result, the job
  would wait until `stop` or its `--time-limit`, and the output of the message Claude held next could be logged
  under that earlier turn until its own result moves it to a turn of its own. In place of a message's `started`
  line, followed by an interrupt, `status` would show that message as cancelled although its turn took it.
- Long background commands: a command that Claude left running is cut off once `--background-wait` (10 minutes by
  default) has passed and nothing else happened, however well it was going: Claude Code shows nothing of it until it
  ends. The same goes for a subagent whose one command takes that long. The report names it. A run that a `send` started
  uses the default. A server that Claude started and left running holds the run up for that time, and a watch that
  keeps reporting holds it up for as long as it does.
- Turns Claude takes by itself after background work don't count towards `--background-wait`, so one that hangs keeps
  the job running until `stop` or its `--time-limit`. A message sent during such a turn waits for Claude's next tool
  result or the end of the turn, and `send` may answer first that its request is still pending.
- `send --after` or `redirect` during a turn that Claude takes by itself: if that turn still uses a tool, the message
  joins it at the tool's result instead of getting a turn to itself. Claude then handles it together with the work it
  was on, and one report covers both.
- A background task that ends in the moment between Claude's last tool result and its answer: Claude takes it in without
  saying so, and the run ends up to 10 seconds later than it could. It ends without a note about that task, because
  Claude usually did take it in. With a `--background-wait` under 10 seconds, that limit comes first and names the task.
- A run cut off between the turns Claude takes for two background tasks that ended together (`--background-wait 0`, or
  Claude exits just then): `unfinished` and the report can name only one of the two. A task that ended during a turn
  you interrupted isn't named either.
- Questions, a tool server that died: if the server behind a job's `ask` tool is killed on its own, the agent gets an error
  and goes on, but its question stays open until its time is up. An answer to it is accepted and reaches nobody.
- Questions, an answer that crosses the agent's cancellation: when you answer in the moment the agent gives the question up
  (an interrupt, a stop), the answer can be recorded although the agent never read it.
- Questions, a run that is just ending: right after `interrupt`, or when a turn ends with a question open, `wait` can still
  report that question for a moment. `answer` then says that it is not open any more, and the next `wait` returns the end.
- Questions, a very long answer: Claude Code puts a tool result of more than 25,000 tokens into a file, which the job may
  not be allowed to read. An answer near the limit of 40,000 characters gets there in a script with many tokens per
  character.
- Questions of a Codex job whose configuration (yours, the profile's or the repository's) has an MCP server named
  `aresx_job` already: settings that the job doesn't set stay in force, so `enabled = false` there takes the tool away
  without a word.
- Questions, the shell that starts the job: with an empty or relative entry in its library search path (`LD_LIBRARY_PATH`),
  files of the job's folder can get into the server, as into the agent's CLI itself.
- Questions, the Python of the tool server: a `PYTHONEXECUTABLE` that names something other than a Python stops the server
  from starting, and so the run.
- A job that may write in a folder can change anything you run from there later, outside its sandbox. That includes a
  virtual environment in it, and aresx's own folder, if it lies there.
- Questions of a Codex job, the time to wait: Codex's models call the tool from a script that has to say in its first line
  how long it waits, and the tool tells them so. A model that ignores this wakes every 30 seconds while the question is
  open and reads its whole history again each time. If it ends its turn meanwhile, the run ends too and the question is
  withdrawn.
- Questions with a short `--background-wait`: a subagent in the background shows no work between your answer and its next
  step. With a limit of a few seconds the run can end in between; with 0 it does.
- A repeated result: if Claude Code printed the same result twice (never seen), a repeat that names no message
  would count again as one of Claude's own turns (its tokens twice) or, as an error, end the turn running then as
  failed. A late repeat while a later turn runs and another message is held could let the job end Claude after a
  minute without output, failing that turn.
- A review checks that each agent could read the change. It can't tell how carefully it read. Common lines
  such as imports can count even when the agent saw them in an unchanged file.
- A Claude review agent that leaves a command running that never ends: Claude waits for it, so the agent runs into
  `--timeout` and counts as failed, although it had answered. The review is then incomplete (exit 1). The prompts ask
  agents to leave nothing running.
- A Claude review agent that answers while a command it started still runs, and whose turn for that command's result
  then fails: its answer counts, although it may not cover the result. The lines printed during the review and `run.log`
  in its folder say so, the report doesn't.
- A Claude finder that gives two lists of findings, one before and one after a command it left running: only the last
  list counts, so a finding that only the first one had is not checked and not in the report. The finder's file in the
  review folder's `outputs` has both.
- An agent that reads only a small part of the change: it needs three changed lines in its own tool output, and
  the lines that count are spread across the changed files. If it reads only one or two changed lines of code beside
  a large generated file such as a lockfile, or only one file of a change spanning a few hundred files, it is
  marked unconfirmed and the review ends incomplete.
- If a change replaces one very long line with another, the start of the new line can fall between the parts
  of the diff that Codex logs. An agent that read the whole diff can still be marked unconfirmed.
- When there are no usable lines, a review looks for changed paths. A short name can turn up in unrelated
  output, and Git can quote a name with accents so it no longer matches.
- Two review cleanups at once: if one cleanup (`doctor`, or a review starting) reads a review's record just as
  that review's runner dies, it can delete the record without ending the review agent's processes, which then run
  until they finish.
- A slow `launchctl`: if loading a review agent's launchd service takes longer than its timeout, launchd can still
  add the service after the review gave up on it. That entry stays until you remove it (`launchctl print` shows it).
- `doctor` stops at the first file in the jobs folder that is a link or not private, and names it. Until that file
  is fixed it cleans up no earlier review's leftovers.
- A damaged review record whose boot id is malformed but well-formed enough to pass the check counts as from an
  earlier boot: it is deleted without ending that agent's processes. Only aresx writes these private files.
- Thousands of nested repositories: a job folder holding thousands of repositories whose `.git` files name git
  folders outside any `.git` folder (`--separate-git-dir`, worktrees of repositories elsewhere) gives Claude Code
  too many rules for one command line. A sandboxed Claude job there doesn't start ("argument list too long").
- A refused Codex model change: when Codex refuses a `continue` that changes the model, with or without a new
  `-s` mode, a follow-up queued behind it runs in the right mode but may use the refused model's default
  reasoning effort.
- Odd git folder names: a git folder whose name holds a carriage return, or a nested repository below a folder
  named `.GIT` on a case-sensitive volume, is not protected from a sandboxed Claude job, which could plant a hook
  there that runs when you next use git in it. Neither layout occurs in normal use.
- Very wide folders: the search for nested repositories at each Claude start lists up to 20,000 folders of each
  job folder in full, so a job folder with huge directories starts more slowly and uses more memory.
- Jobs display: "this session's jobs" are the ones whose start ran with the id of the conversation the session
  holds now in `CLAUDE_CODE_SESSION_ID`, so jobs started before version 1.1, or from a shell outside Claude Code,
  show only under "this folder" or "all", and after `/clear` the jobs started before it count as the earlier
  conversation's. Open in Warp opens the job's folder and puts the command on the clipboard, since
  Warp takes no command from outside. When your own status line fills every row Claude Code gives it, the jobs
  row is left out; `jobs_where` can put the jobs beside the prompt instead.
- Jobs display, Send as a turn ends: a message sent in the moment the job's turn ends still reaches the job and
  runs as one more turn of the same run, as `send` does. It shows as running and can be stopped; Send never starts
  a new run.
- Jobs display, a damaged review record: a record whose id is not its file's name is left out of the display and
  named as one that can't be read, and `review-verify --stop` refuses it, so the display and Stop agree on which record a row
  means.
  A record that was hand-edited or wrongly restored so that it names another of your running processes (its
  process id and start time) under the review's own id still makes Stop send that process one SIGTERM. Only aresx
  writes these records, in your private jobs folder.
- Jobs display, very many job stores: Claude Code keeps 4 MiB for all of the plugin's shared values, and the
  display keeps one read per job store without removing old ones. With very many job stores under one Claude
  configuration the shared writes can fail. Then a session that claimed the next read but could not store it
  leaves its claim standing: for 45 seconds after each such failure (a full store, or a store lock that timed out)
  the sessions on that store, itself included, read no jobs, so rows can lag that long, again after each failure,
  and then show `no update`. A session that switches to another job store and back
  within that time can also show the job an older stored read holds (below).
- Jobs display, a failed shared write: when storing a jobs read fails after its claim was stored (the store above,
  full), a session that switched job stores and came back within 45 seconds can show a job that ended as running
  again until its next good read, at first without a note that it is old. Its Send and Stop can't act on the ended run (the
  scripts refuse a run that ended); a new run of that job may stay unseen until that read.
- Jobs display, usage at a reset: with `jobs_where` off and nothing else of the display showing, when the first
  account's figures arrive while the next account's read and a jobs read are slow, and a figure's window resets in
  those seconds, it can show for up to about half a minute past its reset: the time it is shown at moves only once a read
  ends.
- Jobs display, a reload while a job runs: when the plugin reloads (a settings change) while a job runs and that
  job ends before the first new read after the reload (a read other sessions already shared doesn't count), its
  end gets no note. Its row shows that it ended.
- Jobs display, Hide and another job store: under "while jobs run", a job hidden with Hide stays hidden after the
  session switches to another job store that has a running job of the same name; `/aresx` shows the strip.
- Jobs display, a review macOS can't look up: if macOS can't report a live review's process (its start time), the
  row shows the review as stopped, or leaves it out once its record is older than the display's window, and Stop
  refuses it. Stop it from the command line: Ctrl-C where it runs, or `kill` with the process id in its record
  (`.reviews/<id>.json` in the jobs folder) after checking with `ps -p <pid> -o lstart,command` that the process
  is that review. On macOS a record whose
  process id is not a number (only a hand edit makes one) is counted as one that can't be read instead, and `--stop` ends with
  a Python error in place of its message.
- Jobs display, Stop during a review's last cleanup: a review already in its final cleanup (its report, the last
  usage reading) does not stop early on Stop: it ends when that work is done, which can take a minute or two (the last usage reading alone may take 90
  seconds).
  Until then its row shows it running, though Stop said it is stopping.
- Jobs display, small slips: a job continued within seconds of ending can show the new run's first lines as the
  ended run's last lines until the next read; when a live usage read fails and an older fallback is set aside,
  `/aresx usage` keeps the newer figure but doesn't say that the live read failed; in a very narrow status line
  the "can't be read" note, or a job that asks (below about 28 columns), can push the usage figure off the end.
- Jobs display, a question's note: a question that already waited when the session started, or when a settings
  change or an update reloaded the plugin, gets no note, and neither does the first question of a new run right after
  the clock was set back. The status line and the strip show it.
- Jobs display, a question answered from the strip: the status line can still say `asks` until the next read, up to
  3 seconds later. A question answered elsewhere, too, goes with the next read; an answer sent before that is
  refused, and the note says so.
- Jobs display, a half-typed answer: it is lost when the plugin reloads (a changed setting, an update), when the row
  or the strip is closed, and when you start an answer to another question. When the display changes to another job
  store, a note holds what you typed.
- Jobs display, a field that moves while you type (a row above it came or went, its question ended): Claude Code
  2.1.354 then takes no more characters for it until the focus moves, so the plugin moves the focus away and back.
  Characters typed in that moment, about a tenth of a second, can be lost.
- Jobs display, a very long question: shown whole, it can be taller than the space above the prompt, which then
  scrolls.
- Jobs display, accounts found: a backup or signed-out home may appear among the choices. Usage reads use the
  default account or the saved list.
- Settings menu, what the cases below share: state can go stale across a wait inside the menu (a save, a folder
  check, a dialog). Something that lands during that wait, from outside or from a key, isn't seen by the step that
  waited. The waits are milliseconds on a local disk; a change that makes one longer widens these windows. None of
  them deletes a file, signs anything out or sends anything outside aresx's own settings: the worst is a settings
  change you can see in the menu and set back.
- In Claude Code's inline settings menu, two quick account edits can overlap while a save reloads the plugin.
  If both copies save the list at once, the second edit can undo the first. Check the ticks and names and
  repeat the missing edit.
- While the settings menu is open, an account change made elsewhere (in another Claude Code session, or by hand)
  that sets the list back to one it had earlier in this opening of the menu can be undone by the next account
  change in the menu. Close and reopen the menu after such a change.
- In the inline settings menu, a key pressed while a change is being saved can rarely be lost if Claude Code runs
  the reloaded plugin as a second copy beside the first. Press it again.
- While the inline settings menu's rename or "Add a folder…" dialog is open, an aresx setting changed from outside
  (for example `/config` over Remote Control, another plugin, or a careless or hostile script that can write Claude
  Code's settings) is saved at once but shows in the menu only once the dialog is answered or closed. If that outside
  change was to the account list, answering the dialog saves the list as it was when the dialog opened, with your
  answer in it: the outside change to the accounts is undone without a word. An account it added is gone again and
  its usage is no longer read; one it renamed is back under its old name. Dismiss the dialog after such a change,
  or check the accounts after answering. The question in the whole window reads the list again when you answer,
  but an outside change that lands while the answer is checked and saved (milliseconds) is undone the same way.
- Two copies of the settings menu acting at the same moment (Claude Code running the reloaded plugin beside the
  old one, or an outside settings write landing while the menu saves): when the menu's change is refused, the menu
  can keep showing the refused value, without its "Not saved" note, until a later change or a reopen. The window
  is the moment both save (milliseconds). Nothing wrong is saved, but the menu shows a value that is not the saved
  one; a writer that keeps doing this keeps the menu wrong. Reopen the menu to see the saved values.
- A menu key pressed while a save is still running (milliseconds), just before a rename or "Add a folder…"
  question opens or just before you close or reopen the menu, can take effect later than you expect: right after
  you answer the question, after the menu closed, or, in the inline menu, on the reopened menu's first row (the
  jobs display, on or off) instead of the row you meant. It can move the cursor, open a question, change a setting
  or tick or untick an account, not always with a note. Check the values when you reopen the menu after such a
  quick close.
- Esc right after Enter in a rename or "Add a folder…" question closes the menu, but while the folder check still
  runs (milliseconds on a local disk, longer on a network drive) the answer you sent with Enter can still be saved
  after the menu closed. Reopen the menu to see the accounts.
- Changing accounts during a usage refresh can leave a newly added or renamed account without a figure
  until the next refresh. Run `/aresx usage` to check again.
- Jobs display in Claude Code: a hand-edited stored option with the wrong type (such as a string for
  `warn_at`) can prevent Claude Code from loading the hooks module.
- Jobs display in Codex: saving the settings file in an editor at the same time as the `settings` tool
  can still lose one of the two edits.
- Jobs display in Codex, a crash while the settings file is written: the file is written beside it under a hidden
  temporary name (`.codex-statusline.conf.<letters>.tmp`) and then put in place. If the provider or the tool is
  killed between those steps, that hidden file stays beside the settings. It is harmless, and the settings read
  as they should; delete it by hand.
- On rare filesystems without hard links, the first run writes the Codex settings file in place. A crash during
  that write can leave a partial file. Check it before editing, or remove the incomplete template to start again.
- Jobs display in Codex, an experimental Codex feature: the custom status line is off by default and may change
  in a later Codex. Version 0.177.1 is what this was built and checked against.
- Jobs display in Codex, your own items: the provider redraws them from what Codex gives it. Pull request number,
  branch changes, task progress and approval mode are not in it and are left out. Some are drawn the way Codex
  0.177.1's source draws them rather than taken from Codex: context left (100 minus the percent used), used
  tokens, credits, cost, host name, Daybreak. The separators and the thread name use the theme's colors, not
  Codex's dim gray and per-thread color, and `status_line_use_colors = false` is not followed.
- Jobs display in Codex, a narrow footer: when the footer is narrower than the usage part alone, Codex cuts the row
  at the edge, usage included.
- Jobs display in Codex, which conversation: jobs started from a Codex subagent, or from a shell outside Codex,
  carry another thread id or none, so they show only under `this folder` or `all`.
- Jobs display in Codex, the usage text: Claude usage is read from `/usage`'s text. If Claude Code words it
  differently, the read fails and shows `?` (the tool's report says why); the 5-hour figure shows only when
  `/usage` prints a `Current session` line. Each read starts Claude Code without a prompt, with your settings, so
  whatever your settings run at start runs then too.
- Jobs display in Codex, many windows: each Codex window reads the job store itself, once a second while Codex
  reads its footer, so many open windows mean that many reads.
- Jobs display in Codex, another login: the usage readings are kept per configuration folder. If you sign in to a
  different Claude account in the same folder, the footer can show the old account's figure until the next read
  (at most one refresh period).
- Jobs display in Codex, ending reads: a `claude` usage read runs in its own process group, which is ended when the
  read ends or times out, or the window closes (stdin closed, SIGTERM, SIGHUP or SIGINT); so a startup hook can't
  leave a program running from these reads. A program a startup hook moves into a process group or session of its
  own is outside that group and is not ended. If the provider itself is killed outright (SIGKILL), a read already
  running finishes on its own, and so does one whose start (a stalled disk) takes longer than the 2 seconds the
  provider waits at exit.
- Jobs display in Codex, a stall of minutes in the usage cache or a `claude` start: if reading or writing the
  cache, or starting `claude`, stalls for longer than the refresh period, the claim can expire before the read runs,
  and another window reads the same account too: one more read and one more run of your startup hooks.
- Jobs display in Codex, a busy usage cache: if a read's result can't get the cache's lock within 2 seconds (a
  slow shared disk), that result is lost and the account is read again a period later; the same at exit keeps the
  claim of a read the window gave back, so that account's next read is a period late, or later for as long as the
  lock stays busy.
- Jobs display in Codex, usage switched off mid-start: a usage read that starts in the moment usage is switched
  off still runs once.
- Jobs display, the Claude side after the clock is set back: until the clock catches up with the newest time
  recorded before (the last read, or the session event a failed usage read falls back to), the usage or the jobs
  can be missing, or show an older figure as current, and the strip can say "Reading the jobs..." without an age.
- Jobs display in Codex, draws far apart: when Codex reads the footer more than 5 seconds apart (a machine under
  heavy load), each read counts as a new start, so settings read long ago aren't marked as old and usage never
  read doesn't show `?`.
- Jobs display in Codex, a late footer: starting a background read waits for its thread to start, and the tool's
  first reset time reads the system's time zone file; on a machine too loaded to start a thread, or with a hung
  time zone file, that footer or tool answer, and the ones waiting behind it, come late for as long as the stall
  lasts.
- Jobs display in Codex, closing during a read's start: a SIGTERM in the instant between a usage read's thread
  being set up and its start makes the window's exit wait its full 2 seconds.
- Jobs display in Codex, the `statusline` tool's wording: in a few rare states (no jobs read yet, the clock set
  back, a draw that resumes 20 seconds after the last read) the tool's text says less than the footer: no duration,
  no unknown read time, or "just now" for an older read. The footer itself is right.
- Jobs display in Codex, a deeply damaged cache: on Python 3.9, a usage cache damaged into thousands of nested
  brackets stops the usage reads like any unreadable cache, but the tool doesn't name the file then. Deleting
  `.statusline/claude-usage.json` in the job store is safe.
- A shared `/tmp`: if another user of the Mac makes `/tmp/claude` a link to a folder whose path holds a pattern
  character before Claude Code creates it, a Claude reviewer's rule for that folder may not match it.
