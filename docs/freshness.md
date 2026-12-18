# How old a shown value is

One written rule for both jobs displays: the Claude Code side (`display/`, TypeScript) and the Codex side
(`scripts/aresx/statusline/`, Python). They share the rule, not code: one runs inside Claude Code and the other as
its own process, and a bridge between them would be bigger than the rule.

1. Every shown value has one source and one time: when the read that produced it began.
2. A value is handed out only together with its state, through one function per display (on the Codex side,
   `Background.view()`).
3. "Never read" has an age too, counted from when the value was first wanted.
4. Order comes from whose turn it is. Where a transport can return older values (`$.store` on the Claude side),
   order by time, but a held time ahead of now always gives way.
5. A time ahead of now means unknown age, never fresh.
6. A read without figures is a failed read.
7. "Now" is the clock's time when the value is drawn, never a time held from an earlier moment: a timer only says
   when to draw again. (A held time lags the reads that land after it, which rule 5 would then call unknown.)

The clock is used only for age. On the Codex side, "whose turn" is one run at a time per kind of read (so the last
to finish is the last begun) and, for the shared usage cache, the claim: only the read whose claim is still the
stored one settles the account.

Each side tests the same cases under the same names: slow read, hung read, never read, clock set back, source
changed.
