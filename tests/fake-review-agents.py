#!/usr/bin/env python3
"""Fake `codex-job` and `claude` for tests/test_review_verify.py. No account, no network, no model.

Run as `fake-review-agents.py codex ARGS...` or `fake-review-agents.py claude ARGS...`. State and a log of every
prompt live in $FAKE_AGENTS_DIR. Answers depend on the prompt:
- a finder prompt gets findings (the Claude finder's first answer is malformed, to exercise the retry);
- a verifier's first pass gets a short note list;
- a claim containing FAILME fails the turn, SLOWME hangs (for timeouts and interrupts), "planted" is NOT-AN-ISSUE,
  anything else is CONFIRMED.
"""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

STATE = Path(os.environ["FAKE_AGENTS_DIR"])

CODEX_FINDINGS = {"findings": [
    {"kind": "bug", "locations": [{"path": "calc.py", "start_line": 2, "end_line": 3}],
     "title": "Average divides by the wrong count",
     "claim": "average() divides the sum by len(xs) - 1, so every average is too large.", "severity": "high"},
    {"kind": "tests", "locations": [{"path": "calc.py"}], "title": "FAILME no tests for average",
     "claim": "Nothing tests average().", "severity": "medium"},
    {"kind": "docs", "locations": [{"path": "calc.py"}], "title": "No docstring",
     "claim": "average() has no docstring.", "severity": "info"},
]}
CLAUDE_FINDINGS = {"findings": [
    {"kind": "correctness", "locations": ["calc.py:3"], "title": "Average uses the wrong divisor",
     "claim": "average divides by len(xs) - 1, which overstates the average of every list.", "severity": "major"},
]}


def log(entry):
    with open(STATE / "prompts.jsonl", "a") as out:
        out.write(json.dumps(entry) + "\n")


def answer(family, agent, prompt):
    """(text, outcome) where outcome is ok, fail or slow."""
    record = STATE / f"agent-{agent}.json"
    data = json.loads(record.read_text()) if record.exists() else {"role": None, "turns": 0}
    if "independent reviewers of a code change" in prompt:
        data["role"] = "finder"
    elif data["role"] is None:
        data["role"] = "verifier"
    data["turns"] += 1
    record.write_text(json.dumps(data))
    probe_mode = None
    if os.environ.get("FAKE_AGENT_UMASK_PROBE"):
        probe = Path(f"umask-probe-{agent}-{data['turns']}")
        subprocess.run(["/bin/sh", "-c", ': > "$1"', "sh", str(probe)], check=True)
        probe_mode = stat.S_IMODE(probe.stat().st_mode)
    log({"family": family, "agent": agent, "role": data["role"], "turn": data["turns"], "cwd": os.getcwd(),
         "prompt": prompt, "claude_session_env": "CLAUDE_CODE_SESSION_ID" in os.environ,
         "api_key": "ANTHROPIC_API_KEY" in os.environ, "pid": os.getpid(),
         "credentials": sorted(name for name in os.environ.get("FAKE_CREDENTIAL_NAMES", "").split()
                               if name in os.environ),
         "scrub": os.environ.get("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"),
         "claude_tmpdir": os.environ.get("CLAUDE_CODE_TMPDIR"), "probe_mode": probe_mode})
    if data["role"] == "finder":
        if os.environ.get("FAKE_FINDER_ANSWER") is not None:  # every finder turn answers this text
            return os.environ["FAKE_FINDER_ANSWER"], "ok"
        if "SLOWFINDER" in prompt:
            return "", "slow"
        if family == "codex" and os.environ.get("FAKE_REVIEW_CODEX_EMPTY"):
            return '{"findings": []}', "ok"
        if os.environ.get("FAKE_BAD_SIBLING") and family == "claude":
            if data["turns"] == 1:
                return json.dumps({"findings": [*CLAUDE_FINDINGS["findings"], {"title": "Missing fields"}]}), "ok"
            if os.environ["FAKE_BAD_SIBLING"] == "fail":
                return "", "fail"
            return '{"findings": []}', "ok"
        if (family == "claude" or os.environ.get("FAKE_PROOF_ON_RETRY")) and data["turns"] == 1:
            return "I looked around and found a few things worth mentioning.", "ok"
        return "```json\n" + json.dumps(CODEX_FINDINGS if family == "codex" else CLAUDE_FINDINGS) + "\n```", "ok"
    if "First pass:" in prompt:
        return "- calc.py:3 the divisor looks off", "ok"
    if "SLOWME" in prompt:
        return "", "slow"
    if "FAILME" in prompt:
        return "", "fail"
    Path("verifier-scratch.txt").write_text("written inside the worktree\n")
    if "planted" in prompt:
        verdict = {"verdict": "NOT-AN-ISSUE", "summary": "parse_port checks for an empty string first.",
                   "evidence": "config.py:2: if not text: return None", "likelihood": "very-low",
                   "severity": "info", "spotted_in_first_pass": False, "other_issues": []}
    else:
        verdict = {"verdict": "CONFIRMED", "summary": "average([2, 4]) returns 6.0 instead of 3.0.",
                   "evidence": "$ python3 -c 'import calc; print(calc.average([2, 4]))'\n6.0",
                   "likelihood": "high", "likelihood_note": "every call", "severity": "high",
                   "spotted_in_first_pass": True,
                   "other_issues": [{"location": "calc.py:1", "note": "no docstring"}]}
    if "FAKE-REBUTTAL" in prompt or prompt.startswith("Your answer could not be used: NOT-AN-ISSUE needs evidence"):
        verdict.update(verdict="NOT-AN-ISSUE", severity="info", evidence="$ pytest")
    if "FAKE-SURROGATE" in prompt:
        verdict["evidence"] = "Broken Unicode: \ud800"
    return "Checked it.\n" + json.dumps(verdict), "ok"


