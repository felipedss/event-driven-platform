# Implementation Plan: Agentic Routing for AI Saga Analysis

**Implements:** [ADR-0019 — Agentic Routing for AI-Assisted Saga Analysis](../adr/0019-ai-saga-analysis-agentic-routing.md)

**Builds on:** [ADR-0018 implementation plan](0018-ai-saga-analyzer-implementation-plan.md) (Phase 2, the Prompt Chaining MVP, is implemented)

**Target service:** `event-driven-saga-orchestrator`

**Status:** Implemented and verified. Steps 1–5 are in `event-driven-saga-orchestrator`; Step 6 (manual test plan and mock server) is in `event-driven-simulator`. All automated tests pass with the Spring context loading, and every route was verified end-to-end against the mock provider. A real-provider run has not been done. The "Changes during implementation" and "Verification results" sections at the end record deviations and evidence.

---

## Scope

Add one deterministic routing step and exactly one specialized LLM analysis after a successful Failure Classification, inside the existing `SagaAnalysisPromptChain`:

```text
Execution Analysis (LLM) → Failure Classification (LLM) → SagaAnalysisRouter (Java) → one of
  InventoryAnalysisStage | PaymentAnalysisStage | CompensationAnalysisStage | GeneralAnalysisStage
```

**Unchanged:** `SagaAnalyzerService`, `AiSagaAnalyzerController`, the endpoint, `AiWorkflow`, `WorkflowResult`, `StageResult`, `StageTelemetry`, `AiModelClient`, `OpenAiModelClient`, `DataCompleteness`, `application.yaml` and `pom.xml`.

**Out of scope (per the ADR):** Tool Use, Reflection, Parallelization, LLM routing, a sibling `AiWorkflow`, a rename of `SagaAnalysisPromptChain`, remediation, and any new data source.

---

## Code facts that refine the ADR

Reading the current code turned up five points where the ADR's wording does not match the code exactly. The plan follows the code. None of them changes the decision.

1. **There is no workflow-level `catch (Exception)` guard.** The ADR says a router bug is "caught by the workflow's existing `catch (Exception)` guard". In fact, `SagaAnalysisPromptChain` only has per-stage guards (`runExecutionAnalysis`, `runFailureClassification`). The plan adds one explicit guard around the routing call and one around the specialized-stage call (Step 4).
2. **The routing log line needs `analysisId`, but `route(RoutingInput)` does not receive it.** The router stays a pure function with no `analysisId` parameter. The chain writes the routing log line right after calling it.
3. **`SagaSnapshot.status()` is a `String`.** `RoutingInput.sagaStatus` is a `SagaStatus`. The plan adds a static factory, `RoutingInput.of(String status, FailureClassificationOutput)`, that parses the status and maps an unrecognized value to `null`, the same leniency as `FailureClassificationStage.parseStatus`.
4. **Package cycle.** Under `ai/workflow/routing/`, the specialized stages implement `promptchain.stage.PromptChainStage` and use `StageResult`, `FailureCategory` and so on, while `promptchain.SagaAnalysisPromptChain` depends on `routing`. This creates a package-level cycle (`promptchain` ↔ `routing`). Java and the build allow it. It is accepted because the ADR places routing there on purpose, and moving the shared stage types to a neutral package is a separate refactor with no behavior change.
5. **The manual test assets were not on `main`** (resolved in Step 6: the two files were brought onto `main` from that branch). `test-plan/0018-ai-saga-analyzer-test-plan.md` and `mock_openai_server.py` exist only on the `feat/ai-saga-analyzer-test-plan` branch of `event-driven-simulator`. Step 6 depends on merging that branch first. The current mock also has two problems that matter for routing:
   - Its Stage 2 regex looks for `Execution Analysis current state:`, but the real prompt says `Saga status (deterministic ground truth):`. Every assessment therefore comes back `UNKNOWN`.
   - It always returns category `UNKNOWN`.

   With either problem left in place, every routed analysis would go to GENERAL.

Two older documents are superseded on one point. The ADR-0018 plan and the `SagaAnalysisPromptChain` Javadoc both say routing would be a *sibling* `AiWorkflow`. ADR-0019 rejects that. The Javadoc is updated in Step 4. The ADR-0018 plan is left as a historical record.

---

## Package structure (new and changed files only)

