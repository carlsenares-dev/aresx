"""Numbers and times in the display's words, as the Claude side writes them (display/format.ts)."""
import datetime as dt


def clock_text(seconds):
    """42s, 4m 10s, 2h 05m."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m {seconds % 60:02d}s"
    return f"{minutes // 60}h {minutes % 60:02d}m"


def tokens_text(tokens):
    """950, 37k, 2.4M."""
    if tokens < 1000:
        return str(tokens)
    if tokens < 1_000_000:
        return f"{round(tokens / 1000)}k"
    return f"{tokens / 1_000_000:.1f}M"


def ago_text(seconds):
    """just now, 3 min ago, 2 h ago."""
    minutes = int(seconds // 60)
    if minutes < 1:
        return "just now"
    if minutes < 120:
        return f"{minutes} min ago"
    return f"{minutes // 60} h ago"


def clock_at(epoch, now):
    """A reset time on this machine's clock: 21:40 within a day, else Thu 09:00."""
    at = dt.datetime.fromtimestamp(epoch)
    return at.strftime("%H:%M") if epoch - now < 20 * 3600 else at.strftime("%a %H:%M")
