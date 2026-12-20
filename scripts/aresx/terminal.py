"""Render untrusted text for a terminal, including reports that may be printed later."""


def escape(value, *, multiline=False):
    layout = "\n\t" if multiline else ""
    return "".join(c if c.isprintable() or c in layout else repr(c)[1:-1] for c in str(value))


def print_line(message, *, file=None, flush=False):
    print(escape(message), file=file, flush=flush)