def option(args, name):
    return args[args.index(name) + 1] if name in args else None


def diff():
    return subprocess.check_output(["git", "diff", "main", "HEAD"], text=True)


def codex(args):
    action, rest = args[0], args[1:]
    jobs = STATE / "jobs"
    jobs.mkdir(exist_ok=True)
    if action == "list":
        print("[]")
        return 0
    if action == "usage":
        counter = STATE / "usage-calls"
        calls = int(counter.read_text()) if counter.exists() else 0
        counter.write_text(str(calls + 1))
        print(json.dumps({"limits": {"weekly": {"used_percent": 40 + calls}}}))
        return 0
    label = rest[0]
    path = jobs / f"{label}.json"
    if action in ("start", "continue"):
        if action == "start":
            if os.environ.get("FAKE_LABEL_TAKEN"):
                print(f"{label} is taken. Use continue or choose a new label.", file=sys.stderr)
                return 1
            if os.environ.get("FAKE_START_FAIL"):  # failed before the job existed
                print(f"codex-job: {os.environ['FAKE_START_FAIL']}", file=sys.stderr)
                return int(os.environ.get("FAKE_START_CODE", "1"))
            os.chdir(option(rest, "-C"))
            job = {"cwd": os.getcwd(), "sandbox": option(rest, "-s"), "args": rest, "turns": [], "tmpdir": [],
                   "time_limits": []}
            prompt = Path(option(rest, "--brief")).read_text()
        else:
            job = json.loads(path.read_text())
            os.chdir(job["cwd"])
            prompt = rest[1]
        job["tmpdir"].append(os.environ.get("TMPDIR"))
        job["time_limits"].append(option(rest, "--time-limit"))
        text, outcome = answer("codex", label, prompt)
        report = jobs / f"{label}-report-{len(job['turns']) + 1}.md"
        report.write_text(text)
        override = os.environ.get("FAKE_REVIEW_CODEX_COMMANDS")
        commands = json.loads(override) if override is not None else [
            {"command": "git diff main HEAD", "output": diff(), "exit_code": 0, "status": "completed"}]
        if override is None and Path.cwd().name != "finders" and Path("config.py").is_file():
            commands.append({"command": "cat config.py", "output": Path("config.py").read_text(), "exit_code": 0})
        if os.environ.get("FAKE_PROOF_ON_RETRY") and not job["turns"]:
            commands = []
        if by_turn := os.environ.get("FAKE_REVIEW_CODEX_COMMANDS_BY_TURN"):  # a list per turn, the last repeats
            by_turn = json.loads(by_turn)
            commands = by_turn[min(len(job["turns"]), len(by_turn) - 1)]
        job["turns"].append({"outcome": outcome, "report": str(report),
                             "commands": commands,
                             "tokens": {"input": 1000, "cached": 400, "output": 100, "reasoning": 20}})
        path.write_text(json.dumps(job))
        print(f"{label}: accepted")
        return 0
    if not path.exists():
        print(f"No job named {label}", file=sys.stderr)
        return 1
    job = json.loads(path.read_text())
    if action == "wait":
        if os.environ.get("FAKE_BAD_WAIT"):
            print("[]")
            return 0
        turn = job["turns"][-1]
        timeout = float(option(rest, "--timeout"))
        if turn["outcome"] == "slow":
            end = time.monotonic() + timeout
            while time.monotonic() < end and not (jobs / f"{label}.stopped").exists():
                time.sleep(.05)
            stopped = (jobs / f"{label}.stopped").exists()
            result = dict(state="stopped" if stopped else "running", exit_code=2 if stopped else 3, report=None,
                          error=None)
        elif turn["outcome"] == "fail":
            result = dict(state="failed", exit_code=1, report=None, error="model error")
        else:
            result = dict(state="completed", exit_code=0, report=turn["report"], error=None)
        print(json.dumps(dict(result, label=label)))
        return result["exit_code"]
    if action == "status":
        print(json.dumps({"label": label, "turns": [{"tokens": t["tokens"]} for t in job["turns"]]}))
        return 0
    if action == "logs":
        for n, turn in enumerate(job["turns"], 1):
            for command in turn["commands"]:
                print(json.dumps(dict(command, type="command", turn=n)))
        return 0
    if action == "stop":
        (jobs / f"{label}.stopped").write_text("")
        if os.environ.get("FAKE_STOP_FAIL"):
            print("Stop pending", file=sys.stderr)
            return 1
        print(f"{label}: Stopped")
        return 0
    print(f"fake codex-job: unknown action {action}", file=sys.stderr)
    return 2


