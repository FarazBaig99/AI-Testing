# BaigNova TestManager — Database Testing: Architecture & Design

Status: working draft v1 · Scope: Quality Engineering → Database Testing · Based on: the 30-point master prompt, the code in `dbtesting/` as of this branch, and three reference books (see §14).

This document is written the way the reference books ask for it: first the problem and the quality goals, then the structural decisions (as *decisions*, not as a feature list), then views, then risks and a phased plan. It also says plainly what exists today and what does not.

---

## 1. Problem and goals

**Problem.** QA engineers testing a government-grade application cannot see what happens *behind* the UI and API: which SQL ran, whether the right rows changed, whether data is clean. They use separate tools (DBeaver, scripts, spreadsheets) and lose the link between a UI action, an API call and a database change.

**Goal.** One place, inside the existing platform, to: connect databases → explore them → run SQL → watch the SQL the application runs → validate data → automate DB tests → correlate UI + API + DB → report and raise defects.

**Non-goals (for now).** Rights/permissions (separate module, decided with the product owner); an external AI API (the team will plug its own model into a defined seam); replacing DBeaver as a general admin tool.

**Stakeholders.** QA engineer (daily user), QA lead (suites, reports), DBA (grants, monitoring account), project admin (connections, environments), security reviewer (audit, redaction), developers (defects, evidence).

## 2. Quality attributes (what the architecture must protect)

Architecture exists to deliver the non-functional requirements; functions are delivered by components. Each attribute below is written as a testable *quality scenario* (source → stimulus → environment → artifact → response → measure).

| # | Attribute | Scenario | Measure |
|---|---|---|---|
| Q1 | **Safety** | A tester runs `DELETE` / `DROP` against a read-only or production connection | Blocked before it reaches the driver; audit row written; 0 statements executed |
| Q2 | **Security / privacy** | Query Manager records SQL that contains personal data | Literals redacted before storage; no credential ever stored in events, logs or screenshots |
| Q3 | **Honesty (correctness of evidence)** | UI action and SQL are linked only by time | Link labelled *probable*; "guaranteed" only with a propagated correlation id |
| Q4 | **Extensibility** | A new database type (e.g. MongoDB) or a new test kind is added | No change to existing modules; new adapter/plugin only; existing tests stay green |
| Q5 | **Modifiability** | The team swaps the rule-based Brain for its own AI model | Change confined to one provider class behind one interface |
| Q6 | **Reliability** | One of N watched databases is unreachable or lacks a grant | The others keep being watched; user sees a short message plus the exact fix |
| Q7 | **Performance** | Query Manager polls the database during a test run | Poll ≤ 1/s per DB, read-only, excluded from its own capture; no measurable load on the app under test |
| Q8 | **Testability** | Any service function | Callable without a browser or a real DB (fakes/mocks); suite runs in < 2 min |
| Q9 | **Usability** | A tester who has never seen the module | Finds Connect → Run SQL → See result without instructions; errors say what to do next |
| Q10 | **Maintainability** | A new developer reads the module | Each file has one responsibility; layer rules (§4) are checkable |
| Q11 | **Backward compatibility** | New work ships | Existing API Testing / Workflow / Project tests keep passing (hard gate) |

Trade-offs we accept knowingly: Q3 (honesty) costs some "wow" in demos; Q1 (safety) costs some flexibility (opt-in write access); Q7 means aggregated stats for some DBs instead of true statement capture.

## 3. Context

```mermaid
flowchart LR
  QA[QA engineer] --> BN[BaigNova TestManager\nDatabase Testing]
  DBA[DBA] -. grants / monitoring user .-> DB
  BN -->|SQL, catalog reads, V$/pg_stat/perf_schema| DB[(Oracle · MySQL/MariaDB · PostgreSQL · SQL Server · SQLite · …)]
  BN -->|drives & observes| APP[Application under test\n(Chrome via Playwright)]
  APP --> DB
  BN <--> API[API Testing module\nvariables · workflows]
  BN --> DEF[Defect Management / Reports]
  BN -. future seam .-> AI[Team's own AI model]
```

The Query Manager's insight: the application talks to the database *independently of us*. We never sit in that path. We observe it from two sides — the browser (UI actions, network calls) and the database's own statistics — and join them by time. That is why Q3 matters.

## 4. Architectural style and key decisions

Following the books, architecture is a set of decisions. The nine questions from Sommerville §6.1, answered for this module:

1. **Generic application architecture?** Transaction-processing / information system (database-centred, interactive). Reference: layered information-system model.
2. **Distribution?** Single Django deployment (client–server, browser = thin client). Background workers = threads today; a task queue is a later, isolated change (§12 D-7).
3. **Patterns used.** *Layered* (overall), *MVC/MVT* (Django web tier), *Repository* (project DB holds all state; components talk through it), *Broker/Adapter* (one adapter interface per database engine), *Pipe-and-filter* (a test run is a pipeline), *Process-control/sensor* (Query Manager pollers are sensors feeding an event stream). Each pattern is used where its documented strengths match a requirement, not by default.
4. **Fundamental structuring approach.** Vertical feature slices on a shared platform of cross-cutting services (policy, audit, secrets, redaction).
5. **Decomposition.** §5.
6. **Control strategy.** Request-driven for UI actions; time-driven (scheduler) for Data Quality; event-driven loop for Query Manager sessions.
7. **Best organisation for the NFRs.** Security → inner layers hold the dangerous capability (driver access) behind a single *policy gate*. Performance → hot paths (pollers, executor) kept in few coarse components. Maintainability → small single-purpose modules, producers separated from consumers.
8. **How evaluated.** Scenario-based review (ATAM-style) against Q1–Q11 at each phase boundary; see §11.
9. **Documented how.** This file (conceptual + 4+1 views), plus short ADR entries (§12) and tests as executable documentation.

### Layer rules (checkable)

```
 L5  Presentation      templates/dbtesting/*.html (+ JS)            talks only to L4 JSON endpoints
 L4  Controllers       views.py, views_studio.py, views_quality.py,  parse input, call ONE service, return JSON
                       views_qm.py, urls.py                           (no SQL, no driver calls)
 L3  Services          studio.py, dq.py, brain.py, qm_session.py,    business rules, orchestration
                       qm_analysis.py, (future) testing engine
 L2  Platform          guard.py (policy), (future) audit, secrets,   cross-cutting; called by L3 only
                       redaction, correlation
 L1  Adapters          connect.py, executor.py, schema.py,           the ONLY layer that imports DB drivers
                       explorer.py, qm_adapters.py, specs.py          or Playwright
 L0  Persistence       models.py (+ migrations)                       Django ORM
```

Rules: a layer calls downward only; **only L1 imports a database driver**; **only L2/L1 may see a decrypted credential**; every SQL execution path passes the policy gate (Q1).

## 5. Component decomposition (target)

```mermaid
flowchart TB
  subgraph A[A · Connection & Discovery]
    C1[Connections & environments]:::done
    C2[Explorer & schema snapshots]:::part
  end
  subgraph B[B · Query]
    B1[Studio / SQL editor]:::done
    B2[Query Manager & Live Monitor]:::part
    B3[Performance analyzer]:::part
  end
  subgraph C[C · Test engine]
    T0[Test case · suite · assertion library · runner]:::todo
    T1[Plugins: schema · integrity · CRUD · SP · trigger/tx · business rules]:::todo
  end
  subgraph D[D · Integration]
    I1[API→DB validation · UI→DB correlation]:::todo
    I2[Migration & reconciliation]:::todo
    I3[Data quality]:::part
  end
  subgraph E[E · Advanced]
    E1[DB performance · DB security]:::todo
    E2[Test data management]:::todo
  end
  subgraph F[F · Intelligence & Reporting]
    F1[Brain — rule-based, AI seam]:::part
    F2[Reports · defects · observability]:::todo
  end
  subgraph X[Platform — cross-cutting]
    X1[Policy gate]:::part
    X2[Audit log]:::todo
    X3[Secret store]:::todo
    X4[Redaction]:::part
    X5[Correlation ids]:::todo
  end
  A --> X
  B --> X
  C --> X
  D --> X
  C --> B
  D --> C
  F --> C
  classDef done fill:#d4f4dd,stroke:#2a8
  classDef part fill:#fff3c4,stroke:#c90
  classDef todo fill:#eee,stroke:#999
```

Green = built and tested · Yellow = partly built · Grey = not built.

**Why a test *engine* before more test *screens*.** Items 8–12, 15, 16, 18, 20 of the master prompt are all "run something, assert something, keep evidence". Building each as its own screen would duplicate setup, assertion, evidence and reporting eleven times (violates *do not repeat functionality*). They become **plugins on one engine**.

### 5.1 Test engine (the missing centre)

Pipe-and-filter, each stage independent and replaceable:

```
 TestCase ──► [Resolve vars/env] ─► [Policy gate] ─► [Setup/Preconditions] ─► [Execute]
          ─► [Assert (library)] ─► [Evidence capture] ─► [Teardown] ─► Result ─► [Report/Defect]
```