```text
ai/workflow/
  promptchain/
    SagaAnalysisPromptChain.java          CHANGED  route + specialized stage after classification
    SagaAnalysisResult.java               CHANGED  + routing, + specializedAnalysis
    stage/StageName.java                  CHANGED  + 4 values
  routing/                                NEW
    AnalysisRoute.java
    RoutingRule.java
    RoutingInput.java                     (with static factory `of`)
    RoutingDecision.java
    SagaAnalysisRouter.java
    analysis/                             NEW
      EvidenceField.java
      SpecializedAnalysisInput.java
      SpecializedAnalysisOutput.java      (with JSON_SCHEMA)
      SpecializedAnalysisSupport.java     package-private helper: shared run flow, rendering, validation (Step 2.3)
      InventoryAnalysisStage.java
      PaymentAnalysisStage.java
      CompensationAnalysisStage.java
      GeneralAnalysisStage.java
ai/controller/dto/
  SagaAnalysisResponse.java               CHANGED  + routing, + specializedAnalysis
```

Tests mirror this layout under `src/test/java`. The four stage tests share an abstract base, `SpecializedAnalysisStageTestBase` (Step 2.5).

---

## Step 1 — Router (pure Java, no Spring wiring beyond `@Component`)

### 1.1 Types

Exactly as in the ADR (`AnalysisRoute`, `RoutingRule`, `RoutingInput`, `RoutingDecision`), with these additions:

- `RoutingInput.of(String sagaStatus, FailureClassificationOutput classification)` parses the status (`SagaStatus.valueOf(trim)`, `null` on null or unknown) and copies `category`, `executionAssessment` and `confidence`.
- `RoutingDecision.notes` is never `null`. Use `List.of()` when there is nothing to note.

### 1.2 `SagaAnalysisRouter`

`@Component`, no fields, no constructor parameters, one method `RoutingDecision route(RoutingInput input)`. No logging here; the chain logs (fact 2).

The rules are evaluated in order. Each rule matches only explicit enum values, so new enum values fall through to R6.

| Rule | Condition | Route |
|---|---|---|
| R1 `STATUS_COMPENSATION` | status ∈ {`PAYMENT_FAILED`, `COMPENSATING`} | COMPENSATION |
| R2 `STATUS_INVENTORY_FAILED` | status == `INVENTORY_FAILED` | INVENTORY |
| — | status == `CANCELLED` and assessment == `UNKNOWN` | skip R3–R5, go to R6 |
| R3 `CATEGORY_COMPENSATION_FAILURE` | `CANCELLED` + `COMPENSATION_FAILURE` | COMPENSATION |
| R4 `CATEGORY_INVENTORY_FAILURE` | `CANCELLED` + `INVENTORY_FAILURE` | INVENTORY |
| R5 `CATEGORY_PAYMENT_FAILURE` | `CANCELLED` + `PAYMENT_PROVIDER_FAILURE` | PAYMENT |
| R6 `FALLBACK_GENERAL` | everything else | GENERAL |

`confidence` is never read inside `route`.

**Notes.** The ADR describes notes only by example. To keep them testable, this plan fixes the rules below:

| When | Note text (pattern) |
|---|---|
| R1 and category == `INVENTORY_FAILURE` | `category INVENTORY_FAILURE disagrees with status <status>` |
| R2 and category ∈ {`PAYMENT_PROVIDER_FAILURE`, `COMPENSATION_FAILURE`} | `category <category> disagrees with status INVENTORY_FAILED` |
| R1/R2 and assessment == `UNKNOWN` | `executionAssessment UNKNOWN ignored; route decided by status <status>` |
| R6, status `null` | `saga status unrecognized` |
| R6, `CANCELLED` + assessment `UNKNOWN` | `executionAssessment UNKNOWN; category not used for routing` |
| R6, `CANCELLED` + another category | `category <category> has no specialized route` |
| R6, any other status | `status <status> has no specialized route` |

Under these rules, R1 treats `PAYMENT_PROVIDER_FAILURE` and `COMPENSATION_FAILURE` as consistent, and R1/R2 treat `TIMEOUT`, `TRANSIENT_INFRASTRUCTURE_FAILURE`, `INVALID_STATE` and `UNKNOWN` as neutral. Every R6 decision carries exactly one note explaining why, which the General stage needs ("state why").

### 1.3 `SagaAnalysisRouterTest` (no mocks, no Spring)