def claude(args):
    session = option(args, "--session-id") or option(args, "--resume")
    with open(STATE / "claude-argv.jsonl", "a") as out:
        out.write(json.dumps({"argv": args, "cwd": os.getcwd()}) + "\n")
    prompt = sys.stdin.read()
    text, outcome = answer("claude", session, prompt)
    if option(args, "--permission-mode") not in (None, "default"):
        print("Permission mode forced to default", file=sys.stderr, flush=True)
    if warning := os.environ.get("FAKE_CLAUDE_STDERR"):
        print(warning, file=sys.stderr, flush=True)
    if "FAKE-CHILD" in prompt:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        (STATE / "child-pid").write_text(str(child.pid))
    if outcome == "slow":
        time.sleep(120)
    # Like Claude Code, the session's cost so far: a resumed session's total includes its earlier calls.
    spent = STATE / f"claude-cost-{session}"
    cost = (float(spent.read_text()) if spent.exists() else 0) + 0.25
    spent.write_text(str(cost))
    result = {"type": "result", "subtype": "success" if outcome == "ok" else "error_during_execution",
              "is_error": outcome != "ok", "result": text if outcome == "ok" else "model error",
              "session_id": session, "total_cost_usd": cost,
              "usage": {"input_tokens": 10, "cache_creation_input_tokens": 500, "cache_read_input_tokens": 2000,
                        "output_tokens": 300}}
    if "FAKE-DENIED-TOOL" in prompt:
        result["permission_denials"] = [{"tool_name": "Edit", "tool_use_id": "test", "tool_input": {}}]
    # FAKE_CLAUDE_TOOL_FAILURE: one tool use, or a list (an entry without "error" succeeds with its "output").
    # FAKE_CLAUDE_DENIALS: entries added to the result's permission_denials.
    # FAKE_CLAUDE_FAILURE_ROLE (finder or verifier): both only in that kind of review worktree.
    # In both, @CWD@ stands for the agent's worktree.
    here = json.dumps(os.getcwd())[1:-1]
    tool_failure = os.environ.get("FAKE_CLAUDE_TOOL_FAILURE", "").replace("@CWD@", here)
    tool_results = os.environ.get("FAKE_CLAUDE_TOOL_RESULTS")
    by_turn = json.loads(os.environ.get("FAKE_CLAUDE_TOOL_RESULTS_BY_TURN", "null"))
    denials = os.environ.get("FAKE_CLAUDE_DENIALS", "").replace("@CWD@", here)
    role = os.environ.get("FAKE_CLAUDE_FAILURE_ROLE")
    if role and role != ("finder" if Path.cwd().name == "finders" else "verifier"):
        tool_failure = tool_results = denials = by_turn = None
    if denials:
        result["permission_denials"] = [*result.get("permission_denials", []), *json.loads(denials)]
    if tool_failure:
        result["result"] = ('{"findings": []}' if Path.cwd().name == "finders"
                            else '{"verdict": "UNSURE", "summary": "It could go either way."}')
    if option(args, "--output-format") == "stream-json":
        override = tool_failure or tool_results
        if "First pass:" in prompt:
            override = os.environ.get("FAKE_CLAUDE_FIRST_PASS_TOOLS", override)
        uses = json.loads(override) if override is not None else [
            {"name": "Bash", "input": {"command": "git diff main HEAD"}, "output": diff()}]
        if override is None and Path.cwd().name != "finders" and Path("config.py").is_file():
            uses.append({"name": "Read", "input": {"file_path": "config.py"}, "output": Path("config.py").read_text()})
        if os.environ.get("FAKE_PROOF_ON_RETRY") and "Your answer could not be used:" not in prompt:
            uses = []
        if by_turn:  # FAKE_CLAUDE_TOOL_RESULTS_BY_TURN: a list of tool uses per turn, the last repeats
            turn = json.loads((STATE / f"agent-{session}.json").read_text())["turns"]
            uses = by_turn[min(turn, len(by_turn)) - 1]
        for n, use in enumerate(uses if isinstance(uses, list) else [uses]):
            use, use_id = dict(use), "test-read" if n == 0 else f"test-read-{n}"
            error = use.pop("error", None)
            output = use.pop("output", "ok")
            print(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": use_id, **use}]}}))
            print(json.dumps({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": use_id, "is_error": error is not None,
                 "content": output if error is None else error}]}}))
    print(json.dumps(result))
    if own := os.environ.get("FAKE_CLAUDE_OWN_TURN"):
        # The result of a turn Claude takes by itself after the answer, for a command it had left in the background.
        spent.write_text(str(cost + 0.25))
        result = {"type": "result", "subtype": "success", "is_error": False, "session_id": session,
                  "origin": {"kind": "task-notification", "runId": "run"}, "total_cost_usd": cost + 0.25,
                  "usage": {"input_tokens": 1, "output_tokens": 2}, **json.loads(own)}
        print(json.dumps(result))
        return 1 if result["is_error"] else 0
    return 0 if outcome == "ok" else 1


def run_claude(args):
    if not os.environ.get("FAKE_ASSERT_API_SERIAL"):
        return claude(args)
    active = STATE / "api-active"
    with active.open("x"):
        try:
            time.sleep(.15)
            return claude(args)
        finally:
            active.unlink()


if __name__ == "__main__":
    sys.exit(codex(sys.argv[2:]) if sys.argv[1] == "codex" else run_claude(sys.argv[2:]))
