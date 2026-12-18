"""The person's own Codex status line, rebuilt from the snapshot.

A chosen provider replaces Codex's built-in items (Codex 0.177.1, `status_surfaces.rs`: the provider's footer is
drawn instead of them), so the provider draws the items the person picked in `/statusline`
(`config.statusline_items`), in their order and status colors, with Codex's own wording. Items the snapshot can't
fill cheaply (pull request, branch changes, task progress) are left out; the README lists them.

The git branch and project name come from the checkout's files, so they are read in the background (`checkout`)
and passed in; drawing the items reads nothing.
"""
from pathlib import Path
import socket
from typing import NamedTuple

COLORS = {
    "status-model": ("model", "model-with-reasoning", "reasoning", "provider"),
    "status-path": ("current-dir", "project-name"),
    "status-branch": ("git-branch", "pull-request-number", "branch-changes"),
    "status-state": ("run-state",),
    "status-usage": ("context-remaining", "context-used", "context-window-size", "used-tokens", "total-input-tokens",
                     "total-output-tokens", "thread-credits", "estimated-thread-cost"),
    "status-limit": ("five-hour-limit", "weekly-limit"),
    "status-metadata": ("codex-version", "hostname", "thread-id", "profile"),
    "status-mode": ("fast-mode", "daybreak", "raw-output", "permissions", "approval-mode"),
    "status-thread": ("thread-name", "thread-title", "workspace-headline"),
    "status-progress": ("task-progress",),
}
COLOR_OF = {item: color for color, items in COLORS.items() for item in items}
SEPARATOR = " · "
TEXT_LIMIT = 200


def _dict(value):
    return value if isinstance(value, dict) else {}


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def tokens_compact(value):
    """Codex's compact token count: 0, 950, 1.25K, 12.5K, 125K, 1.25M."""
    value = max(0, int(value))
    if value < 1000:
        return str(value)
    for limit, scale, suffix in ((999_500_000_000, 1e12, "T"), (999_500_000, 1e9, "B"), (999_500, 1e6, "M"),
                                 (0, 1e3, "K")):
        if value >= limit:
            scaled = value / scale
            break
    decimals = 2 if scaled < 10 else 1 if scaled < 100 else 0
    text = f"{scaled:.{decimals}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text + suffix


def window_label(minutes, is_secondary):
    """5h, daily, weekly, monthly, annual (within 5 %), else Codex's fallback words."""
    if isinstance(minutes, (int, float)):
        minutes = max(0, minutes)
        for expected, label in ((300, "5h"), (1440, "daily"), (10080, "weekly"), (43200, "monthly"),
                                (525600, "annual")):
            if expected * 0.95 <= minutes <= expected * 1.05:
                return label
    return "secondary usage" if is_secondary else "usage"


def _labelled(window, label):
    return window is not None and window_label(_dict(window).get("window_minutes"), False) == label


def five_hour_window(primary, secondary):
    if _labelled(primary, "5h"):
        return primary, False
    if (_labelled(primary, "weekly") or _labelled(secondary, "weekly")) and _labelled(secondary, "5h"):
        return secondary, True
    if primary is not None and not _labelled(primary, "weekly"):
        return primary, False
    if _labelled(primary, "weekly") and secondary is not None and not _labelled(secondary, "weekly"):
        return secondary, True
    return None


def weekly_window(primary, secondary):
    if _labelled(primary, "weekly"):
        return primary, False
    if secondary is not None:
        return secondary, True
    return None


def limit_text(state, pick):
    limits = [r for r in _dict(state.get("account")).get("rate_limits") or []
              if isinstance(r, dict) and r.get("limit_id") == "codex"]
    if not limits:
        return None
    found = pick(limits[0].get("primary_limit"), limits[0].get("secondary_limit"))
    if not found:
        return None
    window, is_secondary = found
    used = _number(_dict(window).get("used_percent"))
    if used is None:
        return None
    label = window_label(_dict(window).get("window_minutes"), is_secondary)
    return f"{label} {min(100.0, max(0.0, 100.0 - used)):.0f}% left"


def directory_text(cwd, home=None):
    home = str(Path.home()) if home is None else home
    if cwd == home:
        return "~"
    if home and cwd.startswith(home.rstrip("/") + "/"):
        return "~/" + cwd[len(home.rstrip("/")) + 1:]
    return cwd


def git_dir(cwd):
    """The folder holding the checkout's HEAD (a worktree's own), and the checkout's top folder, or (None, None)."""
    folder = Path(cwd)
    for candidate in (folder, *folder.parents):
        dot = candidate / ".git"
        try:
            if dot.is_dir():
                return dot, candidate
            if dot.is_file():
                line = dot.read_text(encoding="utf-8", errors="replace").strip()
                if line.startswith("gitdir:"):
                    target = Path(line[7:].strip())
                    return (target if target.is_absolute() else candidate / target), candidate
        except OSError:
            return None, None
    return None, None


GIT_ITEMS = ("git-branch", "project-name")


class Checkout(NamedTuple):
    """What the git items show for a folder, read in the background."""
    cwd: str
    branch: object
    project: object


def checkout(cwd):
    """The folder's branch and project name, read from its git files (no git command)."""
    folder, top = git_dir(cwd)
    return Checkout(cwd, git_branch(folder), top.name if top is not None else None)