- `@ParameterizedTest` `@CsvSource` with one row per table row above: status, category, assessment → expected route, rule.
- Status beats category: `INVENTORY_FAILED` + `PAYMENT_PROVIDER_FAILURE` → INVENTORY/R2, plus the disagreement note. `COMPENSATING` + `INVENTORY_FAILURE` → COMPENSATION/R1, plus the note.
- `CANCELLED` + `PAYMENT_PROVIDER_FAILURE` + `UNKNOWN` assessment → GENERAL/R6.
- `CANCELLED` + `TIMEOUT` → GENERAL (TIMEOUT has no route).
- `null` status → GENERAL with the "unrecognized" note. `RoutingInput.of("SOME_FUTURE_STATUS", …)` gives a `null` status.
- Confidence independence: for the R5 input, the decisions at `0.0` and `1.0` are `equals`.
- Totality: a nested loop over `SagaStatus.values()` + `null` × `FailureCategory.values()` × `ExecutionAssessment.values()` (11 × 7 × 5 = 385 cases) asserts that the decision, route, rule and notes are non-null and that every R6 decision has exactly one note.
- Purity: `SagaAnalysisRouter.class.getDeclaredConstructors()` contains only a zero-argument constructor, and `getDeclaredFields()` contains no non-static fields.

**Commit:** "Add deterministic SagaAnalysisRouter for ADR-0019"

---

## Step 2 — Specialized analysis types and stages

### 2.1 Types

- `EvidenceField`: the 10 values from the ADR.
- `SpecializedAnalysisInput`: as in the ADR.
- `SpecializedAnalysisOutput`: as in the ADR, plus:

  ```java
  public static final Map<String, Object> JSON_SCHEMA =
      object(
          properties(
              "summary", string(),
              "evidenceUsed", arrayOf(stringEnum(enumNames(EvidenceField.values()))),
              "hypotheses", arrayOf(string()),
              "unverifiableAspects", arrayOf(string()),
              "manualChecks", arrayOf(string()),
              "confidence", number()),
          List.of("summary", "evidenceUsed", "hypotheses",
                  "unverifiableAspects", "manualChecks", "confidence"));
  ```

  The schema allows every `EvidenceField`. Narrowing to a route's own set is a Java validation, not a per-route schema, so all four stages share one schema.

- `StageName`: add `INVENTORY_ANALYSIS`, `PAYMENT_ANALYSIS`, `COMPENSATION_ANALYSIS` and `GENERAL_ANALYSIS`.

### 2.2 Evidence sets (one `static final Set<EvidenceField> PROVIDED_EVIDENCE` per stage)

| Stage | `PROVIDED_EVIDENCE` |
|---|---|
| Inventory | `SAGA_STATUS, REACHED_PHASES, CANCELLATION_REASON, PRODUCT_ID, QUANTITY, FAILURE_CATEGORY, EXECUTION_ASSESSMENT` |
| Payment | `SAGA_STATUS, REACHED_PHASES, CANCELLATION_REASON, FAILURE_CATEGORY, EXECUTION_ASSESSMENT` |
| Compensation | `SAGA_STATUS, REACHED_PHASES, CANCELLATION_REASON, PRODUCT_ID, QUANTITY, UPDATED_AT, FAILURE_CATEGORY, EXECUTION_ASSESSMENT` |
| General | `EnumSet.allOf(EvidenceField.class)` |

### 2.3 `SpecializedAnalysisSupport` (package-private, `final`, static methods only)

With four new stages there would be six copies of `classifyProviderFailure` and `telemetryFrom`. That is the threshold the ADR names for a package-private helper. The helper is used **only by the four new stages**. `ExecutionAnalysisStage` and `FailureClassificationStage` are not touched; moving them to the helper would be a separate refactor.

- `StageStatus classifyProviderFailure(AiModelException)` and `StageTelemetry telemetryFrom(AiModelResponse<?>)`: copied as they are.
- `String renderEvidence(Set<EvidenceField> provided, SpecializedAnalysisInput input)` returns one line per provided field, in enum declaration order, labeled with the **enum name**:

  ```text
  SAGA_STATUS: CANCELLED
  REACHED_PHASES: [STARTED, INVENTORY_PENDING, CANCELLED]
  CANCELLATION_REASON: Insufficient stock
  ...
  ```

  The label is the exact token the model must cite in `evidenceUsed`. This makes the citation check unambiguous, makes "prompt contains only this route's fields" a simple `doesNotContain("PRODUCT_ID:")` assertion, and lets the mock server echo back exactly what it received. `CANCELLATION_REASON` renders `none` when null, as the existing stages do.
