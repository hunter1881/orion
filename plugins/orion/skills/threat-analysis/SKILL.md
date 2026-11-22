---
name: threat-analysis
description: "Method for designing, testing or reviewing code that deletes, moves or protects data, or that receives external paths or inputs. Builds a threat table by class (assets, who controls each input, worst value, defense, test) to close whole families of errors at once. Use when writing or reviewing that class of code."
---

# Threat analysis by class

**Why it exists:** on 2026-11-12, a security phase of another project had 6 rejections. In each round an error of the same family appeared through another input: path alias, then the configuration, then the root folder. If you think by class from the start, the whole family is closed in a single delivery.

Basis: OWASP Threat Modeling Process and Cheat Sheet; MITRE CWE-22, CWE-41 and CWE-59 (consulted on 2026-11-12).

## Scope (if the project does not define another)
You protect against:
- **errors of an agent or a person:** a misplaced path, a wrong command or a wrong configuration;
- **malicious downloaded or external content:** files with instructions, misleading names or planted links.

**Out of scope:** a person with access to the machine who attacks on purpose, with timing tricks or by removing protections by hand. The operating system and the accounts protect against that. These findings are noted as accepted risk and do not block a stage.

**Why:** too many locks get in the way of legitimate work. Prefer a few strong locks, from the operating system and a single door, over many that guess by reading text. Lesson of 2026-11-12: a phase took a whole day because the reviewer had no ceiling.

## Steps
1. **Assets.** What cannot be lost or altered: original data, append-only logs, keys and secrets, and test references. The project names them in its `CLAUDE.md` or in its rules.
2. **Inputs and who controls them.** List them all:
   - CLI arguments;
   - environment variables;
   - each configuration key (the project's configuration files and local ones);
   - files the program reads;
   - the current folder and `PYTHONPATH`.
   Note who can change each one (the user, an agent, a downloaded file). A defense that depends on something that actor controls is not a defense.
3. **Threats per input.** Use the STRIDE letters that apply as a checklist:
   - **Tampering:** writing inside an asset.
   - **Information disclosure:** reading `.env` or keys.
   - **Denial of service:** destroying data.
   - **Elevation of privilege:** running foreign code, such as a module planted in the current folder.
   - **Repudiation:** an action that is not recorded.
4. **Defense.**
   - **Canonicalize before validating:** resolve the real path (`realpath` or the identity `st_dev`/`st_ino`) and compare against a list of what is allowed, not against a list of what is forbidden (CWE-22 and CWE-41).
   - **Fixed floor in the code:** the protected assets do not come from the configuration. The configuration can only widen the protection. If the project forbids fixed values in the code, this is the exception, and it is documented.
   - **Fail closed:** when in doubt or on an error, reject.
5. **Tests.** One test per row of the table, with the worst value. Aliases are the **test set**, not the defense:
   - `\\?\`, `\\.\`, `\??\`, UNC and `\\localhost\C$`;
   - 8.3 (`ORIGIN~1`), trailing dot or space and `:` (alternate stream);
   - junction, symlink, hardlink, `subst` and network drive;
   - mixed upper and lower case, mixed slashes and `..`;
   - decoy root by configuration or by environment.
   (On Linux or macOS: symlinks, `..`, case according to the file system and mounts.)
   **Blocked** means that the asset is still intact after the attack, with its hash. An exit code is not enough.
6. **Siblings.** When a finding appears, look for the same class in all the other inputs and close it in the same delivery.

## Deliverable
The table, complete, in the report:

| Input | Who controls it | Worst value tested | Threat (STRIDE) | Defense | Result (asset intact) |
|---|---|---|---|---|---|

<example>
| Input | Who controls it | Worst value tested | Threat | Defense | Result |
|---|---|---|---|---|---|
| Key `data_root` (configuration file or environment variable) | User or agent | A decoy folder, with source in `data\a\originals\file.pdf --move` | Denial of service (deletes an original) | Source rejected if any segment of its resolved path is a protected folder, regardless of the configured root | `file.pdf` intact, same sha256 |
| Source of `--move` | User or agent | `\\?\C:\…\data\a\originals\file.pdf` | Denial of service | Rejection of `\\` and comparison by identity `(st_dev, st_ino)` with the ancestors | Intact |
</example>

## For the reviewer
At High risk, attack all the rows in the first pass; at Medium, attack the rows the worker's tests do not cover. For each finding, name its class and say whether you tested its siblings.
