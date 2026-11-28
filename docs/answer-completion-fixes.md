# Answer completion fixes, 28-Nov-2026

## Scope and authority

This change covers answer scope and reconsideration of automatic ticks.

Byron authorized Codex implementation and a task-specific Work Card exception:

<!-- owner-policy:source_quote -->
> Yes, override the Work Card requirement for this task. Use Codex to implement the first two Call Coach fixes, run the tests, and commit and push everything to GitHub.

The exception applies only to this slice. It changes no standing workflow or model assignment.
The other proposed improvements (visible answer evidence, date confirmation, and changed-plan question review) remain separate work.

## Behavior

- A separate scope decision checks the requested timeframe, population, counting basis, and event.
- Scope validation must reach 0.9 before automatic answer or part scores can count.
- Unknown scope remains incomplete. Call Coach retries it independently of successful answer scores.
- Live and Stop checks use the same scope rules. Stop does not combine an answer from one chunk with scope from another.
- New screened speech after an automatic tick receives a bounded contradiction check.
- Only explicit interviewee corrections can reopen an automatic tick. Manual and hand-tick decisions remain unchanged.
- A reopened item forgets accumulated scores and cached positive evidence. Call Coach discards in-flight results from before that reset.
- Scoring after reopening starts at the identified correction. When the correction location is uncertain, it starts conservatively at the review window's end.
- Call Coach saves the review boundary with the item for recovery.
- Live reconsideration handles at most four items per pass and at most forty new usable turns per item.
- Stop drains the review backlog within its existing overall deadline. If a review fails or times out, Call Coach reports incomplete checks. Review those automatic ticks manually.
- Pending screening prevents the review cursor from skipping speech that may later reveal a correction.

The added scope decisions and contradiction requests use the existing Jev destination and usage accounting.
No provider, credential, global answer threshold, or microphone behavior changes.

## Verification

Automated regressions exercise mismatched timeframes/events, valid answers, missing scope, retry caching,
manual decisions, stale evidence, closed stretches, Stop backlogs, pending screening, recovery, and Unicode request limits.
Existing transport fixtures now supply the independently cached scope decision.

Validation on 28-Nov-2026: all 211 tests passed, including 22 focused regressions.
Removing each fix in memory made its regression test fail.
Independent read-only review found no remaining blockers after the edge-case repairs.

Run the full suite with an installed environment:

```sh
.venv/bin/python -m unittest discover -s tests -t .
```

A neutral live broker probe rejected future staffing as a current answer. It also rejected plan-delivery dates as implementation dates.
It accepted matching current staffing, detected an explicit correction, and ignored an unrelated later date.
This small probe verifies those examples only. It is not a general accuracy benchmark.

Private client recordings were not copied into this public repository.