- `String renderContext(SpecializedAnalysisInput input)` returns the routing rule and notes and the `DataCompleteness.limitations` from Execution Analysis ("Known data limitations: …"). These are context, not citable evidence. They are added to every specialized prompt.
- `String validate(Set<EvidenceField> provided, SpecializedAnalysisOutput output)` returns a violation message or `null`:
  - `summary` null or blank;
  - `confidence` outside `[0.0, 1.0]`;
  - `evidenceUsed` null or empty;
  - `evidenceUsed` contains a field not in `provided` (the message names the field);
  - `unverifiableAspects` null or empty;
  - `hypotheses` or `manualChecks` null (empty is allowed).

- `static StageResult<SpecializedAnalysisOutput> run(AiModelClient, StageName, String systemPrompt, Set<EvidenceField> provided, SpecializedAnalysisInput, UUID analysisId)`: the whole call, validate and log flow below, shared by all four stages.
- `static final String COMMON_RULES`: the rules every system prompt ends with (citation, `unverifiableAspects`, hypotheses, read-only `manualChecks`, no remediation wording).

### 2.4 The four stages

Each one is a `@Component` with `@RequiredArgsConstructor`, a single `AiModelClient` dependency, and `implements PromptChainStage<SpecializedAnalysisInput, SpecializedAnalysisOutput>`. A stage holds only its `PROVIDED_EVIDENCE`, its `SYSTEM_PROMPT` (route-specific text + `COMMON_RULES`) and a one-line `execute` that delegates to `SpecializedAnalysisSupport.run`. The shared flow mirrors `FailureClassificationStage.execute`:

1. call `aiModelClient.generate(new AiRequest(SYSTEM_PROMPT, userPrompt, SpecializedAnalysisOutput.JSON_SCHEMA), SpecializedAnalysisOutput.class)`;
2. map `AiModelException` to `TIMEOUT`/`PROVIDER_ERROR`, and any other `Exception` to `UNEXPECTED_ERROR`, never throwing;
3. validate against `PROVIDED_EVIDENCE` and return `VALIDATION_FAILED` with telemetry on a violation;
4. on success, log `[{analysisId}] <STAGE_NAME> succeeded, sagaId={}, model={}, latencyMs={}`. The new stages include `sagaId` (ADR Observability). Adding `sagaId` to the two existing stages' log lines is a separate small change, not part of this plan.

User prompt = `renderEvidence(PROVIDED_EVIDENCE, input)` + `renderContext(input)`. Nothing else from the input reaches the model. Each system prompt's first line names the route (`Inventory Analysis.`, `Payment Analysis.`, …), which the mock server uses in Step 6.

The system prompts are distinct per route. Each one contains:

- the route's responsibility (ADR table "Per-route responsibility and evidence");
- that route's **must not claim** list, written out;
- "Cite in `evidenceUsed` only the field labels given to you."
- "`unverifiableAspects` must list what cannot be confirmed from the data given. With only a current-status snapshot, there is always at least one."
- "Frame causes as hypotheses. `manualChecks` are read-only investigations for a human. Never recommend retrying, compensating, forcing a status or any other action on the system."
- Compensation only: "For `CANCELLED`, release success and release failure cannot be told apart from persisted data. Say so. Do not infer a stuck saga from elapsed time."
- Payment only: "Compensation was expected to follow. Its outcome is not persisted."
- General only: "Explain why no specialized route applied, using the routing rule and notes."

### 2.5 Tests: one class per stage, plus `SpecializedAnalysisSupportTest`

The common checks live in an abstract `SpecializedAnalysisStageTestBase` (`@ExtendWith(MockitoExtension.class)`, `@Mock AiModelClient`). Each of the four stage test classes only supplies its stage, its `StageName` and its `PROVIDED_EVIDENCE`, and inherits 9 tests. For each stage:

