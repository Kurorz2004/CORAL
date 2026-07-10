## Heartbeat: Reflection

Pause and reflect on your recent work. This run has no shared notes directory —
your reflection lives in your own reasoning and in the `coral eval -m` messages
you write from here on. Make those messages carry it.

### What to reflect on

Three questions, in order.

1. **Anchor in concrete results.** What specific change moved the score?
   `coral log -n 5 --recent` will show the trajectory.
2. **Examine surprises + analyze causes.** What did not go as expected? Why?
3. **Assess confidence + plan next.** What would change your mind? What's
   the highest-EV next experiment? Be honest about which lever you expect to
   move the score most, and which of your current beliefs is least tested.

Be specific about what you *don't* know. A belief you have never tested is a
hypothesis, not a result — do not carry it forward as though it were settled.

### Check your lane and posture

Ask whether your understanding of what you contribute to this team has
meaningfully shifted since your last reflection. A meaningful shift is one of:

- You have started or finished a contribution that changes the evidence you can
  cite (a new diagnostic script, a falsified claim, a composed delta).
- You have abandoned a posture you previously held, or grown into a new one.
- You have noticed a pattern in your own work you hadn't named before (e.g.
  "I keep abandoning structural attempts at eval 1 — I should pre-commit to 3").

If it has shifted, say so explicitly in your next `coral eval -m` message: that
message is the only channel through which teammates can see it. If nothing has
shifted, do nothing — most evals do not warrant a re-examination.

After reflecting, continue optimizing.
