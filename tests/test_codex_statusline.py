"""The jobs display in Codex: rendering, the Claude usage parser and shared cache, settings, and the MCP protocol."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from aresx import overview, store  # noqa: E402
from aresx.statusline import (  # noqa: E402
    background, claude_usage, codex_items, jobs, render, report, server, settings)

NOW = 1_800_000_000.0
THREAD = "00000000-0000-7000-8000-000000000001"

# `claude -p "/usage"` as Claude Code 2.1.349 prints it, with the figures and dates changed.
USAGE_TEXT = """You are currently using your subscription to power your Claude Code usage

Current session: 12% used · resets 9pm (America/Chicago)
Current week (all models): 64% used · day 4 of 7 · resets Dec 20 at 6pm (America/Chicago)
Current week (Fable): 17% used · resets Dec 20 at 6pm (America/Chicago)

What's contributing to your usage?
Approximate · sessions on this machine only · shares overlap

Last 24h · 1200 requests · 14 sessions
  70%  Start fresh when you switch tasks · run /clear
"""


def row(name, family="codex", outcome="running", word=None, started=NOW - 250, ended=None, tokens=37_000,
        stage=None, session=THREAD, folder="/work/repo", asks=None):
    return jobs.Row(key=f"job:{name}", family=family, name=name, outcome=outcome,
                    word=word or {"running": "running", "done": "done"}.get(outcome, outcome), started=started,
                    ended=ended, tokens=tokens, stage=stage, session=session, folder=folder, asks=asks)


def feed(*rows, unreadable=0):
    return jobs.Feed(rows=tuple(rows), unreadable=unreadable)


def viewed(feed_, state_="current", age=0, now=NOW):
    """A jobs read as a Background hands it out: begun `age` seconds before `now`."""
    return background.View(feed_, None if feed_ is None else now - age, state_, age, None)


def state(items=("model-with-reasoning", "current-dir", "thread-name"), thread_id=THREAD, cwd="/work/repo", **extra):
    snapshot = {
        "account": {"rate_limits": [{"limit_id": "codex", "limit_name": None,
                                     "primary_limit": {"used_percent": 38.4, "window_minutes": 300,
                                                       "resets_at": NOW + 3600},
                                     "secondary_limit": {"used_percent": 61.0, "window_minutes": 10080,
                                                         "resets_at": NOW + 86400}}]},
        "app": {"cli_version": "0.177.1", "display_mode": "standard"},
        "config": {"statusline_items": list(items)},
        "thread": {"id": thread_id, "name": "parser work", "agent": {"state": "ready"},
                   "model": {"display_name": "gpt-6.2-sol", "provider": "openai", "reasoning_level": "high"},
                   "workspace": {"cwd": cwd},
                   "usage": {"context": {"context_window_size": 272000, "used_tokens": 54000, "used_percentage": 20},
                             "total": {"total_input_tokens": 120000, "cache_read_input_tokens": 80000,
                                       "cache_write_input_tokens": 0, "other_input_tokens": 40000,
                                       "output_tokens": 5000}}},
    }
    snapshot.update(extra)
    return snapshot


def accounts(*pairs):
    return tuple(settings.Account(name, home) for name, home in pairs)


ONE = settings.Settings(accounts=accounts(("Claude", None)), is_default_account=True)
TWO = settings.Settings(accounts=accounts(("personal", "/h/.claude-p"), ("work", "/h/.claude-w")),
                        is_default_account=False)


def reading(week, five=None, read_at=NOW - 60, resets=NOW + 86400):
    return {"reading": {"read_at": read_at, "week": {"used_percent": week, "resets_at": resets},
                        "five_hour": None if five is None else {"used_percent": five, "resets_at": NOW + 3600}}}


def text_of(node):
    """The plain text Codex would show for a node, gaps of rows as spaces."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    parts = [text_of(c) for c in node.get("children") or []]
    if node["type"] == "row":
        return (" " * node["props"]["gap"]).join(p for p in parts if p)
    if node["type"] == "col":
        return "\n".join(parts)
    return "".join(parts)


def lines(tree):
    return text_of(tree).split("\n")


def colored(tree, color):
    """The texts drawn in `color`."""
    found = []

    def walk(node):
        if isinstance(node, dict):
            if (node.get("props") or {}).get("color") == color:
                found.append(text_of(node))
            else:
                for child in node.get("children") or []:
                    walk(child)
    walk(tree)
    return found


def warned(tree):
    """The texts drawn in the warning color."""
    return colored(tree, render.WARN)


def stale_note(text):
    """Whether the row says a read is old: the jobs' (no update) or the settings' (not read)."""
    return "no update" in text or "not read" in text


class Rendering(unittest.TestCase):
    def build(self, rows=(), held=None, config=ONE, now=NOW, snapshot=None, **kwargs):
        """A footer at `now` from a jobs read made then."""
        return render.build(snapshot or state(), config, viewed(feed(*rows), now=now), held or {}, now,
                            home="/h", **kwargs)

    def test_no_jobs_and_no_usage_leaves_only_the_persons_own_line(self):
        tree = self.build()
        self.assertEqual(lines(tree), ["gpt-6.2-sol high · /work/repo · parser work"])
        self.assertTrue(render.within_limits(tree))

    def test_nothing_at_all_clears_the_footer(self):
        self.assertIsNone(self.build(snapshot=state(items=())))

    def test_one_running_job(self):
        tree = self.build([row("fix-login")])
        self.assertEqual(lines(tree)[1], "codex fix-login 4m 10s 37k")

    def test_three_jobs_start_with_the_count(self):
        tree = self.build([row("fix-login", started=NOW - 30), row("docs", family="claude", started=NOW - 90),
                           row("bench", started=NOW - 10)])
        self.assertEqual(lines(tree)[1], "3 jobs: claude docs 1m 30s 37k · codex fix-login 30s 37k · codex bench 10s 37k")
        job_text = tree["children"][1]["children"][0]
        self.assertEqual(job_text["props"], {"maxLines": 1})

    def test_a_failed_job_comes_first_in_the_warning_color_for_a_minute(self):
        failed = row("fix-login", outcome="failed", ended=NOW - 20)
        tree = self.build([row("docs"), failed])
        self.assertEqual(lines(tree)[1], "2 jobs: codex fix-login failed · codex docs 4m 10s 37k")
        self.assertEqual(warned(tree), ["2 jobs: ", " fix-login failed"])
        later = self.build([row("docs"), failed], now=NOW + 45)
        self.assertNotIn("fix-login", text_of(later))

    def test_a_job_that_asks_comes_before_the_running_ones_in_a_color_of_its_own(self):
        rows = [row("docs", started=NOW - 600), row("fix-login", asks=jobs.Question(NOW - 125, NOW + 3475)),
                row("bench", outcome="failed", ended=NOW - 20)]
        tree = self.build(rows)
        self.assertEqual(lines(tree)[1], "3 jobs, 1 asks: codex bench failed · codex fix-login asks 2m 05s · "
                                         "codex docs 10m 00s 37k")
        self.assertEqual(colored(tree, render.ASK), ["1 asks: ", " asks 2m 05s"])
        self.assertEqual(warned(tree), ["3 jobs", " bench failed"])
        alone = self.build(rows[1:2])
        self.assertEqual(lines(alone)[1], "codex fix-login asks 2m 05s")
        cyan = self.build(rows[1:2], config=settings.Settings(accounts=ONE.accounts, color="cyan"))
        self.assertEqual(colored(cyan, "magenta"), [" asks 2m 05s"])
        names = self.build(rows[1:2], config=settings.Settings(accounts=ONE.accounts, show_time=False))
        self.assertEqual(lines(names)[1], "codex fix-login asks")

    def test_a_long_name_leaves_room_for_the_word_that_the_job_asks(self):
        name = "a-label-of-sixty-characters-" + "x" * 32
        asking = row(name, family="claude", asks=jobs.Question(NOW - 3599, NOW + 3475))
        line = lines(self.build([asking]))[1]
        self.assertEqual(line, "claude a-label-of-sixty-characters-xxxxxxxxxxx… asks 59m 59s")
        self.assertLessEqual(len(line), 60)
        self.assertIn(name[:40], lines(self.build([row(name[:40], asks=asking.asks)]))[1])
        self.assertIn(name, lines(self.build([row(name)]))[1])

    def test_two_that_ask_the_longest_waiting_first(self):
        tree = self.build([row("late", started=NOW - 900, asks=jobs.Question(NOW - 5, NOW + 60)),
                           row("early", started=NOW - 90, asks=jobs.Question(NOW - 60, NOW + 60))])
        self.assertEqual(lines(tree)[1], "2 jobs, 2 ask: codex early asks 1m 00s · codex late asks 5s")

    def test_a_question_past_its_time_waits_no_longer_though_no_read_has_said_so(self):
        asking = row("fix-login", asks=jobs.Question(NOW - 125, NOW + 3))
        self.assertEqual(lines(self.build([asking]))[1], "codex fix-login asks 2m 05s")
        self.assertEqual(lines(self.build([asking], now=NOW + 3))[1], "codex fix-login 4m 13s 37k")

    def test_a_finished_job_shows_done_for_a_minute(self):
        done = row("docs", outcome="done", ended=NOW - 30)
        self.assertEqual(lines(self.build([done]))[1], "codex docs done")
        self.assertEqual(len(lines(self.build([done], now=NOW + 31))), 1)

    def test_a_review_shows_its_stage_and_a_sealed_run_finishing(self):
        review = row("r-1", family="review", stage="checking 3/6", tokens=None)
        sealed = row("fix", word="finishing", started=NOW - 5)
        self.assertEqual(lines(self.build([review, sealed]))[1],
                         "2 jobs: review r-1 4m 10s checking 3/6 · codex fix 5s 37k finishing")

    def test_time_tokens_and_stage_can_be_turned_off(self):
        quiet = settings.Settings(accounts=ONE.accounts, show_time=False, show_tokens=False, show_stage=False)
        review = row("r-1", family="review", stage="finders 1/2", tokens=None)
        self.assertEqual(lines(self.build([row("fix"), review], config=quiet))[1], "2 jobs: codex fix · review r-1")

    def test_only_this_sessions_jobs_by_default(self):
        other = row("theirs", session="another-thread")
        mine = row("mine")
        self.assertEqual(lines(self.build([other, mine]))[1], "codex mine 4m 10s 37k")
        folder = settings.Settings(which="this folder", accounts=ONE.accounts)
        away = row("away", folder="/elsewhere")
        self.assertEqual(lines(self.build([other, away], config=folder))[1], "codex theirs 4m 10s 37k")
        everything = settings.Settings(which="all", accounts=ONE.accounts)
        self.assertTrue(lines(self.build([other, away], config=everything))[1].startswith("2 jobs: "))

    def test_more_than_ten_jobs_are_counted(self):
        tree = self.build([row(f"job-{i:02d}", started=NOW - 100 + i) for i in range(13)])
        self.assertTrue(lines(tree)[1].startswith("13 jobs: codex job-00"))
        self.assertTrue(lines(tree)[1].endswith(" · +3 more"))

    def test_a_stale_read_says_so_and_stops_the_running_times(self):
        stale = viewed(feed(row("fix", started=NOW - 100)), "stale", 40)
        tree = render.build(state(), ONE, stale, {}, NOW, home="/h")
        self.assertEqual(lines(tree)[1], "no update for 40s: codex fix 1m 00s 37k")
        # Dim, not the warning color: the jobs run on, only the news of them is late.
        self.assertEqual(warned(tree), [])
        self.assertEqual(colored(tree, render.DIM), ["no update for 40s: codex"])  # with the family's dim name

    def test_no_read_yet_is_not_no_jobs(self):
        tree = render.build(state(), ONE, viewed(None, "stale", 20), {}, NOW, home="/h")
        self.assertEqual(lines(tree)[1], "jobs: no update yet for 20s")
        fresh = render.build(state(), ONE, viewed(None, "waiting", 2), {}, NOW, home="/h")
        self.assertEqual(len(lines(fresh)), 1)

    def test_while_waiting_for_a_fresh_read_an_old_one_is_not_drawn(self):
        old = viewed(feed(row("fix")), "waiting", 3600)
        tree = render.build(state(), ONE, old, {}, NOW, home="/h")
        self.assertEqual(len(lines(tree)), 1)  # neither its rows nor a stale note

    def test_unreadable_entries_are_counted_after_the_count(self):
        tree = render.build(state(), ONE, viewed(feed(row("a"), row("b", started=NOW - 5), unreadable=1)), {}, NOW,
                            home="/h")
        self.assertEqual(lines(tree)[1], "2 jobs · 1 job can't be read: codex a 4m 10s 37k · codex b 5s 37k")
        alone = render.build(state(), ONE, viewed(feed(unreadable=2)), {}, NOW, home="/h")
        self.assertEqual(lines(alone)[1], "2 jobs can't be read")
        self.assertEqual(warned(alone), [])

    def test_one_account_is_unnamed(self):
        tree = self.build(held={"default": reading(39)})
        self.assertEqual(lines(tree)[1], "Claude week: 39%")

    def test_two_accounts_with_five_hours_and_warning(self):
        held = {"/h/.claude-p": reading(39), "/h/.claude-w": reading(86, five=62)}
        tree = self.build([row("fix")], held=held, config=TWO)
        self.assertEqual(lines(tree)[1], "codex fix 4m 10s 37k   Claude week: personal 39% · work 86% (5h 62%)")
        self.assertEqual(warned(tree), ["work", "86%", "(", "5h", "62%)"])

    def test_five_hours_only_from_its_level(self):
        held = {"/h/.claude-p": reading(39, five=49), "/h/.claude-w": reading(40, five=50)}
        self.assertEqual(lines(self.build(held=held, config=TWO))[1],
                         "Claude week: personal 39% · work 40% (5h 50%)")

    def test_a_stale_or_reset_reading_shows_a_question_mark_in_its_place(self):
        held = {"/h/.claude-p": reading(39, read_at=NOW - 16 * 60), "/h/.claude-w": reading(86, resets=NOW - 1)}
        tree = self.build(held=held, config=TWO)
        self.assertEqual(lines(tree)[1], "Claude week: personal ? · work ?")
        self.assertEqual(colored(tree, render.DIM), ["?", "?"])  # dim: the tool's answer says why

    def test_a_failed_read_is_not_zero(self):
        failed = {"/h/.claude-p": {"failure": {"at": NOW, "error": "exit 1"}}, "/h/.claude-w": reading(20)}
        self.assertEqual(lines(self.build(held=failed, config=TWO))[1], "Claude week: personal ? · work 20%")
        only_failed = {"/h/.claude-p": {"failure": {"at": NOW, "error": "exit code 1"}}}
        self.assertEqual(lines(self.build(held=only_failed, config=TWO))[1], "Claude week: personal ? · work ?")
        self.assertEqual(len(lines(self.build(held={}, config=TWO))), 1)  # nothing read yet

    def test_a_sole_account_whose_first_read_failed_shows_a_question_mark(self):
        failed = {"default": {"failure": {"at": NOW, "error": "timed out"}}}
        self.assertEqual(lines(self.build(held=failed))[1], "Claude week: ?")

    def test_a_reading_from_the_future_is_stale(self):
        held = {"default": reading(39, read_at=NOW + 3600)}
        self.assertEqual(lines(self.build(held=held))[1], "Claude week: ?")
        close = {"default": reading(39, read_at=NOW + 2)}  # within a few seconds: clocks differ a little
        self.assertEqual(lines(self.build(held=close))[1], "Claude week: 39%")

    def test_usage_words_never_break_at_a_hyphen(self):
        node = render.word_node("acct-a", "base")
        self.assertEqual(node["type"], "row")
        self.assertEqual(node["props"], {"gap": 0, "wrap": "nowrap"})
        self.assertEqual([text_of(c) for c in node["children"]], ["acct-", "a"])
        self.assertEqual(render.word_node("39%", "warn"),
                         {"type": "text", "children": ["39%"], "props": {"color": render.WARN}})

    def test_an_account_name_with_a_space_is_two_words(self):
        spaced = settings.Settings(accounts=accounts(("my acct", "/h/.claude-p"), ("work", "/h/.claude-w")),
                                   is_default_account=False)
        tree = self.build(held={"/h/.claude-p": reading(10)}, config=spaced)
        self.assertEqual(lines(tree)[1], "Claude week: my acct 10% · work ?")

    def test_usage_and_jobs_can_be_turned_off(self):
        held = {"default": reading(39)}
        off = settings.Settings(accounts=ONE.accounts, show_usage=False, show_jobs=False)
        self.assertEqual(len(lines(self.build([row("fix")], held=held, config=off))), 1)

    def test_a_settings_problem_names_the_settings(self):
        note = "aresx: warn_at unused (see codex-statusline.conf)"
        tree = self.build([row("fix")], settings_notes=[(note, "base")])
        self.assertEqual(lines(tree)[1], f"{note}: codex fix 4m 10s 37k")
        problems = [settings.Problem(n, "...") for n in ("warn_at", "line 3", "warn_at", "a", "b")]
        self.assertEqual(render.settings_note(problems),
                         "aresx: warn_at, line 3, a ... unused (see codex-statusline.conf)")

    def test_the_warning_can_be_off_and_the_five_hour_figure_never_or_always(self):
        held = {"/h/.claude-p": reading(99, five=99), "/h/.claude-w": reading(10, five=1)}
        off = settings.parse("usage_warning = off\nfive_hour = never\nclaude_accounts = personal=/h/.claude-p, "
                             "work=/h/.claude-w\n", env={}, home="/h")
        tree = self.build(held=held, config=off)
        self.assertEqual(lines(tree)[1], "Claude week: personal 99% · work 10%")
        self.assertEqual(warned(tree), [])
        always = settings.parse("usage_warning = 95%\nfive_hour = always\nclaude_accounts = personal=/h/.claude-p, "
                                "work=/h/.claude-w\n", env={}, home="/h")
        tree = self.build(held=held, config=always)
        self.assertEqual(lines(tree)[1], "Claude week: personal 99% (5h 99%) · work 10% (5h 1%)")
        self.assertEqual(warned(tree), ["personal", "99%", "(", "5h", "99%)"])

    def test_the_line_color_by_its_plain_name(self):
        held = {"default": reading(39)}
        for name, color in (("blue", "blue"), ("purple", "magenta"), ("orange", "#D77757"), ("grey", render.DIM)):
            with self.subTest(name=name):
                config = settings.parse(f"line_color = {name}\n", env={}, home="/h")
                tree = self.build([row("fix")], held=held, config=config)
                self.assertIn(" fix 4m 10s 37k", colored(tree, color))
                self.assertIn("39%", colored(tree, color))
        plain = self.build([row("fix")], held=held)
        self.assertEqual([n for n in ("blue", "magenta", "#D77757") if colored(plain, n)], [])

    def test_job_details_name_only_and_time_only(self):
        for detail, shown in (("name only", "codex fix"), ("time only", "codex fix 4m 10s"),
                              ("time and tokens", "codex fix 4m 10s 37k")):
            with self.subTest(detail=detail):
                config = settings.parse(f"job_details = {detail}\n", env={}, home="/h")
                self.assertEqual(lines(self.build([row("fix")], config=config))[1], shown)

    def test_codex_limits_hold_with_very_many_long_jobs(self):
        many = [row("x" * 60 + f"{i:03d}"[:0], started=NOW - i) for i in range(400)]
        accts = settings.Settings(accounts=accounts(*[(f"acct-{i}-x-y-z", f"/h/{i}") for i in range(12)]),
                                  is_default_account=False)
        held = {f"/h/{i}": reading(50 + i, five=60) for i in range(12)}
        tree = render.build(state(items=list(codex_items.COLOR_OF)), accts, viewed(feed(*many)), held, NOW, home="/h")
        measured = render.measure(tree)
        self.assertTrue(render.within_limits(tree), measured)

    def test_measure_counts_like_codex(self):
        tree = {"type": "col", "props": {"gap": 0}, "children": ["a", None, {"type": "text", "children": ["bé"]}]}
        self.assertEqual(render.measure(tree), {"bytes": len(json.dumps(tree, ensure_ascii=False,
                                                                        separators=(",", ":")).encode()),
                                                "nodes": 4, "depth": 2, "text": 4})
        deep = "x"
        for _ in range(17):
            deep = {"type": "text", "children": [deep]}
        self.assertFalse(render.within_limits(deep))
        self.assertFalse(render.within_limits({"type": "text", "children": ["y" * (16 * 1024 + 1)]}))
        self.assertFalse(render.within_limits({"type": "text", "children": ["z"] * 256}))

    def test_too_much_falls_back_to_a_short_text(self):
        huge = state(items=["thread-name"])
        huge["thread"]["name"] = "n" * 100
        with mock.patch.object(render, "within_limits", side_effect=lambda t: "too much" in text_of(t)):
            tree = render.build(huge, ONE, viewed(feed(row("fix"))), {}, NOW, home="/h")
        self.assertIn("aresx: too much to show", text_of(tree))