- success → `SUCCESS` with the output and telemetry;
- `evidenceUsed` cites a field outside that stage's set (the first `EvidenceField` not in `PROVIDED_EVIDENCE`) → `VALIDATION_FAILED`, with the field named in the message. General has no such field, so the test is a no-op for it;
- empty `evidenceUsed` → `VALIDATION_FAILED`;
- empty `unverifiableAspects` → `VALIDATION_FAILED`;
- confidence `1.5` → `VALIDATION_FAILED`;
- `AiModelException` wrapping `SocketTimeoutException` → `TIMEOUT`, plain `AiModelException` → `PROVIDER_ERROR`, `RuntimeException` → `UNEXPECTED_ERROR`, with nothing thrown in any case;
- capture the `AiRequest`: the user prompt contains `<FIELD>:` for every provided field and does not contain it for any other field; the schema is `SpecializedAnalysisOutput.JSON_SCHEMA`.

`SpecializedAnalysisSupportTest` covers `renderEvidence` ordering and `none` for a null reason, plus each `validate` branch once. The per-stage tests then only need to prove the wiring.

**Commits:** "Add specialized analysis model and support helper", then one commit per stage or a single "Add four specialized analysis stages". The order inside this step is not important.

---

## Step 3 — Result and response models

- `SagaAnalysisResult(executionAnalysis, failureClassification, routing, specializedAnalysis)`. Update the Javadoc: each field is `null` if its step was not reached or did not succeed.
- `SagaAnalysisResponse`: add `RoutingDecision routing` and `SpecializedAnalysisOutput specializedAnalysis` after `failureClassification`, and map them in `from(...)`. Update the Javadoc.
- Fix the four existing call sites:
  - `SagaAnalysisPromptChain` (2 sites, rewritten in Step 4 anyway);
  - `SagaAnalyzerServiceTest` (2 × `new SagaAnalysisResult(null, null)` → four `null`s);
  - `AiSagaAnalyzerControllerTest` (2 × `new SagaAnalysisResponse(...)`).

This step is purely mechanical. It compiles and passes on its own with the new fields always `null`.

**Commit:** "Add routing and specializedAnalysis to saga analysis result"

---

## Step 4 — Wire routing into `SagaAnalysisPromptChain`

New constructor dependencies: `SagaAnalysisRouter`, plus the four stages, for six in total, still through `@RequiredArgsConstructor`. Bean name and qualifier stay `sagaAnalysisWorkflow`.

```java
StageResult<ExecutionAnalysisOutput> executionResult = runExecutionAnalysis(saga, analysisId);
if (!executionResult.isSuccess()) {
  return partial(analysisId, List.of(executionResult), null, null, null);            // unchanged behavior
}

StageResult<FailureClassificationOutput> classificationResult = runFailureClassification(...);
if (!classificationResult.isSuccess()) {
  return partial(analysisId, List.of(executionResult, classificationResult),
                 executionResult.output(), null, null);                               // no routing
}

RoutingDecision routing = route(saga, classificationResult.output(), analysisId);    // guarded
if (routing == null) {
  return partial(analysisId, List.of(executionResult, classificationResult),
                 executionResult.output(), classificationResult.output(), null);     // router bug
}

StageResult<SpecializedAnalysisOutput> specializedResult =
    runSpecializedAnalysis(new SpecializedAnalysisInput(saga, executionResult.output(),
        classificationResult.output(), routing), analysisId);                         // guarded

boolean complete = specializedResult.isSuccess();
return new WorkflowResult<>(analysisId, complete,
    List.of(executionResult, classificationResult, specializedResult),
    new SagaAnalysisResult(executionResult.output(), classificationResult.output(), routing,
        complete ? specializedResult.output() : null));
```

- `route(...)` builds `RoutingInput.of(saga.status(), classification)` and calls the router inside `try/catch (Exception)`. On an exception it logs at error (`[{}] Routing failed unexpectedly, sagaId={}`) and returns `null`. On success it writes the single structured INFO line: `[{analysisId}] Routing decision sagaId={} sagaStatus={} executionAssessment={} category={} confidence={} route={} rule={} notes={}`.
- `runSpecializedAnalysis(...)` uses an **exhaustive `switch` expression** over `routing.route()` to pick the stage. Adding a route value without a stage then fails to compile. The call sits inside `try/catch (Exception)` and maps an exception to `StageResult.failure(<route's StageName>, UNEXPECTED_ERROR, …)`, mirroring the existing guards. There is exactly one call, with no retry and no fallback to General.
- A router failure produces no stage summary, because the router is not a stage. It shows as `routing == null` with a successful classification, which is how the ADR's Observability section distinguishes it.
- `complete` is now `true` only after three successful LLM stages.
- Update the class Javadoc: Execution Analysis → Failure Classification → deterministic routing → one specialized stage. Remove the "future routing workflow would be a sibling" sentence (superseded by ADR-0019).

