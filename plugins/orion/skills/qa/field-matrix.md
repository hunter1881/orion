# Field contract matrix

Build it in step 3 of skill `orion:qa`, one row per input field. The oracle is the plan's data-and-limits table; where the plan is silent, the limit found in the code is a *claim to confirm*, not the truth.

## 1. Collect the limits in every layer
| Layer | Where to look |
|---|---|
| Database | migrations, entity or model configuration, column types and lengths, nullability, unique and check constraints |
| API | request validators, DTO or schema annotations, OpenAPI or schema files, server-side error responses |
| UI | `maxlength`, `required`, `min`, `max`, `pattern`, `type`, input masks, client-side validators |

**Layers that disagree are a finding even if nothing breaks yet** (for example UI 100, API 100, database 50): record it as a defect with the three values.

## 2. Test at the limit in each layer
For a limit `n`, test `n-1`, `n` and `n+1` (3-value boundary analysis) at **each** layer, not only in the UI:
- UI: type or paste the value in the real field.
- API: **bypass the UI** and send the value straight to the endpoint (`curl` or `Invoke-RestMethod`). Validation that exists only in the browser is a defect.
- Database: read the value back through the API or the UI after saving; compare it with what was sent, character by character.

## 3. What must happen past the limit
- A clear rejection with an error message that names the field and the limit.
- **Silent truncation is data loss and a bug**: the save succeeds but the stored value is shorter than what was sent. Always read the saved value back.
- An unhandled error (500, stack trace, blank screen) is a defect.

## 4. Counting traps
- **Emoji, combining accents and surrogate pairs:** one visible character can be 2 UTF-16 code units, several code points, or 4 bytes. Test a value whose visible length is `n` but whose code-unit or byte length is above `n`, and a value of `n` code units that shows fewer characters. Note which unit each layer counts (characters, UTF-16 units, bytes) and flag mismatches between layers.
- **Whitespace:** leading, trailing and inner spaces, tabs, newlines, non-breaking space; check whether they are trimmed and whether the count is taken before or after trimming.
- **Case and normalization:** `e` plus a combining accent versus the single accented letter; uniqueness checks must treat them as the plan says.

## 5. Required, empty and spaces
Test: missing key (API), `null`, empty string, spaces only, and the valid minimum. For each, expect the behaviour in the limits table; if the table is silent, a crash, 5xx or truncation is still a defect; an unclear rule is a question.

## 6. Type and format
Negative numbers, zero, decimals where integers are expected, very large numbers, exponent notation, impossible dates (30 February), the date range edges, wrong time zones, malformed email or phone, text in a number field, a very long digit string.

## 7. Injection characters
`'`, `"`, `<script>` and `<img onerror>`, `%`, `\`, `;`, `--`, `{{ }}`, a leading `=`, `+`, `-` or `@` (spreadsheet formula when exported). Expect the text stored and shown as plain text, never executed, never an error. Use benign probes only (WSTG ids in [heuristics.md](heuristics.md)).

## Template
| Field | Required? | Type and format | Min | Max | DB limit | API limit | UI limit | Layers agree? | n-1 | n | n+1 | UI bypassed (API) | Past the limit: reject / truncate / error | Emoji and spaces | Evidence file | Oracle (AC id or table row) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| name | yes | text | 1 | 50 | 50 | 50 | 100 | **no** | | | | | | | | AC-2, row 3 |

Fill the result cells with pass, fail or not tested; every fail or disagreement becomes a defect report.
