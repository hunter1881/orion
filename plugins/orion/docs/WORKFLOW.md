# How Orion works, end to end

From the moment a person asks for something to the moment the result is delivered.

## 1. The whole flow

```mermaid
flowchart TD
    U([Person asks for a change]) --> S0[Session start<br/>hook injects the short process summary<br/>hook reminds of missing rounds-log rows]
    S0 --> R{Orchestrator sets the risk level<br/>skill orion:risk-levels}
    R -- Low<br/>docs, names, new tests --> L[Orchestrator does it directly<br/>runs the area's tests]
    R -- Medium<br/>behavior change, new code --> P[Plan: split into tasks of ~15 min<br/>threat table if it touches files, paths or input]
    R -- High<br/>existing data, secrets, caches,<br/>concurrency, money, publishing --> P
    R -.-> H[High only: the person is told<br/>before launching, with the trigger]
    H -.-> P
    P --> W[Worker subagent per task<br/>orion:software-engineer<br/>brief gate: needs Risk, Tests and Task lines]
    W --> WT[Worker: tests first, builds,<br/>mutants at Medium, area tests only,<br/>short report with numbers]
    WT --> O1[Orchestrator checks one key number itself<br/>and runs the full fast suite once per batch]
    O1 --> RV[Independent reviewer<br/>orion:architecture-reviewer<br/>Sonnet at Medium, Opus at High<br/>read-only: write gate]
    RV --> V{Verdict}
    V -- Approved --> A[Stage approved]
    V -- Approved with minors --> M[Orchestrator applies the minors<br/>runs the area's tests]
    M --> A
    V -- Rejected<br/>blocking or major --> C[Correction round<br/>skill orion:correction-round]
    C --> RV2[Same reviewer re-checks only the fix]
    RV2 --> V
    L --> D
    A --> LOG[Row in the rounds log<br/>tokens, minutes, verdict]
    LOG --> RU{Changes what the product<br/>shows or sounds, or a new command?}
    RU -- yes --> REAL[Real use: full real output<br/>or one real command run<br/>the person sees it and agrees]
    RU -- no --> D
    REAL --> D([Result delivered to the person<br/>commit and push follow the person's own environment rules])
```

## 2. A correction round, in detail

```mermaid
sequenceDiagram
    participant O as Orchestrator
    participant W as Worker
    participant R as Reviewer
    R->>R: Saves its attack scripts and seals them (hash)
    R-->>O: Findings + seal digest
    O->>O: Snapshot of the delivered code
    O->>W: Findings + snapshot ref + seal digest
    W->>W: Reproduces each finding with the sealed attacks, unchanged
    W->>W: Regression test + fix
    W->>W: red-green: fails on the snapshot for THIS reason, passes now
    W->>W: assert-diff: declares every change to existing tests
    W-->>O: Two tables (fixes, test changes)
    O->>R: Same reviewer, the fix only
    R->>R: Verifies the seal, runs red-green itself
    R-->>O: Verdict
```

## 3. What enforces the process, and what only reminds

```mermaid
flowchart LR
    subgraph Blocks
      G1[split_task_gate<br/>worker brief without a Task line,<br/>worker or reviewer brief without Risk or Tests lines,<br/>or asking for the full suite]
      G2[reviewer_write_gate<br/>reviewer, researcher or QA writing outside its folders]
      G3[heavy_run_gate<br/>test run started outside orion-run]
    end
    subgraph Asks the person
      A1[research_source_gate<br/>web page outside the curated list]
      A2[workflow_gate<br/>workflow that runs the Orion worker]
    end
    subgraph Reminds or measures
      H1[session_start<br/>process summary]
      H2[rounds_reminder<br/>missing rows, unchecked approvals]
      H3[usage_log + orion:process-monitor<br/>was the risk skill used? was there a reviewer?]
      H4[rounds_log<br/>one row per round, context alarm]
      H5[background_check<br/>leftover background processes]
    end
    subgraph Not in Orion, on purpose
      X1[commits and pushes<br/>each environment's own rules]
    end
```

## 4. Who decides what

| Decision | Who |
|---|---|
| Risk level (Low, Medium) | The orchestrator, written in the brief with its trigger |
| Risk level High | The orchestrator, and the person is told before launch |
| Model per role | Skill `orion:subagent-models` (Sonnet by default; Opus for High reviews) |
| Approve a stage | The reviewer's verdict; minors are fixed by the orchestrator |
| Accept something visual or a new command | The person, after the real-use check |
| Spending, publishing, configuration, commits and pushes | The person, under their environment's rules |

## 5. What gets measured

- **Every round:** a row in the rounds log, with tokens, minutes, verdict and findings.
- **Every approval, later on:** the defects found after approval. This is the column that proves the process did not lower quality.
- **Process use:** `orion:process-monitor` flags sessions where a worker ran without the risk skill or without a reviewer, and lists the skills that were never used.