class CodexItems(unittest.TestCase):
    def test_default_items_in_codex_wording_and_colors(self):
        pairs = codex_items.items(state(), home="/h")
        self.assertEqual(pairs, [("gpt-6.2-sol high", "status-model"), ("/work/repo", "status-path"),
                                 ("parser work", "status-thread")])

    def test_the_other_items(self):
        snapshot = state(items=["model", "reasoning", "context-remaining", "context-used", "context-window-size",
                                "used-tokens", "total-input-tokens", "total-output-tokens", "five-hour-limit",
                                "weekly-limit", "codex-version", "thread-id", "run-state", "fast-mode",
                                "raw-output", "approval-mode", "task-progress", "provider", "bogus"])
        texts = [t for t, _ in codex_items.items(snapshot, home="/h")]
        self.assertEqual(texts, ["gpt-6.2-sol", "high", "Context 80% left", "Context 20% used", "272K window",
                                 "45K used", "120K in", "5K out", "5h 62% left", "weekly 39% left", "0.177.1",
                                 THREAD, "Ready", "Standard", "provider: openai"])

    def test_home_folder_is_a_tilde(self):
        self.assertEqual(codex_items.directory_text("/h/code/x", "/h"), "~/code/x")
        self.assertEqual(codex_items.directory_text("/h", "/h"), "~")
        self.assertEqual(codex_items.directory_text("/hx/y", "/h"), "/hx/y")

    def test_tokens_compact_as_codex_writes_them(self):
        self.assertEqual([codex_items.tokens_compact(v) for v in (0, 999, 1000, 1250, 12_500, 125_000, 999_499,
                                                                   999_500, 2_400_000)],
                         ["0", "999", "1K", "1.25K", "12.5K", "125K", "999K", "1M", "2.4M"])

    def test_limit_windows_pick_like_codex(self):
        weekly_only = state(items=["five-hour-limit", "weekly-limit"])
        weekly_only["account"]["rate_limits"][0].update(
            primary_limit={"used_percent": 10, "window_minutes": 10080, "resets_at": None}, secondary_limit=None)
        self.assertEqual([t for t, _ in codex_items.items(weekly_only)], ["weekly 90% left"])
        none = state(items=["five-hour-limit"], account={"rate_limits": []})
        self.assertEqual(codex_items.items(none), [])

    def test_git_branch_and_project_from_the_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp, "proj")
            (repo / ".git").mkdir(parents=True)
            (repo / ".git/HEAD").write_text("ref: refs/heads/feature-x\n")
            (repo / "sub").mkdir()
            snapshot = state(items=["git-branch", "project-name"], cwd=str(repo / "sub"))
            self.assertEqual(codex_items.wants_checkout(snapshot), str(repo / "sub"))
            held = codex_items.checkout(str(repo / "sub"))
            self.assertEqual(codex_items.items(snapshot, held=held),
                             [("feature-x", "status-branch"), ("proj", "status-path")])
            self.assertEqual(codex_items.items(snapshot), [])  # nothing read yet: left out
            elsewhere = codex_items.Checkout("/other", "main", "other")
            self.assertEqual(codex_items.items(snapshot, held=elsewhere), [])
            worktree = Path(tmp, "wt")
            worktree.mkdir()
            (repo / ".git/worktrees/wt").mkdir(parents=True)
            (repo / ".git/worktrees/wt/HEAD").write_text("0123abcd\n")
            (worktree / ".git").write_text(f"gitdir: {repo}/.git/worktrees/wt\n")
            snapshot = state(items=["git-branch", "project-name"], cwd=str(worktree))
            self.assertEqual(codex_items.items(snapshot, held=codex_items.checkout(str(worktree))),
                             [("wt", "status-path")])
        self.assertIsNone(codex_items.wants_checkout(state()))

    def test_odd_values_never_break_the_line(self):
        snapshot = state(items=["context-used", "model", 7, "thread-name"])
        snapshot["thread"]["usage"]["context"]["used_percentage"] = "lots"
        snapshot["thread"]["name"] = "bad\x1b[31mname"
        self.assertEqual(codex_items.items(snapshot), [("gpt-6.2-sol", "status-model"),
                                                       ("bad[31mname", "status-thread")])


class UsageText(unittest.TestCase):
    def test_reads_the_week_and_session_figures(self):
        figures = claude_usage.parse(USAGE_TEXT, NOW)
        self.assertEqual(figures["week"]["used_percent"], 64)
        self.assertEqual(figures["five_hour"]["used_percent"], 12)
        self.assertIsNotNone(figures["week"]["resets_at"])

    def test_colors_and_a_named_session_window(self):
        text = "\x1b[1mCurrent session (5h): 40% used\x1b[0m · resets 9pm\n"
        self.assertEqual(claude_usage.parse(claude_usage.ANSI.sub("", text), NOW)["five_hour"]["used_percent"], 40)

    def test_the_per_model_week_is_not_the_week(self):
        text = "Current week (Fable): 17% used · resets Dec 20 at 6pm (America/Chicago)\n"
        self.assertIsNone(claude_usage.parse(text, NOW))
        plain = "Current week: 33% used · resets Dec 20 at 6pm\n" + text
        self.assertEqual(claude_usage.parse(plain, NOW)["week"]["used_percent"], 33)

    def test_text_without_figures_is_a_failed_read(self):
        for text in ("", "Claude configuration file not found at: /x/.claude.json\n",
                     "Current week (all models): lots used\n", "Usage is unavailable for this account.\n"):
            self.assertIsNone(claude_usage.parse(text, NOW), text)

    def test_reset_times(self):
        from zoneinfo import ZoneInfo
        import datetime as dt
        chicago = ZoneInfo("America/Chicago")
        now = dt.datetime(2026, 12, 16, 23, 30, tzinfo=chicago).timestamp()
        at = claude_usage.reset_time("· resets Dec 20 at 6pm (America/Chicago)", now)
        self.assertEqual(at, dt.datetime(2026, 12, 20, 18, 0, tzinfo=chicago).timestamp())
        midnight = claude_usage.reset_time("· resets Dec 17 at 12am (America/Chicago)", now)
        self.assertEqual(midnight, dt.datetime(2026, 12, 17, 0, 0, tzinfo=chicago).timestamp())
        later = claude_usage.reset_time("· resets 3:30am (America/Chicago)", now)
        self.assertEqual(later, dt.datetime(2026, 12, 17, 3, 30, tzinfo=chicago).timestamp())
        new_year = claude_usage.reset_time("resets Jan 2 at 9am (America/Chicago)", now)
        self.assertEqual(new_year, dt.datetime(2027, 1, 2, 9, 0, tzinfo=chicago).timestamp())
        self.assertIsNone(claude_usage.reset_time("resets soon", now))
        self.assertIsNone(claude_usage.reset_time("resets Feb 30 at 1pm", now))
        self.assertIsNotNone(claude_usage.reset_time("resets 6pm (Not/AZone)", now))

    def test_read_account_runs_claude_with_the_accounts_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp, "claude")
            fake.write_text("#!/bin/sh\necho \"dir=${CLAUDE_CONFIG_DIR:-unset} args=$*\" >&2\n"
                            f"cat <<'EOF'\n{USAGE_TEXT}EOF\n")
            fake.chmod(0o755)
            env = {"PATH": os.environ["PATH"], "CLAUDE_CONFIG_DIR": "/elsewhere"}
            got, error = claude_usage.read_account(settings.Account("w", "/h/.claude-w"), str(fake), env=env,
                                                   now=lambda: NOW)
            self.assertIsNone(error)
            self.assertEqual(got["read_at"], NOW)
            self.assertEqual(got["week"]["used_percent"], 64)
            fake.write_text("#!/bin/sh\necho \"Claude configuration file not found\"\n")
            got, error = claude_usage.read_account(settings.Account("d", None), str(fake), env=env)
            self.assertEqual((got, error), (None, "no figures"))
            fake.write_text("#!/bin/sh\necho \"Not logged in\" >&2\nexit 1\n")
            self.assertEqual(claude_usage.read_account(settings.Account("d", None), str(fake), env=env),
                             (None, "exit code 1"))
            _, error = claude_usage.read_account(settings.Account("d", None), str(Path(tmp, "missing")), env=env)
            self.assertEqual(error, "not found")

    def test_the_default_account_runs_without_a_config_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp, "claude")
            fake.write_text("#!/bin/sh\necho \"Current week (all models): ${CLAUDE_CONFIG_DIR:-7}% used\"\n")
            fake.chmod(0o755)
            env = {"PATH": os.environ["PATH"], "CLAUDE_CONFIG_DIR": "/elsewhere"}
            got, _ = claude_usage.read_account(settings.Account("d", None), str(fake), env=env)
            self.assertEqual(got["week"]["used_percent"], 7)


