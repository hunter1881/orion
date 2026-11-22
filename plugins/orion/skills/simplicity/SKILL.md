---
name: simplicity
description: "Simplicity before patterns: an abstraction enters only with two real implementations or a test that needs it. Use when designing or reviewing code structure."
---

# Simplicity before patterns

Decision (2026-11-13), after the multi-agent audit of 11/12 (topic F): avoid over-engineering.

- An interface, a pattern (factory, strategy, registry…) or a layer of abstraction enters only if today it has **2 or more real implementations**, or if a test needs it (for example, to substitute something expensive or external).
- The table of patterns of an architecture is a map, not an obligation: it is applied when the second case appears, not before.
- For the reviewer, "an abstraction with a single implementation and no test that needs it" is a minor finding, with the proposal of the simple version.
- If the project or the company defines something else, theirs wins.