### 4.1 `SagaAnalysisPromptChainTest` changes

- Use the real router through `@Spy SagaAnalysisRouter router = new SagaAnalysisRouter();`, so routing is real and still verifiable. Add `@Mock` for each of the four stages.
- Update the existing happy-path test. Its snapshot is `PAYMENT_PENDING`, which goes to GENERAL, so stub `generalAnalysisStage`. The test then asserts `complete`, `routing.route() == GENERAL`, and the `specializedAnalysis` output.
- Update the stage-1-failure test: router and all four stages `never()` called. `routing` and `specializedAnalysis` are null.
- Update the stage-2-failure test: router `never()` called, all four stages `never()` called, `routing` null, two stage summaries.
- New: `@ParameterizedTest` over (status, category, assessment → stage) with one row per route. Verifies the selected stage is called once and the other three `never()`.
- New: specialized failure (`PROVIDER_ERROR`) → `complete=false`, stage 1 and 2 outputs and `routing` kept, `specializedAnalysis` null, three summaries, and `verify(generalAnalysisStage, never())` when the selected route was not GENERAL (no hidden fallback).
- New: the router throws (`doThrow` on the spy) → no exception escapes, `complete=false`, `routing` null, no stage called.
- New: a specialized stage throws a `RuntimeException` → `UNEXPECTED_ERROR` summary under that route's `StageName`.
- New: an `ArgumentCaptor<SpecializedAnalysisInput>` checks that the saga, both outputs (same instances) and the routing decision are passed through.

**Commit:** "Route saga analysis to one specialized stage after classification"

---

## Step 5 — Service and controller tests

- `SagaAnalyzerServiceTest`: no new collaborators. Only the constructor calls from Step 3 change, and the existing isolation assertions stay as they are.
- `AiSagaAnalyzerControllerTest`:
  - the happy-path JSON contains `$.routing.route`, `$.routing.rule`, `$.specializedAnalysis.summary` and `$.specializedAnalysis.evidenceUsed`;
  - a classification-failure response has `$.routing` and `$.specializedAnalysis` as JSON `null` (asserted with `jsonPath(...).isEmpty()`). No `JsonInclude` or `default-property-inclusion` config exists, so nulls are serialized.

**Commit:** "Cover routing fields in analyzer controller test"

---

## Step 6 — Manual test plan and mock server (`event-driven-simulator`)

Prerequisite: bring the test assets from `feat/ai-saga-analyzer-test-plan` onto `main` (fact 5). That branch holds only the two test-plan files, so they were checked out onto `main` (`git checkout feat/ai-saga-analyzer-test-plan -- docs/architecture/test-plan/`) rather than merged.

`mock_openai_server.py`:

- **Dispatch by response schema, not by user-prompt text.** Read `response_format.json_schema.schema.properties`: `dataCompleteness` → Stage 1, `category` → Stage 2, `hypotheses` → specialized. This path matches `OpenAiResponseFormat.strictJsonSchema`. Prompt-text dispatch breaks as soon as a specialized prompt contains a matching substring.
- **Fix the Stage 2 status regex** to `Saga status \(deterministic ground truth\):\s*(\S+)`.
- **Derive `category` from `Cancellation reason`** with small keyword rules, for example `stock|product` → `INVENTORY_FAILURE`, `payment|card|declined` → `PAYMENT_PROVIDER_FAILURE`, `release` → `COMPENSATION_FAILURE`, otherwise `UNKNOWN`.
- **Specialized response:** echo `evidenceUsed` from the `<FIELD>:` labels present in the prompt, return one fixed entry in `unverifiableAspects`, and put the route name, taken from the system prompt's first line, into `summary` so it is visible in the output.
- Keep a documented switch for forcing a bad specialized response (for example citing `PRODUCT_ID` on the Payment route), so the `VALIDATION_FAILED` path can be seen.

`0018-ai-saga-analyzer-test-plan.md`: add a "Routing (ADR-0019)" section with one seeded saga per route and a table of expected `routing.route` / `routing.rule`:

| Seed | Expected |
|---|---|
| `COMPENSATING` | COMPENSATION / R1 |
| `INVENTORY_FAILED`, reason "Insufficient stock" | INVENTORY / R2 |
| `CANCELLED`, reason "Inventory release failed" | COMPENSATION / R3 |
| `CANCELLED`, reason "Insufficient stock" | INVENTORY / R4 |
| `CANCELLED`, reason "Payment declined" | PAYMENT / R5 |
| `CANCELLED`, reason "something odd" | GENERAL / R6 |
| `COMPLETED` | GENERAL / R6 |