- **TestCase**: name, connection, kind (plugin), parameters (JSON), expected, tags.
- **Assertion library** (one place): row-count, value, exists/not-exists, null, duplicate, referential, procedure result, rows-affected, query-executed / not-executed / table-accessed / no-slow / no-duplicate (the `assert*` set in the prompt).
- **Plugins** declare: input schema (drives the form), `run(context) → Result`, and which policy level they need. Adding a test kind = adding one plugin.
- **Suite** = ordered/dependent TestCases + schedule + retry policy. Reuses the scheduler already used by Data Quality.
- **Evidence** = SQL (redacted), rows sample, timing, correlation id; stored with the run.

Existing `DqRule` and `DbStep` become the first two plugin kinds (migration is additive; nothing removed).

### 5.2 Query Manager (existing, to harden)

Sensors per engine (`qm_adapters.py`): Oracle `V$SQL` (aggregated → *delta*), PostgreSQL `pg_stat_statements` else `pg_stat_activity` (*delta* / *sample*), MySQL/MariaDB `performance_schema` (*individual*), SQL Server `dm_exec_query_stats` (*delta*). Every event carries its **precision** (`individual | delta | sample`) so aggregated stats are never presented as live statements. The session runner owns one browser driver and one poller per watched database ("All databases" = one poller each); a failing poller degrades, not kills, the session (Q6).

Planned: propagate a correlation header from the browser to the app so UI → API → SQL links can be marked *guaranteed* when the app echoes it into the DB session (e.g. Oracle `CLIENT_IDENTIFIER`, Postgres `application_name`); otherwise stay *probable*.

### 5.3 Adapter contract

One interface, N engines. Adding MongoDB/Redis = new adapter implementing the same contract; callers don't change (Q4).

```
Adapter: test_connection() · open(readonly) · run(sql, params, limits) · catalog(kind)
         · stats_poller() · explain(sql) · capabilities()   # capabilities tells the UI what to hide
```

Today these are spread over `connect.py`, `executor.py`, `explorer.py`, `qm_adapters.py`, keyed by `db_type`. Phase 2 of the plan consolidates them behind this contract **without changing behaviour**.

## 6. Data model

Existing entities are kept. New ones are added; none is renamed.

```mermaid
erDiagram
  PROJECT ||--o{ DB_CONNECTION : has
  DB_CONNECTION ||--o{ DB_STEP : runs
  DB_CONNECTION ||--o{ DQ_RULE : checks
  DQ_RULE ||--o{ DQ_RUN : history
  DB_CONNECTION ||--o{ DB_TABLE_KNOWLEDGE : learned
  PROJECT ||--o{ QM_SESSION : records
  QM_SESSION ||--o{ QM_EVENT : contains
  DB_CONNECTION |o--o{ QM_SESSION : watched_by
  DB_CONNECTION ||--o{ SCHEMA_SNAPSHOT : captured
  PROJECT ||--o{ TEST_CASE : owns
  TEST_SUITE ||--o{ TEST_CASE : orders
  TEST_CASE ||--o{ TEST_EXECUTION : yields
  TEST_EXECUTION ||--o{ EVIDENCE : keeps
  TEST_EXECUTION }o--o| DEFECT : links
  DB_CONNECTION ||--o{ AUDIT_LOG : audited
  PROJECT ||--o{ TEST_DATASET : holds
```

Built: `DbConnection, DbStep, DqRule, DqRun, DbTableKnowledge, QmSession, QmEvent`. New (planned): `SchemaSnapshot, TestCase, TestSuite, TestExecution, Evidence, TestDataset, AuditLog, ConnectionVersion`. Every project-owned row carries `project`; environment-specific rows reference the platform's environment entity (no second environment system).

## 7. The four views (4+1)

**Logical** — §5 diagram: connections, explorer, query, monitor, test engine, plugins, intelligence, platform services.

**Process** — (a) *request/response*: browser → view → service → adapter → DB; (b) *scheduler thread*: due DQ rules/suites → engine → results; (c) *session thread*: one per Query Manager session = browser driver loop + pollers + buffered event flush; (d) all threads started from `AppConfig.ready` under `runserver` only; stopping is cooperative (`stop_flag`), orphans are reconciled on read.

**Development** — Django app `dbtesting` (layers in §4). Target split when it outgrows one app: `dbtesting.core` (adapters, policy), `dbtesting.monitor`, `dbtesting.engine`, `dbtesting.plugins.*`. Shared code reused from other apps (not copied): project variables from `apitesting.scripting`.

**Physical** — one Django server + project DB; databases under test reachable from the server (not from the browser); Playwright drives Chrome/Edge **on the server machine**. Implication: Query Manager is a local/intranet feature unless a remote browser worker is added (D-8).

