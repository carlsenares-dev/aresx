"""The one rule for how old a held value is, and when its time can't be trusted (docs/freshness.md).

A value keeps the time its read began. Order comes from whose turn it is (one Background runs one read at a time;
the usage cache's claim decides which read's outcome is kept), never from comparing times. The clock is used only
for age. A time that lies ahead of now by more than AHEAD seconds was taken before the clock went back: its age is
unknown, and it is never fresh.
"""
AHEAD = 5
CURRENT_FOR = 15
"""A read that began within this many seconds is current. Reads come about once a second."""


def ahead(at, now):
    """Whether `at` lies in the future: a time taken before the clock went back."""
    return at > now + AHEAD
