---
name: accessibility
description: "Accessibility baseline (WCAG 2.2 AA, mobile touch targets, media captions) and how it is verified. Use when building or changing any UI, HTML report, document or video."
---

# Accessibility for people with disabilities (all projects)

Decision (2026-11-17): accessibility is the first standard applied to every app, current and new, regardless of technology or framework. It is the user's top priority among the general standards.

## Target
- **WCAG 2.2 level AA (all A and AA criteria)** for every web app, mobile app, HTML report and digital document. Reference: https://www.w3.org/TR/WCAG22/ — do not paraphrase criteria from memory when it matters; check the official text.
- Mobile apps apply the same criteria plus the platform minimums (iOS 44 pt, Android 48 dp touch targets).

## Rules when building or changing UI
- Every control has an accessible name; icon-only buttons have a label.
- Every field has a real visible label (a placeholder is not a label); autocomplete purpose on personal-data fields.
- Contrast: 4.5:1 text, 3:1 large text, icons, borders and focus indicators.
- Never color alone to convey state; add text or an icon.
- Touch targets: 24×24 px minimum (WCAG floor), 44 px as the design target.
- Works at 200% zoom and at 320 px width without horizontal scroll; text spacing can grow without breaking.
- Orientation is not locked.
- Everything works with keyboard only; focus is visible, in logical order, never trapped, never hidden by sticky bars or popups, and returns to its origin when a dialog or menu closes.
- Errors are written in text: which field failed and how to fix it.
- Status messages ("Saved", "Error") are announced without moving focus; important messages do not disappear before they can be read.
- Legal, financial or destructive actions can be confirmed, reviewed or undone.
- Help, when it exists, is always in the same place; do not ask twice for the same data.
- Login without puzzles: allow pasting passwords and codes; no memorizing or transcribing.
- Drag and complex gestures have a single-click alternative; actions fire on release.
- Nothing flashes more than 3 times per second; respect the OS "reduce motion" setting (web: `prefers-reduced-motion`) for non-essential animation.
- Page/document declares its language (and language changes in fragments).
- Session timeouts warn and allow extension.
- Use native semantic elements before ARIA; never use overlay products as a fix.

## Video and media output (including documentaries)
- Captions on every video with speech; caption text meets contrast.
- Information shown only on screen (on-screen text, charts) is also said by the voice, or covered by audio description.
- No flashes above 3 per second — the animation engine should test this, not rely on review.

## How it is verified (a written rule is context, not a lock)
- **Automatic, every build:** an accessibility scanner (for example axe) over every screen and every open dialog, failing the build on violations; contrast measured in a real browser. Automatic tools catch only part of the problems (commonly cited: about 30%).
- **Manual, required, with date and name of who did it:** keyboard only, a screen reader (NVDA/Narrator, VoiceOver, TalkBack) completing a real task, 200% zoom, rotation on a phone or tablet, grayscale or color-blindness simulation.
- **With real users:** at least once per app, a person with a disability completes a real task.
- Repeat the manual checks when the UI changes significantly.
- Each app keeps an accessibility conformance report, criterion by criterion, and a public accessibility statement.

## Interaction with other rules
- A UI change that breaks an AA criterion is a defect, not a style finding.
- Applies on top of skill `orion:risk-levels`: accessibility checks of the touched screens are part of "the tests of the area".