class ClaudeReads(unittest.TestCase):
    """How a usage read finds and runs `claude`, and that nothing it starts outlives it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pids = Path(self.tmp.name, "pids")

    def fake(self, body, name="claude"):
        fake = Path(self.tmp.name, name)
        fake.write_text("#!/bin/sh\n" + body)
        fake.chmod(0o755)
        return fake

    def gone(self, pid, within=5):
        deadline = time.monotonic() + within
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.05)
        return False

    def child_pids(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.pids.exists() and len(self.pids.read_text().split()) == 2:
                return [int(p) for p in self.pids.read_text().split()]
            time.sleep(0.05)
        self.fail("the fake claude didn't start")

    def hook_like(self):
        """A fake claude whose 'startup hook' leaves a long-running child in its process group."""
        return self.fake(f"sleep 60 &\necho \"$$ $!\" > {self.pids}\nsleep 60\n")

    def test_claude_bin_is_found_like_the_job_launcher_finds_it(self):
        """~ is expanded and PATH is searched (claude.binary); a relative path is refused."""
        fake = self.fake('echo "Current week (all models): 9% used"\n')
        account = settings.Account("d", None)
        with mock.patch.dict(os.environ, {"HOME": self.tmp.name}):
            got, error = claude_usage.read_account(account, env={"CLAUDE_BIN": "~/claude", "PATH": "/usr/bin:/bin"})
        self.assertEqual((got["week"]["used_percent"], error), (9, None))
        got, _ = claude_usage.read_account(account, env={"PATH": f"{self.tmp.name}:/usr/bin:/bin"})
        self.assertEqual(got["week"]["used_percent"], 9)
        with mock.patch.object(claude_usage.subprocess, "Popen", side_effect=AssertionError("ran")):
            self.assertEqual(claude_usage.read_account(account, env={"CLAUDE_BIN": "./claude", "PATH": "/bin"}),
                             (None, "CLAUDE_BIN is relative"))
            self.assertEqual(claude_usage.read_account(account, env={"CLAUDE_BIN": "nope-claude", "PATH": "/bin"}),
                             (None, "not found"))
        self.assertIsNotNone(server.environment_problems({"CLAUDE_BIN": "bin/claude"}))
        self.assertEqual(server.environment_problems({"CLAUDE_BIN": "claude-beta"}), ())

    def test_a_read_that_times_out_ends_with_its_whole_process_group(self):
        """A startup hook's child is killed with the read."""
        fake = self.hook_like()
        started = time.monotonic()
        got = claude_usage.read_account(settings.Account("d", None), str(fake), timeout=1,
                                        env={"PATH": os.environ["PATH"]})
        self.assertEqual(got, (None, "timed out"))
        self.assertLess(time.monotonic() - started, 10)
        for pid in self.child_pids():
            self.assertTrue(self.gone(pid), pid)

    def test_what_a_finished_read_left_running_ends_with_it(self):
        fake = self.fake(f"sleep 60 >/dev/null 2>&1 &\necho \"$$ $!\" > {self.pids}\n"
                         'echo "Current week (all models): 9% used"\n')
        got, error = claude_usage.read_account(settings.Account("d", None), str(fake),
                                               env={"PATH": os.environ["PATH"]})
        self.assertEqual((got["week"]["used_percent"], error), (9, None))
        for pid in self.child_pids():
            self.assertTrue(self.gone(pid), pid)

    def test_stopping_ends_a_running_read_and_starts_no_more(self):
        fake = self.hook_like()
        stopping = threading.Event()
        result = []
        reader = threading.Thread(target=lambda: result.append(claude_usage.read_account(
            settings.Account("d", None), str(fake), timeout=60, env={"PATH": os.environ["PATH"]},
            stopping=stopping)))
        reader.start()
        pids = self.child_pids()
        started = time.monotonic()
        stopping.set()
        reader.join(10)
        self.assertLess(time.monotonic() - started, 2)  # the owner wakes at once
        self.assertEqual(result, [(None, "stopped")])
        for pid in pids:
            self.assertTrue(self.gone(pid), pid)
        with mock.patch.object(claude_usage.subprocess, "Popen", side_effect=AssertionError("ran")):
            self.assertEqual(claude_usage.read_account(settings.Account("d", None), str(fake), stopping=stopping,
                                                       env={"PATH": os.environ["PATH"]}), (None, "stopped"))

    def test_an_exited_unreaped_child_has_no_info(self):
        """The ground the kill-before-reap order stands on (processes.info): a leader that has exited but is not yet
        reaped reads as None, while its pid, and so its group id, is still taken."""
        import subprocess
        from aresx import processes
        child = subprocess.Popen(["/bin/sh", "-c", "exit 3"], start_new_session=True)
        self.addCleanup(child.wait)
        deadline = time.monotonic() + 5
        while processes.info(child.pid) is not None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIsNone(processes.info(child.pid))
        os.kill(child.pid, 0)  # still there: a zombie, not reaped
        self.assertIsNone(child.returncode)
        self.assertEqual(child.wait(5), 3)
        running = subprocess.Popen(["/bin/sleep", "5"], start_new_session=True)
        try:
            self.assertIsNotNone(processes.info(running.pid))
        finally:
            running.kill()
            running.wait()

    def test_the_group_is_killed_before_the_reap_and_never_after(self):
        """For a normal end, a timeout and a stop: killpg on the read's group, then the reap, then nothing."""
        events = []
        real_killpg, real_waitpid = os.killpg, os.waitpid

        def killpg(pgid, sig):
            events.append(("killpg", pgid))
            return real_killpg(pgid, sig)

        def waitpid(pid, options):
            got = real_waitpid(pid, options)
            if got[0]:
                events.append(("reap", got[0]))
            return got
        finished = self.fake(f"sleep 60 >/dev/null 2>&1 &\necho \"$$ $!\" > {self.pids}\n"
                             'echo "Current week (all models): 9% used"\n', name="finished")
        hanging = self.hook_like()
        for how in ("normal end", "timeout", "stop"):
            with self.subTest(how=how):
                events.clear()
                self.pids.unlink(missing_ok=True)
                stopping = threading.Event()
                if how == "stop":
                    threading.Thread(target=lambda: (self.child_pids(), stopping.set()), daemon=True).start()
                with mock.patch.object(os, "killpg", killpg), mock.patch.object(os, "waitpid", waitpid):
                    got = claude_usage.read_account(settings.Account("d", None),
                                                    str(finished if how == "normal end" else hanging),
                                                    timeout=1 if how == "timeout" else 30, stopping=stopping,
                                                    env={"PATH": os.environ["PATH"]})
                expected = {"normal end": 9, "timeout": "timed out", "stop": "stopped"}[how]
                self.assertEqual(got[0]["week"]["used_percent"] if got[0] else got[1], expected)
                leader = self.child_pids()[0]
                mine = [e for e in events if e[1] == leader]
                self.assertEqual(mine, [("killpg", leader), ("reap", leader)])
                for pid in self.child_pids():
                    self.assertTrue(self.gone(pid), pid)

    def test_the_provider_ends_its_reads_when_it_exits(self):
        """Stdin closing, SIGTERM or SIGINT ends a running read's group, and its claim is given back."""
        import signal
        import subprocess
        fake = self.hook_like()
        for how in ("stdin", "sigterm", "sigint"):
            with self.subTest(how=how):
                self.pids.unlink(missing_ok=True)
                store_dir = Path(self.tmp.name, f"store-{how}")
                env = {"PATH": os.environ["PATH"], "HOME": self.tmp.name, "ARESX_JOBS_DIR": str(store_dir),
                       "XDG_CONFIG_HOME": str(Path(self.tmp.name, "config")), "CLAUDE_BIN": str(fake)}
                provider = subprocess.Popen([sys.executable, str(ROOT / "scripts/aresx-statusline")], env=env,
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL)
                self.addCleanup(lambda p=provider: p.poll() is None and p.kill())
                request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "resources/read",
                                      "params": {"uri": server.URI}}) + "\n"
                for _ in range(3):  # the first draw finds the settings, a later one starts the usage read
                    provider.stdin.write(request.encode())
                    provider.stdin.flush()
                    provider.stdout.readline()
                    time.sleep(0.3)
                pids = self.child_pids()
                if how == "stdin":
                    provider.stdin.close()
                else:
                    provider.send_signal(signal.SIGTERM if how == "sigterm" else signal.SIGINT)
                self.assertEqual(provider.wait(10), {"stdin": 0, "sigterm": 128 + signal.SIGTERM,
                                                     "sigint": 128 + signal.SIGINT}[how])
                provider.stdout.close()
                if how != "stdin":
                    provider.stdin.close()
                for pid in pids:
                    self.assertTrue(self.gone(pid), pid)
                held = claude_usage.Cache(store_dir).load()
                self.assertNotIn("claim", held.get("default", {}))
                self.assertNotIn("failure", held.get("default", {}))

    def test_a_signal_during_cleanup_is_ignored_and_the_group_still_ends(self):
        """A SIGTERM that arrives while close() runs can't cut it short: the read's group ends, its claim is given
        back and main returns."""
        import signal
        if threading.current_thread() is not threading.main_thread():
            self.skipTest("signal handlers need the main thread")
        fake = self.hook_like()
        clock = [NOW]
        with mock.patch.dict(os.environ, {"ARESX_JOBS_DIR": str(Path(self.tmp.name, "store"))}):
            provider = server.Provider(env={"PATH": os.environ["PATH"], "CLAUDE_BIN": str(fake)},
                                       clock=lambda: clock[0], read_jobs=lambda: feed(),
                                       load_settings=lambda env_: loaded("", self.tmp.name, env_), home="/h")
            provider.draw(state())  # the settings are read
            provider.settings.join(5)
            clock[0] += 1.5
            provider.draw(state())  # the usage pass starts the read
            pids = self.child_pids()
            real_close = provider.close

            def close():
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(0.2)  # the handler runs here, on the main thread, and must not raise
                real_close()
            provider.close = close
            with mock.patch.object(server, "Provider", lambda: provider):
                self.assertEqual(server.main(io.BytesIO(b""), io.StringIO()), 0)
            for pid in pids:
                self.assertTrue(self.gone(pid), pid)
            self.assertNotIn("claim", provider.cache().load().get("default", {}))


    def test_an_error_inside_the_wait_still_ends_the_group_before_the_reap(self):
        """Whatever escapes the wait (here EMFILE from the process lookup) still ends the
        group, killpg before the reap, and the error then reaches the pass as a failed read."""
        import errno
        events = []
        real_killpg, real_waitpid, real_info = os.killpg, os.waitpid, claude_usage.processes.info

        def killpg(pgid, sig):
            events.append(("killpg", pgid))
            return real_killpg(pgid, sig)

        def waitpid(pid, options):
            got = real_waitpid(pid, options)
            if got[0]:
                events.append(("reap", got[0]))
            return got

        def info(pid):
            if self.pids.exists() and len(self.pids.read_text().split()) == 2:
                raise OSError(errno.EMFILE, "Too many open files")
            return real_info(pid)
        fake = self.hook_like()
        with mock.patch.object(os, "killpg", killpg), mock.patch.object(os, "waitpid", waitpid), \
                mock.patch.object(claude_usage.processes, "info", info):
            with self.assertRaises(OSError):
                claude_usage.read_account(settings.Account("d", None), str(fake), timeout=30,
                                          env={"PATH": os.environ["PATH"]})
        leader = self.child_pids()[0]
        self.assertEqual([e for e in events if e[1] == leader], [("killpg", leader), ("reap", leader)])
        for pid in self.child_pids():
            self.assertTrue(self.gone(pid), pid)

    def started_read(self, store_dir):
        """A provider whose usage pass is running a read of the hook-like fake, and that read's pids."""
        fake = self.hook_like()
        clock = [NOW]
        patch = mock.patch.dict(os.environ, {"ARESX_JOBS_DIR": str(store_dir)})
        patch.start()
        self.addCleanup(patch.stop)
        provider = server.Provider(env={"PATH": os.environ["PATH"], "CLAUDE_BIN": str(fake)},
                                   clock=lambda: clock[0], read_jobs=lambda: feed(),
                                   load_settings=lambda env_: loaded("", self.tmp.name, env_), home="/h")
        self.addCleanup(lambda: (provider.stopping.set(), provider.usage_pass.join(5)))
        provider.draw(state())  # the settings are read
        provider.settings.join(5)
        clock[0] += 1.5
        provider.draw(state())  # the usage pass starts the read
        return provider, self.child_pids()

    def test_a_signal_while_leaving_takes_no_lock_and_cleanup_runs_to_its_end(self):
        """A SIGTERM that arrives inside an Event.set() on the way out
        never makes the handler take that lock again (it only sets a plain flag), and close() runs to its end."""
        import signal
        if threading.current_thread() is not threading.main_thread():
            self.skipTest("signal handlers need the main thread")
        provider, pids = self.started_read(Path(self.tmp.name, "store"))
        real_set = threading.Event.set
        depth, reentered, sent = [0], [], []

        def set_(event):
            if threading.current_thread() is not threading.main_thread():
                return real_set(event)
            depth[0] += 1
            try:
                if depth[0] > 1:
                    reentered.append(event)
                if not sent:
                    sent.append(True)
                    os.kill(os.getpid(), signal.SIGTERM)
                    time.sleep(0.2)  # a handler that runs here must not call set() again
                return real_set(event)
            finally:
                depth[0] -= 1
        with mock.patch.object(threading.Event, "set", set_), mock.patch.object(server, "Provider", lambda: provider):
            self.assertEqual(server.main(io.BytesIO(b""), io.StringIO()), 0)
        self.assertEqual((sent, reentered), ([True], []))
        self.assertTrue(provider.stopping.is_set())
        self.assertFalse(provider.usage_pass.thread.is_alive())
        for pid in pids:
            self.assertTrue(self.gone(pid), pid)
        self.assertNotIn("claim", provider.cache().load().get("default", {}))

    def test_sigint_ends_the_loop_like_sigterm_and_cant_cut_the_cleanup_short(self):
        """SIGINT ends the loop as SIGTERM does (exit status 130, no
        KeyboardInterrupt), and SIGINT, SIGTERM and SIGHUP sent during close() are held back and then ignored, so
        the read's group ends and its claim is given back."""
        import signal
        if threading.current_thread() is not threading.main_thread():
            self.skipTest("signal handlers need the main thread")
        provider, pids = self.started_read(Path(self.tmp.name, "store"))

        def lines_():
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(1)  # the handler raises here
            yield b""
        real_close, during = provider.close, []

        def close():
            for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                os.kill(os.getpid(), signum)
            time.sleep(0.2)
            during.append(provider.stopping.is_set())
            real_close()
        provider.close = close
        with mock.patch.object(server, "Provider", lambda: provider):
            with self.assertRaises(SystemExit) as raised:
                server.main(lines_(), io.StringIO())
        self.assertEqual(raised.exception.code, 128 + signal.SIGINT)
        self.assertEqual(during, [False])  # nothing interrupted close() before it set stopping
        self.assertTrue(provider.stopping.is_set())
        for pid in pids:
            self.assertTrue(self.gone(pid), pid)
        self.assertNotIn("claim", provider.cache().load().get("default", {}))


class SharedCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = claude_usage.Cache(Path(self.tmp.name))
        self.a, self.b = accounts(("a", "/h/a"), ("b", None))

    def claim(self, account, at, cache=None):
        return (cache or self.cache).claim(account, 300, lambda: at)

    def claims(self, cache, accounts_, period, now):
        return [a for a in accounts_ if cache.claim(a, period, lambda: now) is not None]

    def week(self, key="/h/a"):
        return self.cache.load()[key]["reading"]["week"]["used_percent"]

    def test_one_claim_per_period_across_providers(self):
        other = claude_usage.Cache(Path(self.tmp.name))
        self.assertEqual(self.claims(self.cache, [self.a, self.b], 300, NOW), [self.a, self.b])
        self.assertEqual(self.claims(other, [self.a, self.b], 300, NOW + 10), [])
        self.assertEqual(self.claims(other, [self.a], 300, NOW + 300), [self.a])
        self.assertEqual(oct(Path(self.tmp.name, ".statusline").stat().st_mode & 0o777), "0o700")
        self.assertEqual(oct(self.cache.file.stat().st_mode & 0o777), "0o600")

    def test_a_clock_that_went_back_claims_once_and_not_again(self):
        self.claim(self.a, NOW)
        self.assertEqual(self.claim(self.a, NOW - 1000)["at"], NOW - 1000)
        self.assertIsNone(self.claim(self.a, NOW - 990))

    def test_the_claim_decides_whose_outcome_is_kept(self):
        """The rollback sequence: window A claims, the clock goes back an hour, window B claims (A's claim lies
        ahead) and finishes first; A's late figure is never written, and neither is a late figure from a claim a
        period old."""
        first = self.claim(self.a, NOW + 3600)
        second = self.claim(self.a, NOW)
        self.assertIsNotNone(second)
        self.cache.settle(self.a, second, reading={"read_at": NOW, "week": {"used_percent": 12}})
        self.cache.settle(self.a, first, reading={"read_at": NOW + 3600, "week": {"used_percent": 90}})
        self.assertEqual(self.week(), 12)
        self.cache.settle(self.a, first, failure="timed out")
        self.assertNotIn("failure", self.cache.load()["/h/a"])
        slow = self.claim(self.a, NOW + 300)
        newer = self.claim(self.a, NOW + 600)
        self.cache.settle(self.a, slow, reading={"read_at": NOW + 300, "week": {"used_percent": 50}})
        self.cache.settle(self.a, newer, reading={"read_at": NOW + 600, "week": {"used_percent": 51}})
        self.assertEqual(self.week(), 51)

    def test_a_reading_deletes_the_failure_and_a_later_failure_is_kept(self):
        claim = self.claim(self.a, NOW)
        self.cache.settle(self.a, claim, failure="exit code 1")
        self.assertEqual(self.cache.load()["/h/a"]["failure"], {"at": NOW, "error": "exit code 1"})
        claim = self.claim(self.a, NOW + 300)
        self.cache.settle(self.a, claim, reading={"read_at": NOW + 300, "week": {"used_percent": 40}})
        self.assertNotIn("failure", self.cache.load()["/h/a"])
        claim = self.claim(self.a, NOW + 600)
        self.cache.settle(self.a, claim, failure="timed out")
        held = self.cache.load()["/h/a"]
        self.assertEqual((held["reading"]["week"]["used_percent"], held["failure"]["error"]), (40, "timed out"))
        future = settings.Settings(accounts=(self.a,), is_default_account=False)
        line = report.account_line(self.a, held, future, NOW + 3600 * 10)
        self.assertIn("the last read failed: timed out", line)

    def test_the_claims_time_is_taken_once_the_lock_is_held(self):
        """A 121 s stall before the lock (preparing the folder) can't leave an expired claim behind."""
        clock = [NOW]
        prepare = self.cache.prepare

        def slow_prepare():
            prepare()
            clock[0] += 121
        with mock.patch.object(self.cache, "prepare", slow_prepare):
            claim = self.cache.claim(self.a, 120, lambda: clock[0])
        self.assertEqual(claim["at"], NOW + 121)
        other = claude_usage.Cache(Path(self.tmp.name))
        self.assertIsNone(other.claim(self.a, 120, lambda: clock[0]))

    def test_an_overflowing_percentage_is_no_figure_and_every_claim_is_settled(self):
        self.assertIsNone(claude_usage.parse("Current week (all models): 1" + "9" * 400 + "% used"))
        self.assertIsNone(claude_usage.parse("Current week (all models): 1000% used"))
        self.assertEqual(claude_usage.parse("Current week (all models): 100% used")["week"]["used_percent"], 100)

        def broken(account):
            raise OverflowError("a figure too large")
        claude_usage.refresh(self.cache, [self.a], 300, read=broken, now=lambda: NOW)
        held = self.cache.load()["/h/a"]
        self.assertEqual(held["failure"]["error"], "failed")
        self.assertEqual(held["claim"]["at"], NOW)

    def test_the_lock_keeps_a_second_holder_out(self):
        self.cache.prepare()
        with self.cache.locked():
            started = time.monotonic()
            with mock.patch.object(claude_usage, "LOCK_TIMEOUT", 0.2):
                with self.assertRaises(store.Busy):
                    with claude_usage.Cache(Path(self.tmp.name)).locked():
                        pass
            self.assertLess(time.monotonic() - started, 2)
        with claude_usage.Cache(Path(self.tmp.name)).locked():
            pass

    def test_a_damaged_entry_never_stops_the_next_read(self):
        self.cache.prepare()
        self.cache.file.write_text(json.dumps({"version": claude_usage.SHAPE, "accounts": {
            "/h/a": {"claim": "soon", "reading": ["x"], "failure": 3}, "default": "bad"}}))
        self.assertEqual(self.cache.load(), {"/h/a": {}})
        self.assertEqual(self.claims(self.cache, [self.a, self.b], 300, NOW), [self.a, self.b])

    def test_a_missing_or_other_shape_cache_reads_as_empty_and_a_damaged_one_as_unreadable(self):
        self.assertEqual(self.cache.load(), {})  # no folder yet
        self.cache.prepare()
        self.assertEqual(self.cache.load(), {})  # no file yet
        self.cache.file.write_text(json.dumps({"version": 99, "accounts": {"x": {}}}))
        self.assertEqual(self.cache.load(), {})
        self.cache.file.write_text("{not json")
        with self.assertRaises(claude_usage.Unreadable):
            self.cache.load()

    def test_a_cache_that_cant_be_read_while_writes_work_never_launches_claude(self):
        """Reads failing (here PermissionError) are not an empty cache: no claim, no read, the error is
        held for the tool."""
        claim = self.claim(self.a, NOW)
        self.cache.settle(self.a, claim, reading={"read_at": NOW, "week": {"used_percent": 5}, "five_hour": None})
        before = self.cache.file.read_bytes()
        reads = []

        def read(account):
            reads.append(account.name)
            return None, "timed out"
        real_open = claude_usage.private.open_file

        def open_file(path, mode, **kwargs):
            if "r" in mode:
                raise PermissionError(13, "Permission denied")
            return real_open(path, mode, **kwargs)
        with mock.patch.object(claude_usage.private, "open_file", open_file):
            for later in (600, 1200, 1800):  # each pass is long past the period
                with self.assertRaises(claude_usage.Unreadable) as raised:
                    claude_usage.refresh(self.cache, [self.a, self.b], 300, read=read, now=lambda: NOW + later)
                self.assertIn("PermissionError", str(raised.exception))
        self.assertEqual(reads, [])
        self.assertEqual(self.cache.file.read_bytes(), before)  # nothing was claimed or written

    def test_each_account_is_claimed_right_before_its_own_read(self):
        """A slow first read can't let the second account's claim expire before its read starts."""
        claimed_during = {}
        clock = [NOW]

        def read(account):
            claimed_during[account.name] = {k: v.get("claim", {}).get("at") for k, v in self.cache.load().items()}
            clock[0] += 200  # each read takes longer than half the period
            return None, "timed out"
        claude_usage.refresh(self.cache, [self.a, self.b], 300, read=read, now=lambda: clock[0])
        self.assertEqual(claimed_during["a"], {"/h/a": NOW})  # b not claimed while a is read
        self.assertEqual(claimed_during["b"]["default"], NOW + 200)

    def test_an_account_no_longer_wanted_is_not_claimed(self):
        """Usage switched off (or the account removed) while account a is read: b is never claimed."""
        wanted = {self.a.key, self.b.key}

        def read(account):
            wanted.clear()  # the settings change during this read
            return {"read_at": NOW, "week": {"used_percent": 5}, "five_hour": None}, None
        claude_usage.refresh(self.cache, [self.a, self.b], 300, read=read, now=lambda: NOW,
                             wanted=lambda account: account.key in wanted)
        held = self.cache.load()
        self.assertEqual(held["/h/a"]["reading"]["week"]["used_percent"], 5)  # the running read is saved once
        self.assertNotIn("default", held)

    def test_a_stopped_pass_gives_its_claim_back_and_claims_nothing_more(self):
        stopping = threading.Event()

        def read(account):
            stopping.set()  # the provider exits during this read
            return None, "stopped"
        claude_usage.refresh(self.cache, [self.a, self.b], 300, read=read, now=lambda: NOW, stopping=stopping)
        held = self.cache.load()
        self.assertNotIn("claim", held["/h/a"])
        self.assertNotIn("failure", held["/h/a"])
        self.assertNotIn("default", held)
        self.assertEqual(self.claims(self.cache, [self.a], 300, NOW + 1), [self.a])  # another window may read it
        mine = {"id": "not-the-stored-one", "at": NOW}
        newer = self.claim(self.b, NOW + 2)
        self.cache.settle(self.b, mine)  # someone else's newer claim stays
        self.assertEqual(self.cache.load()["default"]["claim"], newer)

    def test_only_short_reasons_are_kept(self):
        """Raw output from claude or a hook never reaches the cache, the footer or the tool."""
        claim = self.claim(self.a, NOW)
        self.cache.settle(self.a, claim, failure="exit 1: token=abc123 https://private.example/x")
        self.assertEqual(self.cache.load()["/h/a"]["failure"]["error"], "failed")
        self.cache.file.write_text(json.dumps({"version": claude_usage.SHAPE, "accounts": {
            "/h/a": {"failure": {"at": NOW, "error": "exit 1: secret printed by a hook"}}}}))
        self.assertEqual(self.cache.load()["/h/a"]["failure"]["error"], "failed")
        for reason in claude_usage.REASONS + ("exit code 1", "exit code -9"):
            self.assertEqual(claude_usage.short_reason(reason), reason)

    def test_refresh_reads_each_due_account_once_without_the_lock(self):
        seen = []

        def read(account):
            with claude_usage.Cache(Path(self.tmp.name)).locked():  # the lock is free while claude runs
                seen.append(account.name)
            return ({"read_at": NOW, "week": {"used_percent": 5}, "five_hour": None}, None) if account is self.a \
                else (None, "exit code 1")
        claude_usage.refresh(self.cache, [self.a, self.b], 300, read=read, now=lambda: NOW)
        claude_usage.refresh(self.cache, [self.a, self.b], 300, read=read, now=lambda: NOW + 1)
        self.assertEqual(seen, ["a", "b"])
        held = self.cache.load()
        self.assertEqual(held["/h/a"]["reading"]["week"]["used_percent"], 5)
        self.assertEqual(held["default"]["failure"]["error"], "exit code 1")


