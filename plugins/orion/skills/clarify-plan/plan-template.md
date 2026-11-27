# Plan template

About 60 lines at Medium, 120 at High. Saved under `## Plan` in the stage notes.

```markdown
## Plan: <short name>  (type: feature | bug | research; risk: Low | Medium | High, trigger: <why>)

### Goal
<one or two sentences: who, what, why>

### Scope
- In: ...
- Out: ...

### Assumptions
- [ASSUMPTION] ... (confirmed by the user | default kept)

### Acceptance criteria
- AC-1: Given ..., when ..., then ...
- AC-2: ...

### Data and limits (features)
| Field | Type | Required | Limits (min/max, format) | Where the limit lives (DB / API / UI) |
|---|---|---|---|---|

### Edge cases
- ...

### Non-functional needs
- ... (only the ones that matter; accessibility and security are defaults)

### Risks
- <risk>: <level and why>

### Research needed (skill orion:research)
- <question>: <source to check> (or "none: point bug")

### Tasks (about 15 minutes each)
1. Task 1 of N: <what>; files: ...; tests: ...; criteria: AC-1
2. ...

### Open questions
- <question> (owner: user | orchestrator; blocks: task N | nothing)

### Handoff
- Worker: tasks, criteria, files, never-skip tests.
- Reviewer: criteria to check, risky paths, research note.
- QA (when called): criteria and the data-and-limits table as the oracle.
```
