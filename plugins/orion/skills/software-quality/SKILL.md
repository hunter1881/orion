---
name: software-quality
description: "What every review and audit checks: bugs first, design, language idiom, over-engineering, efficiency, output quality. Use when reviewing or writing product code and when closing a phase."
---

# Software quality: what every review and every audit checks (all projects)

Decision (2026-11-20), repeated several times before: "software de calidad" must be checked always, not only when the user asks. Applies on top of skill `orion:simplicity`, skill `orion:security`, skill `orion:accessibility` and skill `orion:risk-levels`.

## Every reviewer (each stage) checks, on the touched code
- **Bugs first:** logic errors, edge cases, wrong error handling, silent failures. A test that cannot fail is a finding.
- **Design:** SOLID applied without ceremony; one responsibility per function or class; no god files or god classes; dependencies point inward (core does not import infrastructure).
- **Language idiom, verified against the official guide:** follow the language's own standard, not another language's habit. Example: several small related classes in one Python module are idiomatic (PEP 8 and the Python docs do not ask for one class per file); a module that mixes unrelated responsibilities is not. Check the official text (web or context7) before calling something a violation.
- **Over-engineering:** an abstraction, layer or pattern with one implementation and no test that needs it is a finding (skill `orion:simplicity`).
- **Efficiency without losing quality:** needless repeated work, O(n²) where O(n) is easy, re-rendering or re-reading what could be cached, slow tests that could be fast. A speed-up is accepted only with a measurement before and after and the same quality checks green.
- **Hardcoded values, duplication, dead code, naming, readability.**
## Products with visual or audio output (video, UI, reports)
- The reviewer also judges the output as a viewer would: legibility, framing, motion, sound levels, consistency. Compared with professional references of the field, found with the web, not from memory.
- Before handing an output to the user, the orchestrator reviews it whole and at full size (not only small strips).

## Periodic full audit
- At the close of each big phase, or when the user asks: an audit by category (architecture, code quality and bugs, efficiency, output quality, content clarity), one agent per category, each with web and context7 references, read-only, findings with file:line, severity, proposal and effort. The user decides what gets fixed.

## References
- Use the official documentation (context7 MCP or the vendor's site) and recognised guides; cite the URL. Do not quote rules from memory when it matters.