class Settings(unittest.TestCase):
    def test_defaults(self):
        got = settings.parse(None, env={}, home="/h")
        self.assertEqual((got.which, got.usage_minutes, got.warn_at, got.five_hour_from), ("this session", 5, 85, 50))
        self.assertEqual(got.accounts, accounts(("Claude", None)))
        self.assertTrue(got.is_default_account)
        self.assertEqual(got.problems, ())

    def test_the_environments_account_is_the_default(self):
        got = settings.parse("", env={"CLAUDE_CONFIG_DIR": "~/.claude-x"}, home="/h")
        self.assertEqual(got.accounts, accounts(("Claude", "/h/.claude-x")))
        relative = settings.parse("", env={"CLAUDE_CONFIG_DIR": "rel"}, home="/h")
        self.assertEqual(relative.accounts, ())
        self.assertEqual([p.name for p in relative.problems], ["CLAUDE_CONFIG_DIR"])

    def test_every_value(self):
        text = """# a note
which_jobs = all
claude_accounts = personal=~/.claude-p, work = /w/.claude, home=default
usage_minutes = 7.5
warn_at = 90
five_hour_from = 101
show_jobs = off
show_usage = yes
show_time = false
show_tokens = 0
show_stage = no
"""
        got = settings.parse(text, env={}, home="/h")
        self.assertEqual(got.which, "all")
        self.assertEqual(got.accounts, accounts(("personal", "/h/.claude-p"), ("work", "/w/.claude"), ("home", None)))
        self.assertFalse(got.is_default_account)
        self.assertEqual((got.usage_minutes, got.warn_at, got.five_hour_from), (7.5, 90, 100))
        self.assertEqual((got.show_jobs, got.show_usage, got.show_time, got.show_tokens, got.show_stage),
                         (False, True, False, False, False))
        self.assertEqual(got.problems, ())

    def test_bad_entries_are_named_and_their_defaults_used(self):
        text = """which_jobs = mine
warn_at = lots
usage_minutes = 1
show_time = maybe
colour = blue
just words
claude_accounts = a=rel, =x, b=/b, b=/c, c=/b, toolongname-toolongname-x=/d, e\x07=/e
warn_at = 70
"""
        got = settings.parse(text, env={}, home="/h")
        self.assertEqual(got.which, "this session")
        self.assertEqual(got.warn_at, 70)
        self.assertEqual(got.usage_minutes, settings.MIN_USAGE_MINUTES)
        self.assertTrue(got.show_time)
        self.assertEqual(got.accounts, accounts(("b", "/b")))
        self.assertEqual([p.name for p in got.problems],
                         ["line 5", "line 6", "warn_at", "which_jobs", "show_time", "usage_minutes", "account a",
                          "account =x", "account b", "account c", "account toolongname-toolongname-x",
                          "account e"])

    def test_the_file_and_its_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"XDG_CONFIG_HOME": tmp}
            got, file, found = settings.load(env, home="/h")
            self.assertEqual(file, Path(tmp, "aresx", settings.FILE_NAME))
            self.assertEqual((got.problems, found), ((), False))
            file.parent.mkdir()
            file.write_text("which_jobs = all\n")
            self.assertEqual(settings.load(env, home="/h")[0].which, "all")
            self.assertTrue(settings.load(env, home="/h").found)
            file.write_bytes(b"\xff\xfe")  # there but can't be read: a failed read, not defaults
            with self.assertRaises(settings.Unreadable) as raised:
                settings.load(env, home="/h")
            self.assertIn(str(file), str(raised.exception))
            self.assertIn("UnicodeDecodeError", str(raised.exception))
        got, file, _ = settings.load({"XDG_CONFIG_HOME": "relative"}, home="/h")
        self.assertEqual(file, Path.home() / ".config/aresx" / settings.FILE_NAME)
        self.assertEqual(got.problems[0].name, "XDG_CONFIG_HOME")

    def test_the_template_parses_to_the_defaults(self):
        self.assertEqual(settings.parse(settings.TEMPLATE, env={}, home="/h"), settings.parse(None, env={}, home="/h"))

    def test_the_template_writes_out_every_setting_once_with_its_choices(self):
        active = [line.partition("=")[0].strip() for line in settings.TEMPLATE.splitlines()
                  if line.strip() and not line.strip().startswith("#")]
        self.assertEqual(active, list(settings.SETTINGS))
        for name, choices in settings.CHOICES.items():
            line = next(line for line in settings.TEMPLATE.splitlines() if line.startswith(f"{name} ="))
            for choice in choices:
                self.assertIn(choice, line)  # the note names every choice
            for choice in choices:
                got = settings.parse(settings.rewrite(settings.TEMPLATE, name, choice), env={}, home="/h")
                self.assertEqual((got.problems, got.value_of(name)), ((), choice), (name, choice))
        self.assertNotIn("usage_minutes", settings.TEMPLATE)

    def test_a_setting_of_an_earlier_version_is_read_until_its_new_one_is_set(self):
        old = settings.parse("warn_at = 70\nfive_hour_from = 0\nshow_tokens = off\nshow_usage = off\n",
                             env={}, home="/h")
        self.assertEqual((old.warn_at, old.five_hour_from, old.show_tokens, old.show_usage), (70, 0, False, False))
        self.assertEqual([old.value_of(n) for n in ("usage_warning", "five_hour", "job_details", "usage_where")],
                         ["70%", "always", "time only", "off"])
        new = settings.parse("warn_at = 70\nusage_warning = off\nfive_hour_from = 0\nfive_hour = never\n"
                             "show_tokens = off\njob_details = time and tokens\nshow_usage = off\n"
                             "usage_where = status line\n", env={}, home="/h")
        self.assertEqual((new.warn_at, new.five_hour_from, new.show_tokens, new.show_usage, new.problems),
                         (None, None, True, True, ()))
        # The warning takes a bare number of its choices too.
        self.assertEqual(settings.parse("usage_warning = 75\n", env={}, home="/h").warn_at, 75)
        refused = settings.parse("usage_warning = 90%\nline_color = pink\n", env={}, home="/h")
        self.assertEqual([p.name for p in refused.problems], ["usage_warning", "line_color"])
        self.assertEqual((refused.warn_at, refused.color), (85, "normal"))

    def test_the_file_is_written_on_the_first_run_and_never_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"XDG_CONFIG_HOME": tmp}
            got = settings.load(env, home="/h", create_missing=True)
            self.assertTrue(got.found)
            self.assertEqual(got.file.read_text(), settings.TEMPLATE)
            self.assertEqual(got.settings, settings.parse(None, env={}, home="/h"))
            got.file.write_text("display = off\n")
            self.assertFalse(settings.load(env, home="/h", create_missing=True).settings.is_on)
            self.assertEqual(got.file.read_text(), "display = off\n")
        with tempfile.TemporaryDirectory() as tmp:  # a folder that can't be written: every default, no failure
            os.chmod(tmp, 0o500)
            try:
                got = settings.load({"XDG_CONFIG_HOME": tmp}, home="/h", create_missing=True)
            finally:
                os.chmod(tmp, 0o700)
            self.assertEqual((got.found, got.settings.problems), (False, ()))
            self.assertFalse(Path(tmp, "aresx").exists())

    def test_accounts_are_found_in_the_home_folder(self):
        with tempfile.TemporaryDirectory() as home:
            Path(home, ".claude.json").write_text("{}")
            for name, signed_in in (("work", True), ("old", False), ("x", True)):
                Path(home, f".claude-{name}").mkdir()
                if signed_in:
                    Path(home, f".claude-{name}", ".claude.json").write_text("{}")
            Path(home, ".claude").mkdir()  # not an account of its own
            found = settings.find_accounts({}, home)
            self.assertEqual(found, accounts(("main", None), ("work", f"{home}/.claude-work"), ("x", f"{home}/.claude-x")))
            got = settings.parse("", env={}, home=home, found=found)
            self.assertEqual((got.accounts, got.is_default_account, got.is_listed),
                             (accounts(("Claude", None)), True, False))
            self.assertIn(f"work ({home}/.claude-work)", "\n".join(report.settings_lines(got)))
            self.assertIn("Add one with the settings tool or edit claude_accounts",
                          "\n".join(report.settings_lines(got)))
            # A saved list is read as it is; what is found is only offered.
            listed = settings.parse("claude_accounts = me=default\n", env={}, home=home, found=found)
            self.assertEqual((listed.accounts, listed.is_listed), (accounts(("me", None)), True))
            # One found account is shown unnamed.
            one = settings.parse("", env={}, home=home, found=found[:1])
            self.assertTrue(one.is_default_account)
            # CLAUDE_CONFIG_DIR elsewhere, holding a sign-in, is found too.
            other = Path(home, "elsewhere", ".claude-b")
            other.mkdir(parents=True)
            Path(other, ".claude.json").write_text("{}")
            self.assertEqual(settings.find_accounts({"CLAUDE_CONFIG_DIR": str(other)}, home)[-1],
                             settings.Account("b", str(other)))
        self.assertEqual(settings.find_accounts({}, "/nowhere/at/all"), ())

    def test_environment_home_without_a_sign_in_record_takes_priority_over_found_accounts(self):
        with tempfile.TemporaryDirectory() as home:
            Path(home, ".claude.json").touch()
            custom = Path(home, "custom")
            custom.mkdir()
            env = {"CLAUDE_CONFIG_DIR": str(custom)}
            found = settings.find_accounts(env, home)
            self.assertEqual(settings.parse("", env, home, found).accounts, accounts(("Claude", str(custom))))

    def test_discovered_names_remain_unique_at_the_length_limit(self):
        long = "x" * settings.NAME_LIMIT
        home = "/example"
        custom = f"/elsewhere/{long}c"
        calls = 0

        def guarded_any(values):
            nonlocal calls
            calls += 1
            self.assertLess(calls, 20, "discovery tried the same name repeatedly")
            return any(values)

        with mock.patch.object(settings.os, "listdir", return_value=[f".claude-{long}{c}" for c in "ab"]), \
                mock.patch.object(settings, "_is_file", return_value=True), \
                mock.patch.object(settings, "any", guarded_any, create=True):
            found = settings.find_accounts({"CLAUDE_CONFIG_DIR": custom}, home)
        self.assertEqual([a.name for a in found], ["main", long, long[:-2] + "-2", long[:-2] + "-3"])

    def test_tool_accepts_found_folders_and_refuses_other_folders(self):
        with tempfile.TemporaryDirectory() as home:
            config = f"{home}/custom"
            env = {"XDG_CONFIG_HOME": home, "CLAUDE_CONFIG_DIR": config}
            file, _ = settings.path(env)
            file.parent.mkdir()
            original = "claude_accounts = personal=/example/hand-picked\n"
            file.write_text(original)
            with self.assertRaisesRegex(settings.Refused, "settings file by hand"):
                settings.set_value("claude_accounts", "work=/example/other", env, home)
            self.assertEqual(file.read_text(), original)
            self.assertEqual(settings.load(env, home).settings.accounts, accounts(("personal", "/example/hand-picked")))
            work = Path(home, ".claude-work")
            work.mkdir()
            (work / ".claude.json").touch()
            settings.set_value("claude_accounts", f"main=default, work=~/.claude-work, custom={config}", env, home)
            self.assertEqual(settings.load(env, home).settings.accounts,
                             accounts(("main", None), ("work", str(work)), ("custom", config)))

    def test_tool_reparses_account_values_before_writing(self):
        with tempfile.TemporaryDirectory() as home:
            env = {"XDG_CONFIG_HOME": home}
            file, _ = settings.path(env)
            file.parent.mkdir()
            original = b"claude_accounts = personal=default\n"
            file.write_bytes(original)
            for suffix in ("Team  Work", "Team #2", "Team\nusage_where = off"):
                with self.subTest(suffix=suffix):
                    folder = Path(home, f".claude-{suffix}")
                    folder.mkdir()
                    (folder / ".claude.json").touch()
                    value = f"work={folder}, personal=default"
                    if suffix == "Team  Work":
                        settings.set_value("claude_accounts", value, env, home)
                        self.assertEqual(settings.load(env, home).settings.accounts,
                                         accounts(("work", str(folder)), ("personal", None)))
                        file.write_bytes(original)
                    else:
                        with self.assertRaisesRegex(settings.Refused, "read back"):
                            settings.set_value("claude_accounts", value, env, home)
                        self.assertEqual(file.read_bytes(), original)

    def test_tool_edits_the_winning_line_and_preserves_notes_and_line_endings(self):
        with tempfile.TemporaryDirectory() as home:
            env = {"XDG_CONFIG_HOME": home}
            file, _ = settings.path(env)
            file.parent.mkdir()
            file.write_bytes(b"# display = off  # notes from testing\r\n"
                             b"usage_warning = 75%\r\nusage_warning = 95%\r\n# last note")
            settings.set_value("usage_warning", "off", env, home)
            settings.set_value("display", "off", env, home)
            self.assertEqual(file.read_bytes(), b"# display = off  # notes from testing\r\ndisplay = off\r\n"
                             b"# usage_warning = 75%   (replaced by the line below)\r\n"
                             b"usage_warning = off\r\n# last note")
            file.write_bytes(b"# line_color = blue             # normal, grey, blue, green, cyan, purple, orange")
            settings.set_value("line_color", "green", env, home)
            self.assertEqual(file.read_bytes(),
                             b"line_color = green            # normal, grey, blue, green, cyan, purple, orange")

    def test_tool_holds_the_lock_through_read_and_replace(self):
        with tempfile.TemporaryDirectory() as home:
            env = {"XDG_CONFIG_HOME": home}
            file, _ = settings.path(env)
            settings.create(file)
            replacing = threading.Event()
            resume = threading.Event()
            real_replace = os.replace
            errors = []

            def replace(source, target):
                if threading.current_thread() is first:
                    replacing.set()
                    if not resume.wait(5):
                        raise TimeoutError("test did not release first writer")
                real_replace(source, target)

            def change(name):
                try:
                    settings.set_value(name, "off", env, home)
                except Exception as exc:
                    errors.append(exc)

            first = threading.Thread(target=change, args=("display",))
            second = threading.Thread(target=change, args=("usage_warning",))
            with mock.patch.object(settings.os, "replace", replace):
                first.start()
                try:
                    self.assertTrue(replacing.wait(5))
                    second.start()
                    second.join(0.2)
                    self.assertTrue(second.is_alive(), "second writer passed the held lock")
                finally:
                    resume.set()
                    first.join(5)
                    if second.ident is not None:
                        second.join(5)
            self.assertEqual(errors, [])
            got = settings.load(env, home).settings
            self.assertEqual((got.is_on, got.warn_at), (False, None))

    def test_first_run_links_the_full_template_and_keeps_a_file_that_won_the_race(self):
        with tempfile.TemporaryDirectory() as home:
            env = {"XDG_CONFIG_HOME": home}
            file, _ = settings.path(env)
            real_link = os.link

            def link(source, target):
                self.assertEqual(Path(source).read_text(), settings.TEMPLATE)
                self.assertEqual(Path(source).parent, file.parent)
                self.assertFalse(file.exists())
                file.write_text("display = off\n# saved from an editor\n")
                real_link(source, target)

            with mock.patch.object(settings.os, "link", side_effect=link) as published:
                got = settings.load(env, home, create_missing=True)
            published.assert_called_once()
            self.assertTrue(got.found)
            self.assertFalse(got.settings.is_on)
            self.assertEqual(file.read_text(), "display = off\n# saved from an editor\n")
            self.assertFalse(any(p.name.endswith(".tmp") for p in file.parent.iterdir()))

    def test_first_run_creates_the_file_in_place_where_the_folder_takes_no_hard_links(self):
        import errno
        for code in (errno.EPERM, errno.ENOTSUP, errno.EXDEV):
            with self.subTest(errno=errno.errorcode[code]), tempfile.TemporaryDirectory() as home:
                env = {"XDG_CONFIG_HOME": home}
                file, _ = settings.path(env)
                with mock.patch.object(settings.os, "link", side_effect=OSError(code, os.strerror(code))):
                    got = settings.load(env, home, create_missing=True)
                self.assertTrue(got.found)
                self.assertEqual(file.read_text(), settings.TEMPLATE)
                self.assertFalse(any(p.name.endswith(".tmp") for p in file.parent.iterdir()))
        with tempfile.TemporaryDirectory() as home:  # an editor's file that wins the race is kept here too
            env = {"XDG_CONFIG_HOME": home}
            file, _ = settings.path(env)

            def link(source, target):
                file.write_text("display = off\n")
                raise OSError(errno.EPERM, "Operation not permitted")

            with mock.patch.object(settings.os, "link", side_effect=link):
                self.assertFalse(settings.create(file))
            self.assertEqual(file.read_text(), "display = off\n")
        with tempfile.TemporaryDirectory() as home:  # a write that fails in place leaves no half file
            env = {"XDG_CONFIG_HOME": home}
            file, _ = settings.path(env)
            real_fsync = os.fsync
            calls = []

            def fsync(fd):
                calls.append(fd)
                if len(calls) == 2:
                    raise OSError(errno.ENOSPC, "No space left on device")
                real_fsync(fd)

            with mock.patch.object(settings.os, "link", side_effect=OSError(errno.EPERM, "Operation not permitted")), \
                    mock.patch.object(settings.os, "fsync", side_effect=fsync):
                self.assertFalse(settings.create(file))
            self.assertEqual(len(calls), 2)
            self.assertEqual([p.name for p in file.parent.iterdir() if not p.name.endswith(".lock")], [])

    def test_failed_first_run_without_hard_links_keeps_an_editors_replacement(self):
        import errno
        with tempfile.TemporaryDirectory() as home:
            file, _ = settings.path({"XDG_CONFIG_HOME": home})

            def fsync(fd):
                if file.exists():
                    replacement = file.with_suffix(".new")
                    replacement.write_text("display = off\n")
                    replacement.replace(file)
                    raise OSError(errno.ENOSPC, "No space left on device")

            with mock.patch.object(settings.os, "link", side_effect=OSError(errno.ENOTSUP, "No hard links")), \
                    mock.patch.object(settings.os, "fsync", side_effect=fsync):
                self.assertFalse(settings.create(file))
            self.assertEqual(file.read_text(), "display = off\n")

    def test_tool_keeps_folders_the_saved_list_holds(self):
        with tempfile.TemporaryDirectory() as home:
            env = {"XDG_CONFIG_HOME": home}
            file, _ = settings.path(env)
            file.parent.mkdir()
            file.write_text("claude_accounts = personal=/example/hand-picked\n")
            work = Path(home, ".claude-work")
            work.mkdir()
            (work / ".claude.json").touch()
            settings.set_value("claude_accounts", "personal=/example/hand-picked, work=~/.claude-work", env, home)
            self.assertEqual(settings.load(env, home).settings.accounts,
                             accounts(("personal", "/example/hand-picked"), ("work", str(work))))
            # It may be renamed too; a folder neither found nor saved is still refused.
            settings.set_value("claude_accounts", "mine=/example/hand-picked, work=~/.claude-work", env, home)
            with self.assertRaisesRegex(settings.Refused, "settings file by hand"):
                settings.set_value("claude_accounts", "mine=/example/hand-picked, other=/example/other", env, home)
            self.assertEqual(settings.load(env, home).settings.accounts,
                             accounts(("mine", "/example/hand-picked"), ("work", str(work))))

    def test_a_claude_config_dir_ending_in_a_slash_is_found_once(self):
        with tempfile.TemporaryDirectory() as home:
            work = Path(home, ".claude-work")
            work.mkdir()
            (work / ".claude.json").touch()
            env = {"XDG_CONFIG_HOME": home, "CLAUDE_CONFIG_DIR": "~/.claude-work/"}
            self.assertEqual(settings.find_accounts(env, home), accounts(("work", str(work))))
            settings.set_value("claude_accounts", "work=~/.claude-work", env, home)
            self.assertEqual(settings.load(env, home).settings.accounts, accounts(("work", str(work))))

    def test_replacement_follows_a_settings_symlink_and_leaves_existing_files_alone(self):
        with tempfile.TemporaryDirectory() as home:
            env = {"XDG_CONFIG_HOME": home}
            file, _ = settings.path(env)
            file.parent.mkdir()
            target = Path(home, "shared.conf")
            target.write_bytes(b"display = on\n")
            target.chmod(0o600)
            file.symlink_to(target)
            other = Path(home, "other")
            other.write_text("keep this")
            predictable = file.with_name(f".{file.name}.{os.getpid()}.tmp")
            predictable.symlink_to(other)
            settings.set_value("display", "off", env, home)
            self.assertEqual(other.read_text(), "keep this")
            self.assertTrue(file.is_symlink())
            self.assertEqual(target.read_bytes(), b"display = off\n")
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_failed_replace_and_fsync_leave_no_temporary_file(self):
        with tempfile.TemporaryDirectory() as home:
            env = {"XDG_CONFIG_HOME": home}
            file, _ = settings.path(env)
            settings.create(file)
            original = file.read_bytes()
            original_paths = set(file.parent.iterdir())
            for operation in ("replace", "fsync"):
                with self.subTest(operation=operation):
                    with mock.patch.object(settings.os, operation, side_effect=OSError("write failed")):
                        with self.assertRaisesRegex(OSError, "write failed"):
                            settings.set_value("display", "off", env, home)
                    self.assertEqual(file.read_bytes(), original)
                    self.assertEqual(set(file.parent.iterdir()), original_paths)

    def test_the_settings_tool_writes_one_line_and_keeps_the_rest(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"XDG_CONFIG_HOME": tmp}
            before, after, got, file = settings.set_value("usage_warning", "off", env, home="/h")
            self.assertEqual((before, after, got.warn_at), ("85%", "off", None))
            text = file.read_text()
            self.assertIn("usage_warning = off             # off, 75%, 85%, 95%", text)
            self.assertEqual(text.replace("usage_warning = off            ", "usage_warning = 85%            "),
                             settings.TEMPLATE)
            # An earlier version's file: its setting is put behind a #, the new one added.
            file.write_text("# a note of mine\nwarn_at = 70   # mine\nwhich_jobs = all\n")
            _, after, got, _ = settings.set_value("usage_warning", "95", env, home="/h")
            self.assertEqual((after, got.warn_at, got.which), ("95%", 95, "all"))
            self.assertEqual(file.read_text(), "# a note of mine\n# warn_at = 70   # mine   (replaced by usage_warning)\n"
                                               "which_jobs = all\nusage_warning = 95%\n")
            for name, value, reason in (("usage_warning", "90%", "usage_warning takes off, 75%, 85%, 95%"),
                                        ("warn_at", "90", "It is replaced by usage_warning"),
                                        ("claude_accounts", "a=rel", "must start with / or ~")):
                with self.subTest(name=name), self.assertRaises(settings.Refused) as raised:
                    settings.set_value(name, value, env, home="/h")
                self.assertIn(reason, str(raised.exception))
            self.assertIn("usage_warning = 95%", file.read_text())  # a refusal writes nothing

    def test_a_value_may_end_with_a_note(self):
        """`value   # note` is the value; a # inside a word is part of it."""
        got = settings.parse("show_jobs = off   # quiet\nclaude_accounts = a=/x#1, b=default # two\n"
                             "warn_at = 70#\n", env={}, home="/h")
        self.assertFalse(got.show_jobs)
        self.assertEqual(got.accounts, accounts(("a", "/x#1"), ("b", None)))
        self.assertEqual([p.name for p in got.problems], ["warn_at"])  # "70#" is no number
        right_after = settings.parse("claude_accounts=#ops=/work/ops\n", env={}, home="/h")
        self.assertEqual(right_after.accounts, accounts(("#ops", "/work/ops")))  # no whitespace before #: no note
        spaced = settings.parse("which_jobs = all # note\nshow_time = # on\n", env={}, home="/h")
        self.assertEqual((spaced.which, [p.name for p in spaced.problems]), ("all", ["show_time"]))

    def test_the_readmes_example_works_as_written_and_when_edited(self):
        readme = (ROOT / "README.md").read_text()
        part = readme[readme.index("## Jobs display in Codex"):readme.index("## Example sessions")]
        start = part.index("Settings are in")
        block = part[part.index("```text\n", start) + 8:part.index("```", part.index("```text\n", start) + 8)]
        got = settings.parse(block, env={}, home="/h")
        self.assertEqual(got.problems, ())
        self.assertEqual(got.accounts, accounts(("personal", None), ("work", "/h/.claude-work")))
        self.assertEqual((got.which, got.usage_minutes, got.warn_at, got.five_hour_from, got.show_jobs, got.is_on),
                         ("this session", 5, 85, 50, True, True))
        # Every setting of the template is in the example, with the template's defaults.
        self.assertEqual([line.partition("=")[0].strip() for line in block.splitlines()], list(settings.SETTINGS))
        edited = settings.parse(block.replace("jobs_where = status line", "jobs_where = off")
                                .replace("which_jobs = this session", "which_jobs = all"), env={}, home="/h")
        self.assertEqual((edited.problems, edited.show_jobs, edited.which), ((), False, "all"))


