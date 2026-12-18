"""The tool's answer: the display's settings and readings in words, from values held in memory only.

The person's own paths (the settings file, account folders) are named; a failed read gives only its short reason.
"""
from . import jobs, render, settings as settings_module
from .background import CURRENT, STALE, WAITING
from .freshness import ahead
from .words import ago_text, clock_at, clock_text


def account_line(account, entry, settings, now):
    where = account.home or "Claude Code's default folder"
    entry = entry or {}
    reading, failure = entry.get("reading"), entry.get("failure")
    if not isinstance(reading, dict) or not isinstance(reading.get("read_at"), (int, float)):
        state = f"not read: {failure['error']}" if failure else "not read yet"
        return f"  {account.name} ({where}): {state}"
    parts = []
    for label, key in (("5 hours", "five_hour"), ("week", "week")):
        window = reading.get(key)
        if isinstance(window, dict) and isinstance(window.get("used_percent"), (int, float)):
            resets = window.get("resets_at")
            text = f"{label} {window['used_percent']}%"
            if isinstance(resets, (int, float)):
                text += (f" (expired: its window reset at {clock_at(resets, now)})" if resets <= now
                         else f" (resets {clock_at(resets, now)})")
            parts.append(text)
    read_at = reading["read_at"]
    if ahead(read_at, now):
        age = f"{read_text(read_at, now)}, so not shown"
    elif render.stale(reading, settings, now):
        age = f"{read_text(read_at, now)}, too long ago to show"
    else:
        age = read_text(read_at, now)
    line = f"  {account.name} ({where}): {', '.join(parts) or 'no figures'}; {age}"
    if failure:  # a stored reading deletes the failure: one that is there came after it
        line += f"; the last read failed: {failure['error']}"
    return line


def read_text(at, now):
    return "read at an unknown time (the clock went back since)" if ahead(at, now) else f"read {ago_text(now - at)}"


def jobs_line(settings, view, where, now):
    """`view`: the jobs read as background.View. Said as the footer draws it (render.build), by the view's state:
    a current read as now, none while a fresh read is on its way, a stale read as at that read with how long it has
    not been read. The count is of the rows the footer draws."""
    feed, error = view.value, view.error
    failed = f"; the last read failed: {error}" if error else ""
    if feed is None:
        return "Jobs: not read yet" + (f" ({error})" if error else "")
    if view.state == WAITING:
        return (f"Jobs shown ({settings.which}): none while a fresh read is on its way (the last one was "
                f"{read_text(view.at, now)}){failed}")
    at = now if view.state == CURRENT else view.at
    if where is None and settings.which != "all":
        count = f"how many is known once Codex has drawn the footer ({len(feed.rows)} in the whole job store)"
    else:
        thread_id, cwd = where or (None, None)
        count = str(len(jobs.line_rows(feed, settings.which, thread_id, cwd, at)))
    if view.state == CURRENT:
        when = read_text(view.at, now)
    else:
        when = f"not read for {clock_text(view.age)}, shown as at that read"
        if ahead(view.at, now):
            when += ", " + read_text(view.at, now)
    return (f"Jobs shown ({settings.which}): {count}; {when}"
            + (f", {feed.unreadable} unreadable" if feed.unreadable else "") + failed)


def settings_lines(settings):
    """Every setting by its name in words, with its value and its name in the file; then the accounts found."""
    lines = ["Settings (ask Codex in plain words to change one, or edit the file):"]
    for name in settings_module.SETTINGS:
        value = settings.value_of(name)
        if name == "claude_accounts" and not value:
            value = "empty: the default account"
        elif name == "five_hour" and value == "when high":
            value = f"when high ({settings_module.HIGH_FIVE_HOUR}% or more)"
        lines.append(f"  {settings_module.TITLES[name]}: {value} ({name})")
    if settings.found:
        default = "Claude Code's default folder"
        found = ", ".join(f"{a.name} ({a.home or default})" for a in settings.found)
        lines.append(f"  Claude accounts found: {found}")
        lines.append("  Add one with the settings tool or edit claude_accounts in the file.")
    lines.append(f"  Claude usage is read every {settings.usage_minutes:g} minutes.")
    return lines


def text(settings_view, held_usage, usage_error, jobs_view, where, now):
    """`settings_view` and `jobs_view`: the held settings read (settings.Loaded) and jobs read as background.View;
    `where`: the last drawn snapshot's thread id and folder, or None."""
    loaded, error = settings_view.value, settings_view.error
    error = settings_module.unreadable_reason(error) or error
    if loaded is None:
        if error:
            return (f"The settings file has not been read yet: {error}. Until it is, the display shows your own "
                    "items only.")
        return ("The settings file has not been read yet. If this stays so, the file can't be reached (a stalled "
                "volume, or a file that isn't a plain file).")
    settings = loaded.settings
    lines = [f"Settings file: {loaded.file}" + ("" if loaded.found else " (not there: every default is used)")]
    if error:
        lines.append(f"The last read of the settings file failed: {error}. These are the last settings read, "
                     f"{read_text(settings_view.at, now)}.")
    elif settings_view.state == STALE:
        lines.append(f"The settings file has not been read for {clock_text(settings_view.age)}; these are the "
                     "last settings read.")
    elif settings_view.state == WAITING:
        lines.append(f"A fresh read of the settings file is on its way; these are the last settings read, "
                     f"{read_text(settings_view.at, now)}.")
    lines += settings_lines(settings)
    lines += [f"Problem: {p.text}" for p in settings.problems]
    if not loaded.found:
        lines += ["The file is not there and could not be written; every default is used. To change a setting, "
                  "create it with these lines:", settings_module.TEMPLATE.rstrip()]
    if not settings.is_on:
        return "\n".join(lines)
    if settings.show_usage:
        lines += [account_line(a, held_usage.get(a.key), settings, now) for a in settings.accounts]
        if usage_error:
            lines.append(f"The last usage pass failed: {usage_error}")
    if settings.show_jobs:
        lines.append(jobs_line(settings, jobs_view, where, now))
    return "\n".join(lines)