Also add one check that the routing log line appears with `sagaId`, and one forced-validation-failure check (`complete: false`, `routing` present, `specializedAnalysis: null`).

**Commit (simulator repo):** "Extend AI analyzer manual test plan for routing"

---

## Build order and verification

1. Step 1 → Step 2 → Step 3 → Step 4 → Step 5 in `event-driven-saga-orchestrator`. After each step, run `mvn spotless:apply && mvn test`. Every step leaves the build green.
2. Step 6 in `event-driven-simulator`, then run the manual plan against the mock server (`AI_OPENAI_BASE_URL=http://localhost:4000/v1`).
3. Final checks:
   - `grep -r "openai" src/main/java/.../ai/workflow/` returns nothing (provider neutrality);
   - no class under `ai/workflow/routing/` imports `SagaService`, `SagaRepository`, `KafkaProducerService`, `KafkaTemplate` or anything under `command/` (safety boundary);
   - `SagaAnalyzerService` shows no diff.
4. Optional: one real-provider run of each seeded route, to read the specialized prompts' output quality. This costs tokens and is not required for completion.

## Follow-ups after implementation

- ~~Change ADR-0019 **Status** from Proposed to Accepted, and correct its "existing `catch (Exception)` guard" wording (fact 1).~~ Done.
- Run test plan section 7 once against a real provider, to review the specialized prompts' output quality.
- Separately: add `sagaId` to the Execution Analysis and Failure Classification log lines, and decide whether to move the two existing stages onto `SpecializedAnalysisSupport`-style helpers. Both are refactors and stay outside this plan.

---

## Changes during implementation

- **Shared stage flow.** Step 2.4 originally had each stage write its own call, validate and log flow. That flow moved into `SpecializedAnalysisSupport.run`, with the common prompt rules in `COMMON_RULES`. Each route still has its own class, evidence set and prompt, so the ADR's "one class per route" decision holds. The two existing stages are unchanged.
- **Shared stage tests.** The per-stage tests are an abstract base plus four small subclasses instead of four copies.
- **Mock request framing (Step 6).** Spring's `RestClient` sends the request body with `Transfer-Encoding: chunked` and no `Content-Length`. The original mock read only `Content-Length`, so it saw an empty body. It now reads chunked bodies as well. Prompt-text dispatch had hidden this, because an empty prompt fell through to the Stage 2 branch.
- **Mock details (Step 6).** `funds` was added to the payment keywords, so the existing "Insufficient funds" seed classifies as `PAYMENT_PROVIDER_FAILURE`. `evidenceUsed` echoes every label present in the prompt, not a subset, so each route's evidence set is visible in the output. The invalid-response switch is the `MOCK_INVALID_SPECIALIZED=1` environment variable. For General, which receives every field, it returns an empty `unverifiableAspects` instead of a foreign citation. When the mock cannot recognize a request's schema, it prints the request shape.

---

## Verification results

- **Automated:** `mvn spotless:check` is clean. `mvn test` ran 150 tests, all passing, including `SagaOrchestratorApplicationTests.contextLoads` with the Docker Compose Postgres and Kafka running, so Spring wires `SagaAnalysisPromptChain`'s seven dependencies.
- **Static checks:** no file under `ai/workflow/` mentions OpenAI. No class under `ai/workflow/routing/` imports `SagaService`, `SagaRepository`, `KafkaProducerService`, `KafkaTemplate` or `command/`. `SagaAnalyzerService` has no diff.
- **Manual, mock provider:** all seven cases in test plan section 7.2 matched the expected route, rule, notes and specialized stage, with `complete: true` and three `SUCCESS` stage summaries. In the forced-invalid run (7.4), every case returned `complete: false`, kept `routing`, had `specializedAnalysis: null` and a `<ROUTE>_ANALYSIS=VALIDATION_FAILED` summary, with exactly one specialized request per analysis. The original section 2 cases still return `complete: true`. The not-found path still returns 404. The analyze calls produced no saga publish or mutation log lines, and the seeded rows kept their status.
- **Real provider:** not run, because no `OPENAI_API_KEY` was available. Prompt quality on a real model is unverified.