def git_branch(folder):
    """The checked-out branch read from HEAD in the git folder, or None when detached or not a checkout."""
    if folder is None:
        return None
    try:
        head = (folder / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    return head[len("ref: refs/heads/"):] if head.startswith("ref: refs/heads/") else None


def reasoning(model):
    level = model.get("reasoning_level")
    return "default" if not level or level == "none" else str(level)


def wants_checkout(state):
    """The folder whose git files the person's items need, or None."""
    chosen = _dict(state.get("config")).get("statusline_items")
    if not isinstance(chosen, list) or not any(item in GIT_ITEMS for item in chosen):
        return None
    cwd = _dict(_dict(state.get("thread")).get("workspace")).get("cwd")
    return cwd if isinstance(cwd, str) and cwd else None


def item_text(item, state, home=None, held=None):
    """One item's text as Codex writes it, or None when the snapshot doesn't have it. `held` is the Checkout read
    for the snapshot's folder, if any."""
    thread = _dict(state.get("thread"))
    model = _dict(thread.get("model"))
    usage = _dict(thread.get("usage"))
    context = _dict(usage.get("context"))
    total = _dict(usage.get("total"))
    cost = _dict(usage.get("cost"))
    cwd = _dict(thread.get("workspace")).get("cwd")
    cwd = cwd if isinstance(cwd, str) and cwd else None
    if item == "model":
        return model.get("display_name")
    if item == "model-with-reasoning":
        tier = model.get("service_tier_display_name")
        return f"{model.get('display_name') or ''} {reasoning(model)}" + (f" {tier.lower()}" if tier else "")
    if item == "reasoning":
        return reasoning(model)
    if item == "provider":
        return f"provider: {model['provider']}" if model.get("provider") else None
    if item == "profile":
        profile = _dict(state.get("config")).get("profile")
        return f"profile: {profile}" if profile else None
    if item == "current-dir":
        return directory_text(cwd, home) if cwd else None
    if item in GIT_ITEMS:
        if held is None or held.cwd != cwd:
            return None
        return held.branch if item == "git-branch" else held.project
    if item == "hostname":
        return socket.gethostname().split(".")[0] or None
    if item == "run-state":
        run = _dict(thread.get("agent")).get("state")
        return str(run).capitalize() if run else None
    if item == "permissions":
        return _dict(thread.get("permissions")).get("display_name")
    if item == "context-remaining":
        used = _number(context.get("used_percentage"))
        return None if used is None else f"Context {max(0, 100 - round(used))}% left"
    if item == "context-used":
        used = _number(context.get("used_percentage"))
        return None if used is None else f"Context {round(used)}% used"
    if item == "context-window-size":
        size = _number(context.get("context_window_size"))
        return None if size is None else f"{tokens_compact(size)} window"
    if item == "used-tokens":
        inputs, cached, output = (_number(total.get(k)) for k in ("total_input_tokens", "cache_read_input_tokens",
                                                                  "output_tokens"))
        if inputs is None or output is None:
            return None
        blended = max(0, inputs - (cached or 0)) + output
        return f"{tokens_compact(blended)} used" if blended > 0 else None
    if item == "total-input-tokens":
        value = _number(total.get("total_input_tokens"))
        return None if value is None else f"{tokens_compact(value)} in"
    if item == "total-output-tokens":
        value = _number(total.get("output_tokens"))
        return None if value is None else f"{tokens_compact(value)} out"
    if item == "thread-credits":
        value = _number(cost.get("total_credits"))
        return None if value is None else f"{value:.2f}".rstrip("0").rstrip(".") + " credits"
    if item == "estimated-thread-cost":
        value = _number(cost.get("total_cost_usd"))
        return None if value is None else f"~${value:.2f}"
    if item == "five-hour-limit":
        return limit_text(state, five_hour_window)
    if item == "weekly-limit":
        return limit_text(state, weekly_window)
    if item == "codex-version":
        return _dict(state.get("app")).get("cli_version")
    if item == "thread-id":
        return thread.get("id")
    if item == "fast-mode":
        return model.get("service_tier_display_name") or "Standard"
    if item == "daybreak":
        program = model.get("access_program")
        return "Daybreak on" if program and program != "standard" else "Daybreak off"
    if item == "raw-output":
        return "raw output" if _dict(state.get("app")).get("display_mode") == "raw" else None
    if item == "thread-name":
        return thread.get("name")
    if item == "thread-title":
        return thread.get("name") or thread.get("id")
    if item == "workspace-headline":
        return _dict(_dict(state.get("account")).get("workspace")).get("headline")
    return None  # approval-mode, pull-request-number, branch-changes, task-progress: not in the snapshot


def items(state, home=None, held=None):
    """The person's items as (text, color) pairs, in their order; those without a value are left out."""
    chosen = _dict(state.get("config")).get("statusline_items")
    if not isinstance(chosen, list):
        return []
    found = []
    for item in chosen:
        if not isinstance(item, str):
            continue
        try:
            text = item_text(item, state, home, held)
        except Exception:  # one odd value never blanks the person's line
            text = None
        if isinstance(text, str) and text.strip():
            text = "".join(ch for ch in text if ch.isprintable())[:TEXT_LIMIT]
            found.append((text, COLOR_OF.get(item)))
    return found
