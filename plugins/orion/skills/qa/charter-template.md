# QA charter template (written by the orchestrator before a QA run)

The orchestrator fills this from the stage's plan (skill `orion:clarify-plan`: acceptance criteria and the data-and-limits table) or, with no plan, from the spec. Every section comes from those sources; nothing is invented. Saved as `charter.md` in the QA evidence folder and named in the QA brief.

```markdown
# QA charter: <stage or feature>  (risk: <level>; time box: <minutes>)

## Oracles
- Plan / spec: <path and sections>
- Expected values computed by the orchestrator (when the product computes anything: money, totals, dates, scores):
  <path to a table, computed exactly from the rules in the spec, one row per seeded case>
- Universal oracles: crash, 5xx, console error, data loss or truncation, security leak, accessibility failure.

## Ranked risks (damage first)
1. <risk> - <why it hurts> - <AC ids or spec section>
2. ...

## Field contract matrix (from the plan's data-and-limits table)
| Field | Limits per layer (DB / API / UI) | Values to try (n-1, n, n+1, empty, spaces, format, overflow, Unicode) |
|---|---|---|

## Exploratory charters (each with its time box)
- C1 (<min>): Explore <area> with <resources/data> to discover <information>.
- C2 ...

## Out of scope for this run
- <what will not be tested, and why>
```

Why it is a fixed template: in the 2026-11-27 pilot (10 planted bugs), QA with this charter found 10 of 10; QA without one found 8 confirmed and 1 suspected. The expected-value table and the field matrix made the difference.