**Scenarios (+1)** — see §8.

## 8. Key scenarios (validate every design change against these)

1. **Connect & Test** an Oracle service-name connection, read-only → saved, schema cached.
2. **Run SQL** with `{{variable}}`, read-only guard rejects `DELETE`; write-enabled connection executes and commits; result grid shows rows; step saved.
3. **Watch a UI flow** ("Create GHA"): start session on *All databases*, tester logs in, creates a record → timeline shows UI action → API → `INSERT …` (precision shown, link *probable*), N+1 and slow-query findings.
4. **Missing grant**: poller cannot read `V$SQL` → short message + copyable `GRANT SELECT ON SYS.V_$SQL TO <user>;`; other databases keep running.
5. **Schema regression**: snapshot QA vs SIT → breaking changes listed (planned).
6. **Suite in CI**: scheduled suite runs; failed assertion opens/links one defect, no duplicates (planned).
7. **Data quality**: daily rule fails → alert, history, Brain explanation.

## 9. Cross-cutting design (the part that makes it "enterprise")

| Concern | Design | Status |
|---|---|---|
| **Policy gate** | One function decides *may this SQL run on this connection now?* from: connection access mode, environment class (prod = read-only default), statement class (parsed with `sqlparse`), approval flag. Every executor path calls it. | Read-only guard built; env/approval rules planned |
| **Audit** | Append-only `AuditLog` (who, what, which connection, statement hash + redacted text, outcome). Written by the gate, not by callers. | Planned |
| **Secrets** | Passwords encrypted at rest (needs the `cryptography` package → **ask first**); decrypted only inside L1; never in logs, events, screenshots, JSON responses. | Plain storage today — known gap |
| **Redaction** | Literals → `?` before storage in Query Manager (built); result-grid masking by column rule (planned). | Partly built |
| **Correlation** | `test_run_id` + `trace_id` generated per run, passed to browser/API/DB session tags. | Planned |
| **Errors** | Typed exceptions per layer; controllers convert to short user messages with a *next action* (e.g. the grant). | Started |
| **Config** | Per-connection `options` JSON, per-DB specs drive the form (no hard-coded fields in templates). | Built |
| **Naming** | `qm_*` monitor, `dq_*` quality, `views_*` controllers, `*_adapters` engines. | Built |

