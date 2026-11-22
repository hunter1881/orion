---
name: security
description: "Application security baseline (OWASP ASVS 5.0 by level, MASVS for mobile) and verification. Use when building or reviewing any web app, API, mobile app, authentication, personal data, file upload or secret handling."
---

# Application security (all projects)

Decision (2026-11-17): a security baseline for every app, current and new, regardless of technology or framework.

## Target: OWASP ASVS 5.0 by level
Reference: https://owasp.org/www-project-application-security-verification-standard/ — check the official requirement text, do not cite requirements from memory.

| App | Minimum level |
|---|---|
| Any web app or API | **L1** |
| Personal data, login, payments, or health data | **L2** |
| Critical data or high-value target | L3 in the affected chapters |

Health data (for example the clinical project) is L2 at minimum.

Chapters to cover: V1 encoding and sanitization, V2 validation and business logic, V3 web frontend (security headers, CSP), V4 APIs, V5 file handling, V6 authentication, V7 sessions, V8 authorization, V9/V10 tokens and OAuth/OIDC, V11 cryptography, V12 secure communication (TLS always), V13 configuration, V14 data protection, V15 secure coding and dependencies, V16 security logging and error handling, V17 WebRTC (only if real-time audio/video).

## Mobile apps: OWASP MASVS
Only when there is a mobile app: storage, crypto, auth (also offline), network (TLS and certificate validation), platform (minimal permissions), code (no secrets in the app, safe dependencies), privacy (minimum data, with consent). RESILIENCE (anti-tampering, anti-reverse-engineering) only for high-value apps.

## Baseline rules (all apps)
- No secrets in code or repo; secrets live in a vault or environment configuration.
- Authorization checked on the server for every request; each user sees and does only what belongs to them.
- Validate input on the server; encode output for its context; parameterized queries.
- TLS for all traffic, including database connections.
- Errors: full technical detail in the log, never shown to the user.
- Logs record security events (login, permission denied, changes of privileges) without passwords, tokens or personal data; request and response bodies are not logged by default.
- Dependencies: zero known **high or critical** vulnerabilities in production dependencies; any exception is recorded with a reason and an expiry date.
- File uploads: check type, size, name and path; never trust the client's path.
- Collect only the data needed. Apply the personal-data law of the jurisdiction (check the norm before claiming a specific obligation).

## How it is verified
- Automated tests per relevant control, plus dependency and secret scanning in every build.
- A security report readable by an auditor or pentester for L2+ apps.
- Code that deletes, moves or protects existing data, or touches secrets or authentication, is High risk (new code with no users yet is Medium, with its safety requirements tested) under skill `orion:risk-levels` (threat-analysis skill, Opus reviewer).
