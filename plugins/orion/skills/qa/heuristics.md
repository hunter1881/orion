# QA heuristics: compact checklists

Heuristics suggest where to look; they are fallible. A heuristic is an oracle only when a mismatch is worth a question to the owner.

## 1. Product elements (SFDIPOT)
Source: Bach, Heuristic Test Strategy Model (satisfice.com; v6.3 confirmed to exist, its product-factor letters are per the usual definition, not verified here).
- **Structure:** what the product is made of (screens, components, files, services).
- **Function:** what it does (features, calculations, error handling).
- **Data:** what it processes (inputs, outputs, stored data, limits, lifecycle).
- **Interfaces:** how it connects (UI, API, imports and exports, other systems).
- **Platform:** what it depends on (browser, OS, device, viewport, network).
- **Operations:** how it is really used (users, scenarios, extremes, permissions).
- **Time:** timing and order (timeouts, concurrency, scheduled work, dates, time zones).

## 2. Oracles: FEW HICCUPPS
Source: developsense.com/blog/2012/07/few-hiccupps (Bolton), names as in the article, read 2026-11-27. A problem is possible when the product is inconsistent with:
1. **Familiarity:** patterns of problems seen before.
2. **Explainability:** we can explain the behaviour to ourselves and others.
3. **World:** what we know about the real world.
4. **History:** past versions of the product.
5. **Image:** the image or brand the organisation wants.
6. **Claims:** what important people say in writing or speech (the plan, the criteria).
7. **Comparable Products:** similar products or alternative algorithms.
8. **User Desires:** what reasonable users would want (formerly "User expectations").
9. **Product:** other elements of the same product (same thing, same behaviour).
10. **Purpose:** the explicit and implicit uses of the product.
11. **Statutes and Standards:** relevant laws, regulations and standards.

## 3. Attack ideas
Source: Hendrickson, Test Heuristics Cheat Sheet (testobsessed.com); the category names are per the usual definition, not verified here (the site's certificate failed on 2026-11-27).
- **Boundaries:** empty, one, many; min, max, just outside; first and last of a list; zero and negative.
- **CRUD:** create, read, update, delete each object; read after update; delete something that other data uses; create a duplicate.
- **Interruptions:** cancel midway, back button, refresh, close the tab, lose the network, session expires, a second tab changes the same data.
- **Data types:** wrong type, huge size, special characters, emoji, other languages and right-to-left text, different date and number formats.
- **Follow the data:** enter a value once, then find everywhere it appears (list, detail, export, email, API, report) and check it is the same and updated.
- **Repeat and race:** double submit, rapid clicks, the same action from two sessions.
- **Starvation and flooding:** many items, a very long list, a very slow response.
- **Configuration and permissions:** each role, no role, another user's data, a changed setting.

## 4. WCAG 2.2 hand checks
Source: w3.org/TR/WCAG22, titles and levels read 2026-11-27. Plus the rest of the baseline in skill `orion:accessibility`.
| SC | Title | Level | Hand check |
|---|---|---|---|
| 2.1.1 | Keyboard | A | Every function works with the keyboard alone; no trap |
| 2.4.7 | Focus Visible | AA | The focus indicator is visible on every control |
| 2.4.11 | Focus Not Obscured (Minimum) | AA | A focused control is not entirely hidden by a sticky header, banner or dialog |
| 2.5.8 | Target Size (Minimum) | AA | Pointer targets are at least 24 by 24 CSS pixels, unless an exception applies |
| 3.3.1 | Error Identification | A | The field in error is identified and the error is described in text |
| 3.3.2 | Labels or Instructions | A | Every input has a label or instruction |
Level A criteria are part of the AA target (AA includes A). Also check by hand: accessible names, heading order, contrast, zoom to 200 percent and reflow at 320 px width, reduced motion.

## 5. OWASP WSTG ids for a tester (not a pentest)
Source: github.com/OWASP/wstg, `checklists/checklist.md` on the `master` branch, read 2026-11-27. **Version caveat:** these are the master-branch names; the released v4.2 on wstg.owasp.org names input validation `INPV` (not verified here), and the project says ids can change between versions. Always write the version next to an id in a report (for example `WSTG-INJT-04, master`).
- **Authorization:** ATHZ-02 Bypassing Authorization Schema; ATHZ-03 Privilege Escalation; ATHZ-04 Insecure Direct Object References.
- **Session:** SESS-01 Session Management Schema; SESS-02 Cookies Attributes; SESS-06 Logout Functionality; SESS-07 Session Timeout; SESS-11 Concurrent Sessions.
- **Session, form protection:** SESS-05 CSRF (id to verify on master; not in the verified list).
- **Error handling:** ERRH-01 Improper Error Handling.
- **Input validation (master `INJT`):** INJT-01 Reflected XSS; INJT-02 Stored XSS; INJT-03 HTTP Parameter Pollution; INJT-04 SQL Injection; INJT-19 Mass Assignment; INJT-20 CSV Injection.
- **Business logic:** BUSL-01 Business Logic Data Validation; BUSL-05 Number of Times a Function Can Be Used Limits; BUSL-06 Circumvention of Work Flows; BUSL-08 Upload of Unexpected File Types.
- **Authentication:** ATHN-02 Weak Lock Out Mechanism; ATHN-08 Weak Password Change or Reset Functionalities.
Benign probes only, on a test environment, on data the run created.