**Misuse cases** (Sommerville's four threat classes): *Interception* — someone reads credentials or PII from stored SQL/results → encryption + redaction. *Interruption* — a heavy query or poller loop degrades a QA database → timeouts, row limits, 1/s polling, read-only monitor user. *Modification* — an accidental or injected `UPDATE/DELETE` → policy gate + access mode + confirmation for risky statements. *Fabrication* — fake "evidence" → evidence is generated only from real executions; demo data is labelled.

## 10. Testing strategy (the three levels from the book)

- **Unit** — pure functions: `guard`, `redact`, `classify`, `describe_failure`, `fill` (variables), `brain` statistics. Equivalence partitions + boundary values (empty SQL, comment-only SQL, multi-statement, CTE-wrapped write, very long SQL, unicode).
- **Component** — adapters and services against fakes (`FakePoller`, `FakeDriver`) and a real SQLite file; interface tests for each adapter contract (same assertions run for every engine).
- **System** — Django test client through the real URL → view → service path (`QmViewTests`, `QualityViewTests`); browser smoke checks for screens.
- **Not yet covered** — real Oracle/MySQL/PostgreSQL/SQL Server pollers and a real Playwright session: requires a live DB with grants. These are tracked as **integration checks to run by hand** until a throw-away test database exists (D-9).
- Gate: `manage.py check` + full suite green before any phase is called done.

## 11. Reviews and evolution

Review the architecture at each phase boundary using scenarios Q1–Q11 (ATAM-style): for each scenario ask *does the current design meet the measure, what is the risk, what is the trade-off*. Keep a short change log of decisions in §12. Build the *baseline* first, refine in iterations (iterative & incremental), avoid large up-front design where requirements are unclear (e.g. reports).

## 12. Decision log (ADRs, short)

| ID | Decision | Why | Status |
|---|---|---|---|
| D-1 | Stay inside the Django monolith, app `dbtesting` | Reuse auth, projects, variables, menu; lowest risk to existing modules | Accepted |
| D-2 | Native drivers only for Oracle, MySQL/MariaDB, PostgreSQL, SQL Server, SQLite; others listed but "driver pending" | Honest about what works | Accepted |
| D-3 | Read-only is a *per-connection setting*, writes allowed when set; always read-only for Data Quality | User requirement: Studio must read and write | Accepted |
| D-4 | Query Manager shows `precision` on every event; time-based links are *probable* | Prompt §6/§14; avoids false claims | Accepted |
| D-5 | No AI API; rule-based Brain behind a seam (`suggestions`, `explain_run`) | Team will plug its own model | Accepted |
| D-6 | Rights/permissions are a separate module | Product decision | Accepted |
| D-7 | Background work stays in threads until Suites need concurrency/retries; then evaluate a task queue | Don't add infra before need | Open |
| D-8 | Playwright runs on the server machine | Simplest; limits Query Manager to local/intranet use | Open |
| D-9 | Need a disposable real test DB per engine for integration tests | Only way to verify pollers | Open |
| D-10 | Encrypt stored credentials (`cryptography`) | Q2; needs dependency approval | **Needs approval** |
| D-11 | SQL parsing for cross-database "All databases" joins via `sqlglot` | Better table/op extraction than regex | **Needs approval** |
| D-12 | Introduce the Test Engine before building individual test screens | Avoid 11 duplicate implementations | Proposed |

## 13. Phase plan with exit criteria

Project-management guidance used here: define scope up front, phase the launch, prove the riskiest assumption with a pilot, and keep a written charter of what is *out* of each phase.

| Phase | Content | Exit criteria |
|---|---|---|
| **0 — Verify what exists** | Run Query Manager on a real DB with the grant; fix what breaks; short pilot with 2 testers | Scenario 3 & 4 pass on a real Oracle; findings logged |
| **1 — Foundation hardening** | Adapter contract consolidation; policy gate with environment rules; audit log; export CSV/JSON; query tabs; explain plan | Scenarios 1–2 + Q1 test (blocked statement is audited); all old tests green |
| **2 — Engine + first plugins** | TestCase/Suite/Runner, assertion library, plugins: schema, integrity, CRUD; migrate DQ rules to a plugin | A suite runs on schedule, shows evidence, idempotent re-run |
| **3 — Integration** | API→DB validation (database step node in workflows, save value to variable, report evidence), correlation ids | Scenario 3 shows *guaranteed* link where the app propagates the id |
| **4 — Advanced** | Stored procedures/triggers/transactions plugins; migration/reconciliation; performance; security; test data mgmt | Each plugin has unit + component tests and a documented permission requirement |
| **5 — Reports & intelligence** | Reports, defect linking (no duplicates), monitoring; own AI model behind the seam | Reports built only from real data; AI output never auto-executed |

**Risk register (top).** (1) Pollers unverified on real engines → Phase 0. (2) Plain-text credentials → D-10. (3) Scope explosion from the 30-point prompt → engine-first, plugin-per-kind, charter per phase. (4) DBA grants not available → monitoring-user guidance and a clear in-product message (done). (5) Playwright/browser fragility on locked-down machines → clear error, headed fallback.

## 14. Honest status — what exists vs this design

Built and tested (64 tests in `dbtesting`): connections (5 native drivers + form specs for 22 types), explorer (12 categories), Studio (editor, variables, results, steps, checks), read-only guard, Data Quality rules/schedule/history, rule-based Brain, Query Manager core (adapters, session runner, analysis, timeline, All-databases, short grant message with copy), project integration (menu, workspace).

Not built: test engine and every plugin (§5.1), environment linkage, SSH/SSL/pooling/retry/health, credential encryption, audit log, schema snapshots/compare/ER, export, multi-tab editor, explain plan, API→DB node, correlation ids, test data management, reports/defect linking, observability, AI beyond rule-based, MongoDB/Redis.

Verified only with mocks: all four database pollers and the Playwright driver (no live run yet).

## 15. Sources used

1. *Software Architecture and Design* (Tutorials Point) — read in full: architectural styles (layered, MVC, repository, blackboard, pipe-and-filter, client-server, n-tier, broker, SOA, component-based), quality attributes and scenarios, design principles, 4+1 view model, architecture review methods.
2. *Software Engineering, 9th ed.* (Sommerville) — read in depth: ch. 6 (architectural design decisions, views, patterns, application architectures), ch. 8 §8.1 (unit/component testing, partitions, boundary values), ch. 14 §14.1 (security risk management, misuse cases, life-cycle risk). Contents of the remaining chapters (requirements, dependability, reuse, quality and configuration management) reviewed at heading level only.
3. *The Complete Software Project Manager* (Murray) — table of contents and chapters 1–6 outline reviewed (agile vs waterfall, phased launches and pilots, roles, discovery, charter); not read in depth.
