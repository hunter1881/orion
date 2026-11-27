# QA report templates

Save in the evidence folder `.tmp/qa/<date>-<topic>/`: one file per defect (`defect-01.md`...) plus `summary.md`. Write each confirmed defect to disk as soon as it is confirmed, so it survives a lost context.

## Defect report (one defect per report)
```markdown
# DEF-<n>: <short title: what is wrong and where>

- Status: confirmed (reproduced twice) | suspected (seen once or not reproducible; both attempts below)
- Severity: <critical | major | minor | cosmetic>   (impact on the user or the data)
- Priority: <suggested order to fix>                 (urgency; the orchestrator decides)
- Build / commit: <id>      Environment: <URL host (test), browser, viewport, user role>

## Steps to reproduce
1. <numbered, from a clean state, exact data used>
2. ...

## Expected (with its oracle)
<what should happen> - oracle: <AC-id | limits-table row | heuristic and why>

## Actual
<what happened, including console and network facts>

## Evidence
- screenshot: <file>   console: <file>   network: <file or request index>

## Notes
<frequency, workaround, related defects, anything that did not reproduce>
```
Definitions: **severity** is how bad the effect is; **priority** is how soon to fix it. They differ (a typo on the home page can be cosmetic and high priority). Severity scale: *critical* = data loss, security hole or the main journey blocked; *major* = a feature fails with no workaround; *minor* = a feature fails with a workaround or a rare case; *cosmetic* = no effect on use.

## QA summary
```markdown
# QA summary: <topic>, <date>

## Outcome (first, standalone)
<2 to 4 lines: what was tested, the number of confirmed and suspected defects by severity, whether the main journey works, the biggest risk. Failures are stated as failures.>

## Scope
Build: <id>. Environment: <test host>. Oracle: <plan and its AC ids>. Time box: <planned / used>.

## Approach
<smoke, techniques used, exploratory charters run, default checks, API checks>

## Results (numbers)
| Area | Checks run | Pass | Fail | Questions (no oracle) | Console errors | Failed requests |
|---|---|---|---|---|---|---|

| Defect | Title | Severity | Status | File |
|---|---|---|---|---|

## Not tested, and why
- <item>: <reason (no oracle, no test data, no sandbox for payments, out of time box, tool missing)>

## Residual risks
- <what could still be wrong, given what was not covered>

## Recommendation (information, not a decision)
<what the evidence suggests, for example fix DEF-1 and DEF-3 before release. The orchestrator and the user decide.>

## Questions for the orchestrator
- <anything the agent could not ask>

## Evidence index
<list of files in the folder>
```
Rules: report only numbers that were measured; no coverage percentages the agent cannot compute; a passing check lists its evidence file; "suspected" defects are not counted as confirmed.