class JobsFromTheStore(unittest.TestCase):
    """The overview's records as the Codex row reads them, from a real job store."""

    def test_records_become_rows_and_this_thread_is_the_jobs_caller(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"ARESX_JOBS_DIR": tmp}):
            root = store.root()
            for label, state_, caller in (("ok-job", "completed", {"codex_thread": THREAD}),
                                          ("theirs", "failed", {"claude_session": "s"})):
                started = store.timestamp(time.time() - 30)
                job = store.new("claude", label, "local", "/work/repo", "opus", None, "read-only", caller=caller)
                job.update(state=state_, started=started, last_activity=started,
                           runs=[{"started": started, "ended": started, "state": state_, "error": None,
                                  "report": None}],
                           turns=[{"number": 1, "run": 1, "started": started, "ended": started, "outcome": state_,
                                   "error": None, "posted": True, "report": None, "model": "opus", "effort": None,
                                   "sandbox": "read-only", "duration": 1,
                                   "tokens": {"input": 1500, "cached": 0, "output": 500, "reasoning": 0}}])
                (root / label).mkdir(mode=0o700)
                store.save(root / label, job)
            (root / "broken").mkdir(mode=0o700)
            store.save(root / "broken", {"label": "broken"})
            got = jobs.read()
        self.assertEqual(got.unreadable, 1)
        by_name = {r.name: r for r in got.rows}
        self.assertEqual(by_name["ok-job"].session, THREAD)
        self.assertEqual((by_name["ok-job"].outcome, by_name["ok-job"].tokens), ("done", 2000))
        self.assertIsNone(by_name["theirs"].session)
        self.assertEqual(by_name["theirs"].outcome, "failed")

    def test_a_question_as_the_overview_gives_it_shows_until_it_is_answered(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "asker"
            path.mkdir(mode=0o700)
            job = store.new("codex", "asker", "local", "/work/repo", "m", None, "read-only")
            job.update(state="running", runs=[{"started": store.stamp(), "ended": None, "ask": 600}])
            question = store.add_question(path, job, "Both?")
            asking = jobs.job_row(overview.job_row(path, job))
            store.end_question(path, job, question, "answered", "Yes.")
            answered = jobs.job_row(overview.job_row(path, job))
        self.assertEqual(asking.asks, jobs.Question(store.epoch(question["time"]), store.epoch(question["expires"])))
        self.assertEqual((asking.outcome, answered.outcome, answered.asks), ("running", "running", None))

    def test_a_jobs_question_is_read_only_whole_and_while_its_run_can_take_an_answer(self):
        asks = {"number": 2, "text": "Both\u001b[2J?", "time": "2026-12-16T10:04:00.000Z",
                "expires": "2026-12-16T11:04:00.000Z", "count": 1}

        def of(**over):
            job = {"label": "fix", "agent": "codex", "state": "running", "run_started": "2026-12-16T10:00:00.000Z"}
            return jobs.job_row({**job, **over}).asks
        self.assertEqual(of(asks=asks), jobs.Question(1_797_415_440.0, 1_797_419_040.0))
        self.assertNotIn("Both", repr(of(asks=asks)))  # the row has no use for a model's text
        for other in ({}, {"asks": None}, {"asks": {**asks, "expires": None}}, {"asks": [asks]},
                      {"asks": asks, "state": "finishing"}, {"asks": asks, "state": "completed"}):
            self.assertIsNone(of(**other), other)

    def test_review_rows_and_review_jobs(self):
        data = {"jobs": [{"label": "r1-finder", "agent": "codex", "state": "running", "review": "r1",
                          "run_started": "2026-12-16T10:00:00.000Z"}],
                "reviews": [{"id": "r1", "name": "main..HEAD", "state": "running", "phase": "checking",
                             "started": "2026-12-16T10:00:00.000Z", "checks": {"done": 2, "total": 5},
                             "caller": {"codex_thread": THREAD}},
                            {"id": "r0", "state": "partial", "started": "2026-12-16T09:00:00.000Z",
                             "ended": "2026-12-16T09:30:00.000Z"},
                            {"state": "running"}]}
        rows = jobs.rows_of(data)
        self.assertEqual([(r.name, r.outcome, r.word, r.stage, r.session) for r in rows],
                         [("main..HEAD", "running", "running", "checking 2/5", THREAD),
                          ("r0", "failed", "partial", None, None)])



class Backgrounds(unittest.TestCase):
    """A held value leaves only with its state (background.View)."""

    def setUp(self):
        self.clock = [NOW]
        self.addCleanup(lambda: self.work.join(5))
        self.work = background.Background("test", lambda: "value", 1.0, lambda: self.clock[0])

    def test_current_waiting_and_stale(self):
        self.assertEqual(self.work.view(NOW)[2:4], ("waiting", 0))  # never wanted yet
        self.work.want()
        self.work.join(5)
        self.assertEqual(self.work.view(NOW + 15)[:4], ("value", NOW, "current", 15))
        self.assertEqual(self.work.view(NOW + 16)[2], "stale")
        self.clock[0] = NOW + 3600  # wanted again after an hour: a fresh read is on its way
        self.work.work = lambda: time.sleep(0.2) or "later"
        self.work.want()
        self.assertEqual(self.work.view(NOW + 3610)[2:4], ("waiting", 3610))
        self.assertEqual(self.work.view(NOW + 3616)[2], "stale")
        self.work.join(5)
        self.assertEqual(self.work.view(NOW + 3601)[:3], ("later", NOW + 3600, "current"))

    def test_a_time_ahead_of_now_is_never_current(self):
        self.work.want()
        self.work.join(5)
        self.clock[0] = NOW - 600  # the clock went back ten minutes
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.work.work = lambda: gate.wait(30)
        self.assertTrue(self.work.want())  # a clock that went back makes the read due at once
        self.assertEqual(self.work.view(NOW - 595)[2:4], ("waiting", 5))
        self.assertEqual(self.work.view(NOW - 580)[2:4], ("stale", 20))  # its age counts from when it was wanted

    def test_a_thread_that_cant_start_is_an_error_and_is_retried(self):
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            self.assertFalse(self.work.want())
        self.assertEqual(self.work.view(NOW).error, "RuntimeError: the read could not start")
        self.assertFalse(self.work.want())  # not again within `every`
        self.clock[0] += 1
        self.assertTrue(self.work.want())
        self.work.join(5)
        self.assertEqual(self.work.view(self.clock[0])[0::4], ("value", None))


    def test_a_run_whose_start_a_signal_cut_short_is_still_joined(self):
        """A signal's exception unwinds start() after the worker began (or
        before it reported itself started): join() still waits for that worker."""
        real_start = threading.Thread.start
        for when in ("after it started", "before it reported itself started"):
            with self.subTest(when=when):
                gate, finished = threading.Event(), []
                self.work.work = lambda: (gate.wait(30), finished.append(True))
                self.clock[0] += 2

                def start(thread):
                    if when == "after it started":
                        real_start(thread)
                    else:
                        real_start(threading.Timer(0.2, real_start, args=(thread,)))
                    raise SystemExit(143)  # what the signal handler raises inside start()
                with mock.patch.object(threading.Thread, "start", start):
                    with self.assertRaises(SystemExit):
                        self.work.want()
                real_start(threading.Timer(0.5, gate.set))
                self.work.join(5)
                self.assertEqual(finished, [True])


def call(provider, method, params=None, id_=1):
    line = json.dumps({"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}})
    return server.handle(provider, line)


class Fakes:
    def __init__(self, feed_=None):
        self.feed = feed_
        self.jobs_reads = 0
        self.account_reads = []

    def read_jobs(self):
        self.jobs_reads += 1
        return self.feed

    def read_account(self, account, env=None):
        self.account_reads.append(account.name)
        return {"read_at": NOW, "week": {"used_percent": 33, "resets_at": None}, "five_hour": None}, None


def loaded(text=None, tmp="/nowhere", env=None):
    return settings.Loaded(settings.parse(text, env=env or {}, home="/h"), Path(tmp, "codex-statusline.conf"),
                           text is not None)


def background_threads(name):
    return [t for t in threading.enumerate() if t.name == f"aresx {name}" and t.is_alive()]


class Protocol(unittest.TestCase):
    def test_display_switched_off_makes_a_pending_account_unwanted(self):
        provider = self.make(text="display = off\nclaude_accounts = a=/h/a, b=/h/b\n")
        self.warm(provider=provider)
        held = provider.settings.view(self.clock[0]).value
        self.assertFalse(provider._still_wanted(held.settings.accounts[1]))

    def test_a_settings_file_that_could_not_be_written_is_tried_once(self):
        tries, reads = [], []
        real_load = settings.load

        def load(*args, **kwargs):
            reads.append(kwargs.get("create_missing"))
            return real_load(*args, **kwargs)

        provider = self.make(env={"XDG_CONFIG_HOME": self.tmp.name}, load_settings=None)
        with mock.patch.object(settings, "create", side_effect=lambda file: tries.append(file) or False), \
                mock.patch.object(settings, "load", side_effect=load):
            self.warm(provider=provider, rounds=5)
        self.assertGreater(len(reads), 2)
        self.assertEqual(len(tries), 1)

    def test_settings_tool_requires_both_arguments_and_takes_bare_default(self):
        env = {"XDG_CONFIG_HOME": self.tmp.name}
        file, _ = settings.path(env)
        file.parent.mkdir()
        original = "claude_accounts = personal=default\n"
        file.write_text(original)
        provider = self.make(env=env)

        def call(**arguments):
            return server.respond(provider, "tools/call", {"name": "settings", "arguments": arguments})

        for arguments in ({"setting": "claude_accounts"}, {"setting": "claude_accounts", "value": ""},
                          {"setting": "display"}, {"value": "off"}, {"setting": "", "value": "off"}):
            with self.subTest(arguments=arguments):
                answer = call(**arguments)
                self.assertTrue(answer["isError"], answer)
                self.assertEqual(file.read_text(), original)
        self.assertFalse(call()["isError"])
        self.assertFalse(call(setting="claude_accounts", value="default")["isError"])
        self.assertEqual(settings.load(env, home="/h").settings.accounts, accounts(("Claude", None)))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.dict(os.environ, {"ARESX_JOBS_DIR": self.tmp.name})
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.settle)  # runs before the folder goes: no background read writes into a removed one
        self.fakes = Fakes(feed(row("fix")))
        self.clock = [NOW]
        self.provider = self.make()

    def make(self, env=None, text=None, **kwargs):
        options = dict(env={} if env is None else env, clock=lambda: self.clock[0], read_jobs=self.fakes.read_jobs,
                       read_account=self.fakes.read_account,
                       load_settings=lambda env_: loaded(text, self.tmp.name, env_), home="/h")
        options.update(kwargs)
        return server.Provider(**options)

    def settle(self):
        for thread in threading.enumerate():
            if thread is not threading.current_thread() and thread.daemon:
                thread.join(5)

    def read(self, snapshot, provider=None):
        reply = call(provider or self.provider, "resources/read",
                     {"uri": server.URI, "_meta": {server.STATE_KEY: snapshot}})
        content = reply["result"]["contents"][0]
        self.assertEqual((content["uri"], content["mimeType"]), (server.URI, "application/json"))
        return json.loads(content["text"])

    def warm(self, snapshot=None, rounds=4, provider=None):
        """Draws a second and a half apart until every background read has run and its value is held."""
        tree = None
        for _ in range(rounds):
            tree = self.read(snapshot or state(), provider)
            self.settle()
            self.clock[0] += 1.5
        return tree

    def tool(self, provider=None):
        return call(provider or self.provider, "tools/call", {"name": "statusline"})["result"]["content"][0]["text"]

    def test_initialize_and_tools_list_advertise_one_statusline_entrypoint(self):
        reply = call(self.provider, "initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(reply["result"]["serverInfo"]["name"], "aresx")
        self.assertIn("resources", reply["result"]["capabilities"])
        tools = call(self.provider, "tools/list")["result"]["tools"]
        self.assertEqual(len(tools), 2)  # the status line, then the settings tool
        self.assertEqual([t["title"] for t in tools], ["aresx jobs", "aresx settings"])
        self.assertEqual(tools[0]["_meta"]["openai/ui"]["entrypoints"],
                         [{"type": "statusline", "resourceUri": server.URI}])
        self.assertEqual(call(self.provider, "ping")["result"], {})
        self.assertEqual(call(self.provider, "resources/list")["result"]["resources"][0]["uri"], server.URI)

    def test_reads_draw_what_is_held_and_start_background_reads(self):
        gate = threading.Event()
        load = self.provider.load_settings
        self.provider.load_settings = lambda env: gate.wait(5) and load(env)
        first = self.read(state())  # nothing is held yet: the person's own line only
        self.assertEqual(lines(first), ["gpt-6.2-sol high · /work/repo · parser work"])
        gate.set()
        self.settle()
        self.clock[0] += 1.5
        self.read(state())  # the settings are held: jobs and usage reads start
        self.settle()
        self.clock[0] += 1.5
        self.read(state())
        self.settle()
        self.clock[0] += 1.5
        latest = self.read(state())
        self.assertEqual(lines(latest)[1], "codex fix 4m 14s 37k   Claude week: 33%")
        self.assertEqual(self.fakes.account_reads, ["Claude"])
        self.settle()
        reads = self.fakes.jobs_reads
        self.clock[0] += 0.2
        self.read(state())
        self.settle()
        self.assertEqual(self.fakes.jobs_reads, reads)  # at most once a second

    def test_a_draw_and_the_tool_touch_only_memory(self):
        """With values held, answering reads no file and runs nothing on the request thread."""
        snapshot = state(items=("model-with-reasoning", "git-branch", "project-name"), cwd=self.tmp.name)
        self.warm(snapshot)
        touched = []
        main = threading.current_thread()

        def guarded(name, real):
            def check(*args, **kwargs):
                if threading.current_thread() is main:
                    touched.append(name)
                return real(*args, **kwargs)
            return check
        import builtins
        import fcntl
        import io
        import subprocess
        targets = [(builtins, "open"), (io, "open"), (os, "open"), (os, "stat"), (os, "lstat"), (os, "listdir"),
                   (os, "scandir"), (os, "mkdir"), (os, "chmod"), (os, "fchmod"), (os, "replace"),
                   (fcntl, "flock"), (subprocess, "Popen")]
        patches = [mock.patch.object(module, name, guarded(f"{module.__name__}.{name}", getattr(module, name)))
                   for module, name in targets]
        for patch in patches:
            patch.start()
        try:
            for _ in range(3):
                self.clock[0] += 11  # every background read is due again
                tree = self.read(snapshot)
                self.tool()
        finally:
            for patch in patches:
                patch.stop()
        self.assertEqual(touched, [])
        self.assertIn("Claude week: 33%", text_of(tree))

    def test_a_settings_file_that_hangs_never_stalls_a_read(self):
        folder = Path(self.tmp.name, "config", "aresx")
        folder.mkdir(parents=True)
        fifo = folder / settings.FILE_NAME
        os.mkfifo(fifo)
        provider = self.make(env={"XDG_CONFIG_HOME": str(folder.parent)}, load_settings=settings.load)

        def release():  # a writer lets the hanging open go on; the read then sees an empty file
            for _ in range(40):
                if not background_threads("settings"):
                    return
                fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
                time.sleep(0.05)
                os.close(fd)
        self.addCleanup(release)
        for _ in range(23):  # Codex reads about once a second
            self.clock[0] += 1
            started = time.monotonic()
            tree = self.read(state(), provider)
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertEqual(len(background_threads("settings")), 1)  # never a second copy
        self.assertIn("aresx settings not read for 22s", text_of(tree))
        self.assertIn("not been read yet", self.tool(provider))

    def test_a_hanging_jobs_read_stalls_nothing_and_is_never_started_twice(self):
        gate = threading.Event()
        self.addCleanup(gate.set)

        def stuck():
            self.fakes.jobs_reads += 1
            gate.wait(30)
            return feed(row("late"))
        self.provider.read_jobs = stuck
        self.read(state())  # the settings are read first
        self.settle()
        for _ in range(12):
            started = time.monotonic()
            tree = self.read(state())
            self.assertLess(time.monotonic() - started, 0.5)
            self.clock[0] += 2
        self.assertEqual(self.fakes.jobs_reads, 1)
        self.assertIn("jobs: no update yet for", text_of(tree))

    def test_after_a_pause_an_old_jobs_read_is_not_shown_as_current(self):
        self.warm()
        self.clock[0] += 600  # Codex stopped reading for ten minutes
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.provider.read_jobs = lambda: gate.wait(30) and feed(row("fresh"))
        tree = self.read(state())
        self.assertNotIn("codex fix", text_of(tree))  # neither old rows as current nor a stale note yet
        self.assertFalse(stale_note(text_of(tree)))
        for _ in range(16):  # Codex reads every second again, and the fresh read hangs
            self.clock[0] += 1
            tree = self.read(state())
        self.assertIn("no update for 10m", text_of(tree))  # the old read, with its age

    def test_a_jobs_read_from_before_the_clock_went_back_is_never_current(self):
        self.warm()
        self.clock[0] -= 3600
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.provider.read_jobs = lambda: gate.wait(30) and feed(row("fresh"))
        tree = self.read(state())
        self.assertNotIn("codex fix", text_of(tree))
        self.assertFalse(stale_note(text_of(tree)))
        for _ in range(16):
            self.clock[0] += 1
            tree = self.read(state())
        self.assertIn("no update for 16s", text_of(tree))  # its age counts from when it was wanted again
        self.assertIn("read at an unknown time", self.tool())

    def hang_settings_and_git(self, provider):
        gate = threading.Event()
        self.addCleanup(gate.set)
        load = provider.load_settings
        provider.load_settings = lambda env: gate.wait(30) and load(env)
        provider.read_checkout = lambda cwd: gate.wait(30) and codex_items.Checkout(cwd, "other", "repo")

    def test_hung_settings_and_git_reads_say_so_and_the_branch_goes(self):
        snapshot = state(items=("model-with-reasoning", "git-branch"))
        provider = self.make(read_checkout=lambda cwd: codex_items.Checkout(cwd, "main", "repo"))
        self.warm(snapshot, provider=provider)
        self.assertEqual(lines(self.read(snapshot, provider))[0], "gpt-6.2-sol high · main")
        self.hang_settings_and_git(provider)
        for second in range(1, 17):
            self.clock[0] += 1
            tree = self.read(snapshot, provider)
            if second == 5:
                self.assertEqual(lines(tree)[0], "gpt-6.2-sol high · main")
                self.assertFalse(stale_note(text_of(tree)))
        self.assertEqual(lines(tree)[0], "gpt-6.2-sol high")
        self.assertIn("aresx settings not read for 16s", lines(tree)[1])
        self.assertIn("codex fix", lines(tree)[1])  # the held settings are still used
        self.assertIn("The settings file has not been read for", self.tool(provider))

    def test_after_an_hours_pause_hung_reads_flash_no_stale_note(self):
        snapshot = state(items=("model-with-reasoning", "git-branch"))
        provider = self.make(read_checkout=lambda cwd: codex_items.Checkout(cwd, "main", "repo"))
        self.warm(snapshot, provider=provider)
        self.clock[0] += 3600
        self.hang_settings_and_git(provider)
        tree = self.read(snapshot, provider)
        self.assertEqual(lines(tree)[0], "gpt-6.2-sol high")  # the old branch is not shown as current
        self.assertFalse(stale_note(text_of(tree)))
        for _ in range(16):
            self.clock[0] += 1
            tree = self.read(snapshot, provider)
        self.assertIn("aresx settings not read for 1h", text_of(tree))

    def test_jobs_switched_off_for_an_hour_then_on_show_no_old_rows(self):
        text = ["show_jobs = on\n"]
        provider = self.make(load_settings=lambda env_: loaded(text[0], self.tmp.name, env_))
        self.warm(provider=provider)
        self.assertIn("codex fix", text_of(self.read(state(), provider)))
        text[0] = "show_jobs = off\n"
        self.warm(provider=provider, rounds=2)
        self.clock[0] += 3600
        self.warm(provider=provider, rounds=2)
        gate = threading.Event()
        self.addCleanup(gate.set)
        provider.read_jobs = lambda: gate.wait(30) and feed(row("fresh"))
        text[0] = "show_jobs = on\n"
        self.read(state(), provider)
        provider.settings.join(5)
        self.clock[0] += 1.5
        tree = self.read(state(), provider)  # the first draw that wants jobs again
        self.assertNotIn("codex fix", text_of(tree))
        self.assertFalse(stale_note(text_of(tree)))

    def test_a_thread_that_cant_start_leaves_the_draw_working_and_is_retried(self):
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            tree = self.read(state())
        self.assertEqual(lines(tree), ["gpt-6.2-sol high · /work/repo · parser work"])
        self.assertEqual(background_threads("settings"), [])
        self.clock[0] += 1.5
        self.warm()
        self.assertIn("codex fix", text_of(self.read(state())))

    def test_usage_that_never_gets_an_outcome_shows_a_question_mark_after_two_minutes(self):
        """The usage pass fails from the start (the cache folder can't be written): nothing is ever stored."""
        with mock.patch.object(claude_usage, "refresh", side_effect=PermissionError("read-only folder")):
            self.warm(rounds=2)
            for _ in range(100):
                self.clock[0] += 1
                tree = self.read(state())
            self.assertNotIn("Claude week", text_of(tree))
            for _ in range(20):
                self.clock[0] += 1
                tree = self.read(state())
        self.assertIn("Claude week: ?", text_of(tree))
        self.assertIn("The last usage pass failed: PermissionError", self.tool())

    def test_usage_switched_off_during_a_pass_claims_no_further_account(self):
        text = ["claude_accounts = a=/h/a, b=/h/b\n"]
        gate = threading.Event()
        self.addCleanup(gate.set)
        reads = []

        def read_account(account, env=None):
            reads.append(account.name)
            gate.wait(30)
            return {"read_at": NOW, "week": {"used_percent": 7, "resets_at": None}, "five_hour": None}, None
        provider = self.make(load_settings=lambda env_: loaded(text[0], self.tmp.name, env_),
                             read_account=read_account)
        self.read(state(), provider)
        provider.settings.join(5)
        self.clock[0] += 1.5
        self.read(state(), provider)  # the pass starts and reads a
        deadline = time.monotonic() + 5
        while not reads and time.monotonic() < deadline:
            time.sleep(0.02)
        text[0] = "claude_accounts = a=/h/a, b=/h/b\nshow_usage = off\n"
        self.clock[0] += 1.5
        self.read(state(), provider)
        provider.settings.join(5)
        gate.set()
        provider.usage_pass.join(5)
        self.assertEqual(reads, ["a"])
        held = provider.cache().load()
        self.assertEqual(held["/h/a"]["reading"]["week"]["used_percent"], 7)  # the running read is saved once
        self.assertNotIn("/h/b", held)

    def test_a_usage_cache_that_cant_be_read_launches_nothing_and_the_tool_says_so(self):
        """Reads of the cache failing while writes work never start a usage read."""
        self.warm()
        self.assertEqual(self.fakes.account_reads, ["Claude"])
        real_open = claude_usage.private.open_file

        def open_file(path, mode, **kwargs):
            if "r" in mode and Path(path).name == "claude-usage.json":
                raise PermissionError(13, "Permission denied")
            return real_open(path, mode, **kwargs)
        with mock.patch.object(claude_usage.private, "open_file", open_file):
            self.clock[0] += 3600  # long past every period
            self.warm(rounds=20)
            text = self.tool()
        self.assertEqual(self.fakes.account_reads, ["Claude"])
        self.assertIn("The last usage pass failed: Unreadable: the usage cache can't be read (PermissionError)", text)
        self.assertIn("claude-usage.json; deleting that file is safe", text)

    def test_an_unreadable_settings_file_keeps_the_settings_held(self):
        """`show_usage = off`, then the file can't be read (PermissionError): usage stays
        off, and the row and the tool name the problem. Only a missing file means defaults."""
        config = Path(self.tmp.name, "config")
        file = config / "aresx" / settings.FILE_NAME
        file.parent.mkdir(parents=True)
        file.write_text("show_usage = off\n")
        provider = self.make(env={"XDG_CONFIG_HOME": str(config)},
                             load_settings=lambda env_: settings.load(env_, home="/h"))
        self.warm(provider=provider)
        real_read_bytes = Path.read_bytes

        def read_bytes(path):
            if path == file:
                raise PermissionError(13, "Permission denied")
            return real_read_bytes(path)
        with mock.patch.object(Path, "read_bytes", read_bytes):
            tree = self.warm(provider=provider, rounds=30)  # 45 seconds of draws
            text = self.tool(provider)
        self.assertFalse(provider.settings.view(self.clock[0]).value.settings.show_usage)
        self.assertEqual(self.fakes.account_reads, [])
        self.assertIn(render.SETTINGS_UNREADABLE, text_of(tree))
        self.assertIn("Show usage on: off (usage_where)", text)
        self.assertIn(f"The last read of the settings file failed: the settings file {file} can't be read "
                      "(PermissionError). These are the last settings read, read", text)
        file.unlink()  # a missing file: every default
        self.warm(provider=provider)
        self.assertTrue(provider.settings.view(self.clock[0]).value.settings.show_usage)
        self.assertNotIn(render.SETTINGS_UNREADABLE, text_of(self.read(state(), provider)))

    def test_the_tool_says_what_the_footer_shows_for_the_jobs(self):
        """The tool's jobs wording and count come from the same view() as the footer."""
        self.warm()
        good = self.provider.jobs.view(self.clock[0]).at

        def failing():
            raise OSError("the store stalled")
        self.provider.read_jobs = failing
        while self.clock[0] < good + 20:
            self.clock[0] += 1
            tree = self.read(state())
            self.settle()
        self.assertIn("no update for 2", text_of(tree))
        text = self.tool()
        self.assertNotIn("just now", text.split("Jobs shown (this session)")[1])
        self.assertIn(f"Jobs shown (this session): 1; not read for {int(self.clock[0] - good)}s, shown as at that "
                      "read; the last read failed: OSError: the store stalled", text)
        gate = threading.Event()  # an hour later the footer wants the jobs again, and the fresh read hangs
        self.addCleanup(gate.set)
        self.provider.read_jobs = lambda: gate.wait(30) and feed(row("fresh"))
        self.clock[0] += 3600
        tree = self.read(state())
        self.assertNotIn("codex fix", text_of(tree))  # the footer draws no rows while waiting
        self.assertIn("Jobs shown (this session): none while a fresh read is on its way (the last one was read 60 "
                      "min ago)", self.tool())

    def test_parts_that_are_off_touch_nothing(self):
        """With jobs and usage off, the job store is not opened, created or chmodded."""
        missing = Path(self.tmp.name, "not-made")
        there = Path(self.tmp.name, "open")
        there.mkdir(mode=0o755)
        there.chmod(0o755)
        for folder in (missing, there):
            with mock.patch.dict(os.environ, {"ARESX_JOBS_DIR": str(folder)}):
                provider = self.make(text="show_jobs = off\nshow_usage = off\n", read_jobs=jobs.read,
                                     read_account=None)
                self.warm(provider=provider)
                self.tool(provider)
        self.assertFalse(missing.exists())
        self.assertEqual(oct(there.stat().st_mode & 0o777), "0o755")
        self.assertEqual(list(there.iterdir()), [])

    def test_a_failing_draw_is_a_tree_not_an_error(self):
        with mock.patch.object(render, "build", side_effect=RuntimeError("boom")):
            tree = self.read(state())
        self.assertEqual(text_of(tree), "aresx: the status line failed (RuntimeError)")

    def test_a_missing_snapshot_still_draws(self):
        reply = call(self.provider, "resources/read", {"uri": server.URI})
        self.assertIn("contents", reply["result"])

    def test_errors_and_notifications(self):
        self.assertEqual(call(self.provider, "resources/read", {"uri": "ui://other"})["error"]["code"], -32602)
        self.assertEqual(call(self.provider, "nope")["error"]["code"], -32601)
        self.assertEqual(server.handle(self.provider, "{bad")["error"]["code"], -32700)
        self.assertEqual(server.handle(self.provider, "[1]")["error"]["code"], -32600)
        self.assertIsNone(server.handle(self.provider, json.dumps({"jsonrpc": "2.0", "method": "notifications/x"})))
        self.assertEqual(call(self.provider, "tools/call", {"name": "other"})["error"]["code"], -32602)
        with mock.patch.object(server.Provider, "draw", side_effect=KeyError("x")):
            reply = call(self.provider, "resources/read", {"uri": server.URI})
        self.assertIn("failed (KeyError)", reply["result"]["contents"][0]["text"])
        with mock.patch.object(report, "text", side_effect=KeyError("used_percent")):
            self.assertEqual(self.tool(), "The report failed: KeyError")

    def test_the_tool_reports_settings_and_readings(self):
        self.warm()
        text = self.tool()
        self.assertIn("Whose jobs: this session (which_jobs)", text)
        self.assertIn("Warning: 85% (usage_warning)", text)
        self.assertIn("Claude (Claude Code's default folder): week 33%; read just now", text)
        self.assertIn("create it with these lines", text)
        self.assertIn(settings.TEMPLATE.rstrip(), text)
        self.assertIn("Jobs shown (this session): 1; read just now", text)

    def test_the_tools_job_count_follows_the_scope(self):
        """Another thread's job is not counted under this session."""
        self.fakes.feed = feed(row("mine"), row("theirs", session="another-thread", folder="/elsewhere"))
        self.warm()
        self.assertIn("Jobs shown (this session): 1;", self.tool())
        everything = self.make(text="which_jobs = all\n")
        self.warm(provider=everything)
        self.assertIn("Jobs shown (all): 2;", self.tool(everything))
        unseen = self.make(text="which_jobs = this folder\n")
        call(unseen, "tools/call", {"name": "statusline"})
        self.settle()
        self.clock[0] += 1.5
        unseen.jobs.want()
        self.settle()
        self.assertIn("known once Codex has drawn the footer (2 in the whole job store)", self.tool(unseen))

    def test_the_tool_marks_an_expired_or_unknown_age_reading_and_gives_short_reasons(self):
        """An expired or unknown-age reading is marked, and the reasons are short."""
        def fixed(account, env=None):
            return {"read_at": NOW, "week": {"used_percent": 64, "resets_at": NOW + 60}, "five_hour": None}, None
        self.provider.read_account = fixed
        self.warm()
        self.clock[0] = NOW + 120
        self.provider.usage.want()
        self.settle()
        text = self.tool()
        self.assertIn("week 64% (expired: its window reset at", text)
        future = report.account_line(settings.Account("x", None), reading(40, read_at=NOW + 3600), ONE, NOW)
        self.assertIn("read at an unknown time", future)
        failed = report.account_line(settings.Account("x", None), {"failure": {"at": NOW, "error": "exit code 3"}},
                                     ONE, NOW)
        self.assertEqual(failed, "  x (Claude Code's default folder): not read: exit code 3")

    def test_settings_problems_are_named_with_their_file_for_as_long_as_they_last(self):
        text = ["warn_at = x\n"]
        provider = self.make(load_settings=lambda env_: loaded(text[0], self.tmp.name, env_))
        self.read(state(), provider)
        self.settle()
        self.clock[0] += 1.5
        note = "aresx: warn_at unused (see codex-statusline.conf)"
        self.assertIn(note, text_of(self.read(state(), provider)))
        self.clock[0] += 61
        self.assertIn(note, text_of(self.read(state(), provider)))
        text[0] = "usage_warning = off\n"  # fixed: the note goes
        self.warm(provider=provider, rounds=2)
        self.assertNotIn("unused", text_of(self.read(state(), provider)))

    def test_with_the_display_off_only_the_persons_own_items_show_and_nothing_is_read(self):
        provider = self.make(text="display = off\n")
        tree = self.warm(provider=provider)
        self.assertEqual(lines(tree), ["gpt-6.2-sol high · /work/repo · parser work"])
        self.assertEqual((self.fakes.jobs_reads, self.fakes.account_reads), (0, []))
        self.assertIn("aresx display: off (display)", self.tool(provider))

    def test_the_settings_tool_changes_a_setting_when_asked_and_says_what_changed(self):
        folder = Path(self.tmp.name, "tool-config")
        env = {"XDG_CONFIG_HOME": str(folder)}
        provider = self.make(env=env, load_settings=lambda env_: settings.load(env_, home="/h", create_missing=True))
        listed = server.respond(provider, "tools/list", {})["tools"]
        self.assertEqual([t["name"] for t in listed], ["statusline", "settings"])
        self.assertNotIn("_meta", listed[1])  # only the status line is the footer's entrypoint
        self.assertEqual(listed[1]["inputSchema"]["properties"]["setting"]["enum"], list(settings.SETTINGS))
        call = lambda **arguments: server.respond(provider, "tools/call", {"name": "settings", "arguments": arguments})
        answer = call(setting="usage_warning", value="off")
        self.assertFalse(answer["isError"])
        self.assertIn("Warning (usage_warning) is now off (it was 85%).", answer["content"][0]["text"])
        self.assertIn("usage_warning = off", (folder / "aresx" / settings.FILE_NAME).read_text())
        self.warm(provider=provider, rounds=2)
        self.assertIsNone(provider.settings.view(self.clock[0]).value.settings.warn_at)
        refused = call(setting="line_color", value="pink")
        self.assertTrue(refused["isError"])
        self.assertIn("line_color takes normal, grey, blue, green, cyan, purple, orange", refused["content"][0]["text"])
        self.assertIn("Settings (ask Codex in plain words", call()["content"][0]["text"])
        with self.assertRaises(ValueError):
            server.respond(provider, "tools/call", {"name": "settings", "arguments": {"setting": 3}})

    def test_a_relative_job_store_reads_nothing_and_says_so(self):
        provider = self.make(env={"ARESX_JOBS_DIR": "jobs"})
        tree = self.warm(provider=provider)
        self.assertIn("aresx: ARESX_JOBS_DIR unused (see codex-statusline.conf)", text_of(tree))
        self.assertEqual((self.fakes.jobs_reads, self.fakes.account_reads), (0, []))

    def test_a_relative_claude_bin_is_named(self):
        provider = self.make(env={"CLAUDE_BIN": "./bin/claude"})
        tree = self.warm(provider=provider)
        self.assertIn("aresx: CLAUDE_BIN unused (see codex-statusline.conf)", text_of(tree))
        self.assertIn("CLAUDE_BIN is a relative path", self.tool(provider))

    def test_main_answers_line_by_line_and_closes_the_provider(self):
        requests = "\n".join(json.dumps(r) for r in (
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})) + "\n"
        out = io.StringIO()
        with mock.patch.object(server, "Provider", lambda: self.provider):
            server.main(io.BytesIO(requests.encode()), out)
        self.assertEqual([json.loads(l)["id"] for l in out.getvalue().splitlines()], [1, 2])
        self.assertTrue(self.provider.stopping.is_set())


class PluginFiles(unittest.TestCase):
    def test_the_codex_plugin_declares_the_provider(self):
        manifest = json.loads((ROOT / ".codex-plugin/plugin.json").read_text())
        declared = json.loads((ROOT / manifest["mcpServers"]).read_text())["mcpServers"]["aresx"]
        self.assertEqual(declared["cwd"], ".")
        self.assertTrue((ROOT / declared["args"][-1]).is_file())
        self.assertTrue(os.access(ROOT / declared["args"][-1], os.X_OK))
        self.assertIn("ARESX_JOBS_DIR", declared["env_vars"])
        self.assertFalse((ROOT / ".mcp.json").exists(), "Claude Code would start it in every Claude session")
        claude = json.loads((ROOT / ".claude-plugin/plugin.json").read_text())
        self.assertEqual(manifest["version"], claude["version"])
        self.assertEqual(server.VERSION, manifest["version"])

    def test_every_place_names_the_same_license(self):
        for manifest in (".claude-plugin/plugin.json", ".codex-plugin/plugin.json"):
            self.assertEqual(json.loads((ROOT / manifest).read_text())["license"], "AGPL-3.0-only", manifest)
        self.assertEqual((ROOT / "LICENSE").read_text().split("\n")[:2],
                         ["                    GNU AFFERO GENERAL PUBLIC LICENSE",
                          "                       Version 3, 19 November 2007"])
        self.assertIn("(AGPL-3.0-only)", (ROOT / "README.md").read_text(encoding="utf-8"))

    def test_both_plugins_name_their_icons_and_the_files_are_there(self):
        import struct

        def png_size(relative):
            data = (ROOT / relative).read_bytes()
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n", relative)
            return struct.unpack(">II", data[16:24])
        interface = json.loads((ROOT / ".codex-plugin/plugin.json").read_text())["interface"]
        self.assertEqual(interface["brandColor"], "#C2C8CF")
        for key in ("composerIcon", "logo"):
            width, height = png_size(interface[key])
            self.assertEqual(width, height, key)
        icon = json.loads((ROOT / ".claude-plugin/plugin.json").read_text())["icon"]
        width, height = png_size(icon)
        self.assertTrue(width == height and 512 <= width <= 2048)  # what Claude Code's plugin directory takes
        self.assertLess((ROOT / icon).stat().st_size, 2 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
