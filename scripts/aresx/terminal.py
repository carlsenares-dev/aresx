"""Render untrusted text for a terminal, including reports that may be printed later."""
import os

QUOTE = "  | "


def escape(value, *, multiline=False):
    layout = "\n\t" if multiline else ""
    return "".join(c if c.isprintable() or c in layout else repr(c)[1:-1] for c in str(value))


def print_line(message, *, file=None, flush=False):
    print(escape(message), file=file, flush=flush)


def quote(text, stream):
    """Text of a job as `stream` shows it, with a mark before every row, so that none can pass for one of ours. A terminal
    continues a long line at its left edge, without the mark, so there the line is cut to the terminal's width first."""
    lines = escape(text, multiline=True).split("\n")
    columns = width(stream)
    if columns:
        # What the stream can't encode prints escaped, and so takes more columns.
        shown = (line.encode(stream.encoding, "backslashreplace").decode(stream.encoding) for line in lines)
        lines = [row for line in shown for row in rows(line, columns - len(QUOTE))]
    return "\n".join(QUOTE + line for line in lines)


def width(stream):
    """The columns of the terminal behind `stream`, or None if there is no terminal."""
    try:
        return os.get_terminal_size(stream.fileno()).columns or 80  # 0: the terminal doesn't know
    except (OSError, ValueError):
        return None


def rows(line, columns):
    """The line in pieces that each fit into `columns`."""
    pieces, used = [""], 0
    for c in line.expandtabs():
        wide = 1 if c.isascii() else 2  # at most: terminals disagree about many characters beyond ASCII
        if used and used + wide > columns:
            pieces.append("")
            used = 0
        pieces[-1] += c
        used += wide
    return pieces
