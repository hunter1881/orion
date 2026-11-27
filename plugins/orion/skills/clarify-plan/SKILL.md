---
name: clarify-plan
description: "Turn a user's idea, brainstorm or request into a clear, definitive plan for a feature, a bug fix or a research task, asking the user only the questions that change the plan. Use in the main conversation before any Medium or High work starts, or when the user asks to organise ideas or make a plan."
---

# Clarify and plan (decision 2026-11-27)

The orchestrator runs this skill **in the main conversation**: subagents cannot ask the user questions (Claude Code removes the question tool from them), so the interview never goes to an agent. The output is a plan the worker, the reviewer and the QA agent all use.

## With Claude Code plan mode
Plan mode (Shift+Tab) keeps the session read-only until the plan is approved; this skill decides what the plan must contain. Use both: in plan mode, run this flow, and present the final plan for approval in the template's format; after approval, save it under `## Plan` in the stage notes before building.

## Flow
1. **Classify** the work: feature, bug or research. A mix is split into one plan per item.
2. **Read first.** Code, stage notes, docs and earlier decisions answer many questions; never ask the user what the project already says.
3. **Draft the plan** from the template ([plan-template.md](plan-template.md)) with sensible defaults, each marked `[ASSUMPTION]`.
4. **Ask only what changes the plan:** at most **3 questions per turn**, multiple choice, the recommended option first with one line of why. A default the user can live with is stated, not asked. Never ask for something you can verify yourself.
5. **Repeat 3-4** until the ready gate passes. Stop asking when the remaining unknowns would not change the tasks; leave them as open questions with an owner.
6. **Ready gate:** goal clear; scope in and out written; every acceptance criterion testable; risk level set (skill `orion:risk-levels`); research needed named (skill `orion:research`); tasks of about 15 minutes with files and tests; no open question that blocks the first task.
7. **Save** the plan under `## Plan` in the project's stage notes and give each role its part (see "Handoff" in the template).

## What to find out, by type
**Feature**
- Who uses it and what they are trying to do; what "done" looks like for them.
- Scope in and out (what this version will not do).
- Acceptance criteria as Given/When/Then, each with an ID (`AC-1`…), so tests, review and QA can cite them.
- Data and limits: every input, its type, required or not, minimum and maximum length or value, format, and where the limit lives (database, API, UI). QA's field contract matrix is built from this.
- Edge cases: empty, maximum, invalid, duplicate, concurrent use, permissions, errors and slow network.
- Non-functional needs, using ISO/IEC 25010's nine characteristics as a checklist (functional suitability, performance efficiency, compatibility, interaction capability, reliability, security, maintainability, flexibility, safety): ask only those that matter here. Accessibility (skill `orion:accessibility`) and security (skill `orion:security`) are defaults, not questions.
- A good item is independent, negotiable, valuable, estimable, small and testable (INVEST): split anything that is not small or testable.

**Bug**
- Steps to reproduce, expected vs actual (with the source of "expected"), since when, environment.
- Scope: who and what else is affected; data already damaged?
- Root cause vs symptom: whether the cause is a design decision (then skill `orion:research` applies before code).
- The test that will fail first (red) and the regression risk of the fix.

**Research**
- The decision it serves and who makes it.
- The options already known and the criteria to compare them.
- The sources (skill `orion:research`), the time box, and what "answered" looks like.

## Asking well
- One topic per question; no compound questions.
- Use examples when a rule is abstract: example mapping (story, rules, examples, questions) keeps a story conversation to about 25 minutes.
- Mirror the user's words in the plan, then the technical terms.
- When the user's answer contradicts the code or an earlier decision, say so and ask which wins.

## Sources (seen 2026-11-27)
- Given/When/Then: martinfowler.com/bliki/GivenWhenThen.html (credited to Daniel Terhorst-North and Chris Matts).
- INVEST: xp123.com/articles/invest-in-good-stories-and-smart-tasks/ (Bill Wake, 2003).
- Example mapping: cucumber.io/blog/bdd/example-mapping-introduction/ (Matt Wynne, 2015).
- Definition of Done: scrumguides.org/scrum-guide.html (2020). The Scrum Guide has no "Definition of Ready"; the ready gate above is Orion's own.
- ISO/IEC 25010 nine characteristics: iso25000.com (the edition year is not stated on that page).
- Prior art read: Superpowers `brainstorming` and `writing-plans` (ask only what changes the build, state defaults), BMAD planning workflows (requirement IDs with verification, assumption tags). Not taken: their extra documents and round trips.
