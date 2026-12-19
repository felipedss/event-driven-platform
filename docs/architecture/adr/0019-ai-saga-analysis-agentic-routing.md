## ADR-0019: Agentic Routing for AI-Assisted Saga Analysis

**Status:** Accepted (implemented; see the [implementation plan](../implementation-plans/0019-ai-saga-analysis-routing-implementation-plan.md))

## Context

ADR-0018 introduced the AI Saga Analyzer, an advisory, read-only capability that analyzes a saga after the fact using Prompt Chaining. Its first milestone is implemented in `event-driven-saga-orchestrator` under `com.platform.saga.orchestrator.ai`:

```text
POST /ai/sagas/{sagaId}/analyze
  → SagaAnalyzerService                     (Saga use case)
    → AiWorkflow<SagaSnapshot, SagaAnalysisResult>   (bean "sagaAnalysisWorkflow")
      → SagaAnalysisPromptChain             (the only implementation)
        → ExecutionAnalysisStage            (LLM, validated)
        → FailureClassificationStage        (LLM, validated)
          → AiModelClient                   (provider-neutral; OpenAiModelClient today)
```

Both stages return `StageResult<O>` and never throw for recoverable failures. Both use strict structured outputs: hand-written JSON schemas (`JsonSchemaSupport`), with Java domain validation on top.

Failure Classification produces a `FailureCategory`, an `ExecutionAssessment`, a `confidence` and free-text `reasoning`. The result is a short list of structured values. The next agentic pattern can use it to choose a more specialized follow-up analysis. That pattern is **Routing**.

### What exists today vs. what this ADR proposes

| Exists today (implemented) | Proposed by this ADR (not implemented) |
|---|---|
| `SagaSnapshot` built from the current `OrderSaga` row, with deterministic `reachedPhases` | A deterministic `SagaAnalysisRouter` |
| `ExecutionAnalysisStage`, `FailureClassificationStage` | Four specialized analysis stages (Inventory, Payment, Compensation, General) |
| `DataCompleteness` fabrication guard (no history, no DLQ, no retry count) | `RoutingDecision` and `SpecializedAnalysisOutput` models |
| `AiWorkflow`, `WorkflowResult`, `StageResult`, `StageTelemetry`, `AiModelClient` | Two additive fields on `SagaAnalysisResult` / `SagaAnalysisResponse` |

These capabilities **do not exist**, are not added by this ADR, and must not be implied by any routed analysis:

- persisted saga event history
- DLQ inspection
- per-saga retry-count history
- timeout / `MANUAL_REVIEW` signal (ADR-0015 is still Proposed)
- external diagnostic tool access
- autonomous remediation of any kind

### Where the code differs from the initial assumptions

Reading the code instead of assuming its behavior turned up five facts that shape this decision:

1. **`FailureCategory` is model-produced and not validated against the saga status.** `FailureClassificationStage` checks `executionAssessment` against the real `SagaStatus` (`ALLOWED_ASSESSMENTS`), but it accepts any `category`. Routing on `category` alone would mean routing on unverified probabilistic output. The router must therefore give precedence to the deterministic `SagaStatus`.
2. **A failed inventory release leaves no persisted trace.** In `SagaService.handleInventoryReleaseFailed` the saga moves to `CANCELLED` with the *original* cancellation reason. Only a log line records the failure. A `CANCELLED` saga whose release failed is indistinguishable in the database from one whose release succeeded. Nothing in the snapshot can prove a `COMPENSATION_FAILURE` classification.
3. **Every payment failure goes through compensation.** `handlePaymentFailed` sets `PAYMENT_FAILED`, then `COMPENSATING`, in the same call. An observed payment failure is therefore always also a compensation in flight (or finished), and the routing rules must choose one route for it.
4. **`CANCELLED` merges three paths:** inventory failure (no compensation), payment failure with successful release, and payment failure with failed release. Status alone cannot tell which. This is the only case where the classifier's `category` adds information the status does not have.
5. **`TIMEOUT` is a `FailureCategory` value, but the system has no timeout signal.** A `TIMEOUT` classification can never be backed by evidence today, so it gets no specialized route.

Two smaller observations: ADR-0018 still says "Timeline Reconstruction" while the code says "Execution Analysis". The current stage log lines also carry `analysisId` but not `sagaId`, which ADR-0018's observability list requires. The routing log line defined below includes both.

---

## Decision

Extend the existing saga-analysis workflow with a **deterministic routing step** followed by **exactly one specialized LLM analysis**:

```text
SagaSnapshot
  → Execution Analysis         (LLM, existing)
  → Failure Classification     (LLM, existing)
  → Router                     (plain Java, deterministic, no LLM)
  → one of:
       Inventory Analysis      (LLM)
       Payment Analysis        (LLM)
       Compensation Analysis   (LLM)
       General Analysis        (LLM)
```

### Shape: a small routing component composed into the existing workflow

Of the three options considered, routing is **a small routing component composed inside the existing saga-analysis workflow**. It does not become a new `AiWorkflow`.

- `AiWorkflow<I, O>` exists to swap one whole analysis strategy for another behind the `sagaAnalysisWorkflow` qualifier. Routing is not an alternative strategy. It consumes the output of Failure Classification, and in the Routing pattern the classification step *is* the classifier. A sibling `AiWorkflow` would have to either duplicate the chain or wrap it. Wrapping adds a second bean of the same generic type and a qualifier swap, with no change in behavior.
- `SagaAnalysisPromptChain.run(...)` gains one more step after a successful classification: `router.route(...)`, then the selected specialized stage. `SagaAnalyzerService`, the controller, the endpoint and the `AiWorkflow` interface stay unchanged.
- The router and the specialized stages go in a new `ai/workflow/routing/` package, the location the ADR-0018 implementation plan reserved for this pattern. The pattern stays visible as its own unit of code without a new abstraction.
- The specialized stages implement the existing `PromptChainStage<I, O>` contract and return `StageResult<O>` with `StageTelemetry`. No new stage or result abstraction is introduced.
- `SagaAnalysisPromptChain` now has one conditional branch at its end. The name becomes slightly narrow, but this ADR does not require a rename. A rename is cosmetic and can happen separately.

The dependency direction is preserved:

```text
SagaAnalyzerService                     (Saga use case)
  → AiWorkflow  ("sagaAnalysisWorkflow")
    → SagaAnalysisPromptChain           (workflow implementation)
      → SagaAnalysisRouter              (deterministic, depends on nothing AI-related)
      → <Route>AnalysisStage            (specialized stages)
        → AiModelClient                 (provider-neutral)
```

No Saga domain code (`SagaService`, `OrderSaga`, listeners) gains any dependency on `ai/`. Nothing under `ai/workflow/` references OpenAI types.

### Routing flow

```mermaid
flowchart TD
    S[SagaSnapshot] --> EA[Execution Analysis<br/>LLM]
    EA -- failed --> P1[Partial result:<br/>no classification, no routing]
    EA -- success --> FC[Failure Classification<br/>LLM]
    FC -- failed --> P2[Partial result:<br/>no routing]
    FC -- success --> R{SagaAnalysisRouter<br/>deterministic}
    R -- "status PAYMENT_FAILED / COMPENSATING<br/>or category COMPENSATION_FAILURE" --> CA[Compensation Analysis]
    R -- "status INVENTORY_FAILED<br/>or CANCELLED + INVENTORY_FAILURE" --> IA[Inventory Analysis]
    R -- "CANCELLED + PAYMENT_PROVIDER_FAILURE" --> PA[Payment Analysis]
    R -- "anything else, UNKNOWN,<br/>or contradictory" --> GA[General Analysis]
    CA --> OUT[SagaAnalysisResult<br/>advisory only, for a human]
    IA --> OUT
    PA --> OUT
    GA --> OUT
```

---

## Why deterministic routing is preferred

The router needs no LLM, because every input it needs is already structured:

- `sagaStatus`: the real persisted `SagaStatus`, which is ground truth.
- `executionAssessment`: produced by the model but already **validated against `sagaStatus`**.
- `category` and `confidence`: produced by the model, structurally valid (schema enum), not validated against status.

Routing over those values is a lookup table. An LLM router would add latency, token cost, one more failure mode and non-reproducible decisions. It would also add no information, because it would see the same snapshot the classifier already saw.

**Is an LLM router necessary for any case? No.** The only genuinely ambiguous case is a `CANCELLED` saga, where status cannot tell which of three paths led there (Context, item 4). The available evidence for that case is the free-text `cancellationReason`, and the classifier has already interpreted it into `category`. A second model reading the same text to pick a route would just repeat that classification. Where the evidence cannot settle the ambiguity (`UNKNOWN`, contradictory signals, unsupported categories), the correct answer is the General route, not a more persuasive guess.

The router is deterministic **given its inputs**. One input (`category`) is probabilistic, so a route chosen from `category` is only as reliable as the classification behind it. The rules limit that exposure in two ways:

1. **Status before category.** When `SagaStatus` alone decides the route, `category` is ignored for routing, and any disagreement is recorded (see `RoutingDecision.notes`).
2. **Category only where status is ambiguous.** `category` is consulted only for `CANCELLED`, only for the three categories that name a domain a `CANCELLED` saga can actually come from, and only when `executionAssessment` is not `UNKNOWN`. Every other combination goes to General.

**`confidence` is not a routing condition.** It is produced by the model and is not a calibrated probability, so in this first version it does not decide workflow behavior. It stays in `FailureClassificationOutput`, `RoutingInput`, the API response and the routing log line, so it can be observed and compared against routing outcomes later.

---

## Route definitions

### Routing input

Built inside the workflow from data it already holds. Nothing new is fetched:

```java
record RoutingInput(
    SagaStatus sagaStatus,                 // parsed from SagaSnapshot.status(); null if unrecognized
    ExecutionAssessment executionAssessment,
    FailureCategory category,
    double confidence) {}                  // carried for logging only; never a routing condition
```

### Routing decision model

```java
enum AnalysisRoute { INVENTORY, PAYMENT, COMPENSATION, GENERAL }

enum RoutingRule {
  STATUS_COMPENSATION,             // R1
  STATUS_INVENTORY_FAILED,         // R2
  CATEGORY_COMPENSATION_FAILURE,   // R3
  CATEGORY_INVENTORY_FAILURE,      // R4
  CATEGORY_PAYMENT_FAILURE,        // R5
  FALLBACK_GENERAL                 // R6
}

record RoutingDecision(
    AnalysisRoute route,
    RoutingRule rule,       // which rule fired, for observability and tests
    List<String> notes) {}  // e.g. "category PAYMENT_PROVIDER_FAILURE disagrees with status INVENTORY_FAILED"
```

The router is a single `@Component` class with no constructor dependencies. It exposes one pure method, `RoutingDecision route(RoutingInput input)`, and is total: every input combination returns exactly one decision.

### Rules (evaluated in order; first match wins)

| # | Condition | Route | Rationale |
|---|---|---|---|
| R1 | `sagaStatus ∈ {PAYMENT_FAILED, COMPENSATING}` | COMPENSATION | Ground truth: an inventory release is in flight. The payment root cause is already captured by the classifier, and the open operational question is the undo action. |
| R2 | `sagaStatus == INVENTORY_FAILED` | INVENTORY | Ground truth: this path cancels with no compensation. |
| R3 | `sagaStatus == CANCELLED` and `category == COMPENSATION_FAILURE` | COMPENSATION | Only reachable via the payment path. Unprovable from persisted data (Context, item 2), so the Compensation analyzer must say so. |
| R4 | `sagaStatus == CANCELLED` and `category == INVENTORY_FAILURE` | INVENTORY | Classifier reads the cancellation reason as an inventory rejection. |
| R5 | `sagaStatus == CANCELLED` and `category == PAYMENT_PROVIDER_FAILURE` | PAYMENT | Classifier reads the cancellation reason as a payment rejection. Compensation has already finished (or failed, which is undetectable). |
| R6 | anything else | GENERAL | Covers in-progress and successful sagas; `UNKNOWN`, `TIMEOUT`, `TRANSIENT_INFRASTRUCTURE_FAILURE` and `INVALID_STATE` categories; unrecognized status; and contradictions not settled by R1/R2. |

Additional rules:

- `executionAssessment == UNKNOWN` with a `CANCELLED` status sends R3–R5 to R6. An `UNKNOWN` assessment means the classifier itself could not resolve the case.
- `confidence` never affects the route. A `CANCELLED` saga classified `PAYMENT_PROVIDER_FAILURE` routes to PAYMENT at any confidence value.
- `TIMEOUT` has no specialized route until a real timeout signal exists (ADR-0015).
- Rules match only explicit values. A new `SagaStatus` or `FailureCategory` value falls through to GENERAL until a rule is added on purpose.

### Fallback behavior

| Situation | Behavior |
|---|---|
| Execution Analysis fails | Unchanged from today: partial result, no classification, no routing. |
| Failure Classification fails | No routing, no specialized analysis. `routing` and `specializedAnalysis` are `null`, `complete=false`. The workflow does **not** fall back to status-only routing, so a degraded classification cannot quietly look like a routed analysis. |
| No specific rule matches | Route GENERAL, rule `FALLBACK_GENERAL`. This is a normal outcome, not a failure. |
| Router throws (a bug) | Caught by a dedicated `catch (Exception)` guard around the routing call in `SagaAnalysisPromptChain` (the chain has per-step guards, not one workflow-level guard) and logged at error. No specialized analysis, `routing=null`, `complete=false`. |
| Specialized stage fails | The Execution Analysis, Failure Classification and `RoutingDecision` outputs are kept, `specializedAnalysis` is `null`, `complete=false`. **No second LLM call:** no retry and no fallback to General. Exactly one specialized stage is attempted per analysis. |

---

## Specialized analyzer responsibilities

Each route has its own stage class (`InventoryAnalysisStage`, `PaymentAnalysisStage`, `CompensationAnalysisStage`, `GeneralAnalysisStage`) with its own system prompt and its own evidence set. All four share one input record, one output record and the existing `StageResult` handling. They differ only in their prompt and in which evidence fields they pass to the model.

### Shared input and output

```java
record SpecializedAnalysisInput(
    SagaSnapshot saga,
    ExecutionAnalysisOutput executionAnalysis,   // includes the validated DataCompleteness
    FailureClassificationOutput failureClassification,
    RoutingDecision routing) {}

record SpecializedAnalysisOutput(
    String summary,                         // domain-specific diagnostic recap
    List<EvidenceField> evidenceUsed,       // which provided facts the analysis relied on
    List<String> hypotheses,                // possible causes, explicitly framed as hypotheses
    List<String> unverifiableAspects,       // what cannot be confirmed with the data available
    List<String> manualChecks,              // read-only investigation a human could do
    double confidence) {}

enum EvidenceField {
  SAGA_STATUS, REACHED_PHASES, CANCELLATION_REASON, PRODUCT_ID, QUANTITY,
  CREATED_AT, UPDATED_AT, EXECUTION_NARRATIVE, FAILURE_CATEGORY, EXECUTION_ASSESSMENT
}
```

`StageName` gains `INVENTORY_ANALYSIS`, `PAYMENT_ANALYSIS`, `COMPENSATION_ANALYSIS` and `GENERAL_ANALYSIS`, so `stageSummaries` show which analysis ran without any DTO change.

### Per-route responsibility and evidence

| Route | Responsibility | Evidence it receives | Must explicitly not claim |
|---|---|---|---|
| **Inventory** | Explain the likely reasons an inventory reservation was rejected (for example insufficient stock or an unknown product), based on `cancellationReason`, `productId` and `quantity`. | `SAGA_STATUS`, `REACHED_PHASES`, `CANCELLATION_REASON`, `PRODUCT_ID`, `QUANTITY`, `FAILURE_CATEGORY`, `EXECUTION_ASSESSMENT` | Actual stock levels, reservation records, the Inventory service's internal state |
| **Payment** | Explain the likely reasons a payment was rejected. State that compensation was expected to follow, and that its outcome is not persisted. | `SAGA_STATUS`, `REACHED_PHASES`, `CANCELLATION_REASON`, `FAILURE_CATEGORY`, `EXECUTION_ASSESSMENT` | Provider response codes, payment IDs, amounts (the snapshot has none), retry attempts |
| **Compensation** | Describe what compensation means for this saga: which inventory (`productId` × `quantity`) is or was being released. For `CANCELLED`, state that release success and release failure cannot be told apart from persisted data. | `SAGA_STATUS`, `REACHED_PHASES`, `CANCELLATION_REASON`, `PRODUCT_ID`, `QUANTITY`, `UPDATED_AT`, `FAILURE_CATEGORY`, `EXECUTION_ASSESSMENT` | That release succeeded or failed; that the saga is "stuck" based on elapsed time (no timeout/SLA exists; ADR-0018 Scope of Analysis) |
| **General** | Give a neutral diagnostic summary when no specialized route applies, and state why (from `RoutingDecision.rule` and `notes`). | All `EvidenceField` values | Any domain-specific root cause the evidence does not support |

### Validation (domain checks on top of strict schema)

The specialized stages follow the same fabrication-guard approach as `ExecutionAnalysisStage`. A response is `VALIDATION_FAILED` when:

- `summary` is blank, or `confidence` is outside `[0.0, 1.0]`;
- `evidenceUsed` is empty, or contains a field **not provided to that route** (the model cannot cite evidence it was not given);
- `unverifiableAspects` is empty. With only a current-status snapshot available, at least one limitation always exists, so an empty list means the model claimed completeness it cannot have.

Wording inside the free-text fields cannot be validated by machine. Advisory-only behavior is therefore guaranteed **structurally**, not by checking text: see Safety boundaries.

### DataCompleteness implications

- **Routing adds no data source.** Every specialized analyzer works from the same snapshot and stage outputs as the existing chain. `DataCompleteness`, its four flags and its validator stay as they are, and every flag keeps its current value.
- Specialized analyzers do **not** produce their own `DataCompleteness`, so the model cannot re-assert data availability. They receive the validated one from Execution Analysis, its `limitations` are restated in the prompt, and they report route-specific gaps in `unverifiableAspects`.
- Consequence to state honestly: a specialized analysis today is **domain framing over the same evidence**, not deeper evidence. Its value is focused hypotheses and a precise list of what would need to be checked to confirm them. That list of missing evidence per route is the input to the future Tool Use design.

### Output model and API

`SagaAnalysisResult` gains two fields, both populated by real code paths and `null` when not reached:

```java
record SagaAnalysisResult(
    ExecutionAnalysisOutput executionAnalysis,
    FailureClassificationOutput failureClassification,
    RoutingDecision routing,
    SpecializedAnalysisOutput specializedAnalysis) {}
```

`SagaAnalysisResponse` gains the same two fields. The change is additive and the endpoint does not change. One semantic change: `complete` becomes `true` only when all three LLM stages succeed. Today it is `true` after two.

---

## Safety boundaries

All ADR-0018 boundaries still apply. Routing adds nothing that could act on the system:

- The router and the specialized stages depend only on their input records and `AiModelClient`. `SagaService`, `KafkaProducerService`, `SagaRepository`, `KafkaTemplate` and any command type are never injected, so they cannot change saga state, publish Kafka events, trigger retries or compensations, or run transactional commands.
- `SagaAnalyzerService` remains the only `ai/` class with repository access, and it uses `findById` only.
- A route is a choice of *which prompt to run*. It is never an instruction to the orchestrator, and nothing reads it except the HTTP response.
- `manualChecks` describes read-only investigation for a human ("look up the Inventory service logs for orderId X"). Prompts forbid remediation wording (retry, compensate, force a status). Even if a model ignores that instruction, the output is text in an HTTP response with no consumer that acts on it.
- Remediation guidance remains the job of the deferred Recovery Analysis stage (ADR-0018 Phase 3), which is not part of this ADR.
- Routed output is **not** a business-critical decision. It is advisory and may be wrong, and the response keeps exposing `confidence` and stage status.

---

## Alternatives considered

### LLM-based router

A model reads the classification (or the raw snapshot) and picks a route. **Rejected.** Every routing input is already structured, and the one ambiguous case (`CANCELLED`) depends on evidence the classifier has already interpreted. An LLM router adds cost, latency, a failure mode and non-reproducible routing in exchange for no new information. To be revisited only when routing inputs include unstructured evidence that the classification step does not interpret, which is not the case today.

### Routing as a new sibling `AiWorkflow`

A `SagaAnalysisRoutingWorkflow` that wraps the chain and takes over the `sagaAnalysisWorkflow` bean name. **Rejected for now.** It adds a second bean of the same generic type, a wrapper and a qualifier swap for no change in behavior, because routing extends this workflow rather than replacing it. Becomes reasonable if a routed analysis ever needs to run *without* the chain.

### Routing on `FailureCategory` only

Simpler, and the shape of the initial idea. **Rejected.** `category` is not validated against status (Context, item 1), so a misclassification on a saga whose status settles the question would be sent to the wrong specialist.

### One parameterized specialized stage instead of four classes

One class with a `route → prompt` table would remove some duplicated provider-call boilerplate. **Rejected** in favor of one class per route: each route has distinct evidence, prompts and tests, and separate classes make the specialization obvious, which is the point of demonstrating the pattern. The existing duplication (`classifyProviderFailure`, `telemetryFrom`) can be pulled into a package-private helper during implementation if it grows to six copies. That would be a refactor, not a new abstraction.

### Running all specialized analyses (fan-out)

**Rejected:** that is Parallelization, which is explicitly out of scope, and it multiplies cost on evidence that is mostly identical.

### Status-only routing when classification fails

**Rejected** to keep degraded results honest and the workflow simple (see Fallback behavior).

---

## Consequences

### Positive

- Demonstrates the Routing pattern clearly: a classifier step, an explicit deterministic dispatch, and a specialized follow-up.
- Routing decisions are reproducible, cost nothing, and can be tested exhaustively.
- The dispatch rules make the system's evidence gaps explicit, for example that compensation outcome is not persisted and that `TIMEOUT` is unsupported.
- No new abstraction, dependency, configuration, endpoint or bean wiring. `SagaAnalyzerService` is untouched.

### Negative

- One more LLM call per analysis (three instead of two): more latency and token cost.
- Specialized analyses work from the same thin evidence, so their gain over the classifier's `reasoning` is limited until richer evidence sources exist.
- Routes chosen from `category` (R3–R5) inherit classification error. Restricting category-based rules to `CANCELLED` and to a non-`UNKNOWN` assessment limits that risk but does not remove it. Model `confidence` is deliberately not used to filter it, because it is not calibrated.
- The meaning of `complete` changes (three stages instead of two).
- `SagaAnalysisPromptChain` becomes "chain plus routing", and its name is slightly narrower than what it does.

---

## Testing strategy

Same conventions as the existing `ai` tests: JUnit 5, Mockito, AssertJ, and a mocked `AiModelClient`.

1. **`SagaAnalysisRouterTest`**: pure unit tests with no mocks.
   - Parameterized over `SagaStatus × FailureCategory × ExecutionAssessment`.
   - Asserts the expected route and rule for each row of the rules table.
   - Asserts that status rules (R1/R2) win over a contradicting category and add a note.
   - Asserts that an `UNKNOWN` assessment falls back to GENERAL, and that an unrecognized status gives GENERAL.
   - Asserts that `confidence` does not affect routing: the same status, category and assessment give the same decision at confidence 0.0 and at 1.0.
   - Asserts that every combination returns a non-null decision (totality).
   - A reflection check asserts the router has no constructor dependencies, which proves it cannot call a model.
2. **One test class per specialized stage**:
   - success;
   - `evidenceUsed` citing a field that was not provided → `VALIDATION_FAILED`;
   - empty `unverifiableAspects` → `VALIDATION_FAILED`;
   - confidence out of range → `VALIDATION_FAILED`;
   - provider error / timeout → `PROVIDER_ERROR` / `TIMEOUT`, with nothing thrown;
   - the user prompt contains only that route's evidence fields.
3. **`SagaAnalysisPromptChainTest` extensions**:
   - classification failure → router and all specialized stages `never()` invoked;
   - each route calls exactly its own stage and no other;
   - specialized failure → stages 1–2 and `routing` kept, `complete=false`, and no second specialized call (no hidden fallback);
   - the specialized input carries the exact stage 1 and 2 outputs.
4. **`SagaAnalyzerServiceTest`**: the existing isolation assertions stay as they are, with no new collaborators.
5. **`AiSagaAnalyzerControllerTest`**: the response includes `routing` and `specializedAnalysis` on the happy path, and both are `null` when classification fails.
6. **Manual test plan**: extend `test-plan/0018-ai-saga-analyzer-test-plan.md` (and `mock_openai_server.py`) with one seeded saga per route, including a `CANCELLED` saga per category.

---

## Observability

- One structured log line per routing decision: `analysisId`, `sagaId`, `sagaStatus`, `executionAssessment`, `category`, `confidence`, `route`, `rule` and `notes`. Because the router makes no model call, there is no model, latency or token telemetry for it.
- Specialized stages log and return `StageTelemetry` (model, provider, latency, tokens) exactly like the existing stages, under their route-specific `StageName`.
- A routing failure, a specialized-stage failure and a classification failure stay distinguishable through `StageName`, `StageStatus` and the presence or absence of `routing`.
- No metrics library is added. Route distribution and the rate of the `FALLBACK_GENERAL` rule can be derived from logs. A high fallback rate is the signal for whether a new route, or richer evidence, is needed.

---

## Future evolution

```text
Prompt Chaining (ADR-0018, implemented: 2 of 4 stages)
  → Routing (this ADR, implemented)
  → Tool Use (future: read-only evidence retrieval per route)
  → Evaluator / Reflection (future)
```

- **Tool Use** follows naturally: each specialized analyzer's `unverifiableAspects` lists the evidence it lacks, for example inventory reservation state for Compensation analysis. Read-only tools such as `getInventoryReservation(orderId)` or `getDlqMessages(sagaId)` would be scoped to a route. They require read paths that do not exist today and are not designed here.
- **New evidence sources change the routing rules, not the design.** If ADR-0015's `MANUAL_REVIEW` status is implemented, `TIMEOUT` can get a route. If release failure is persisted, R3 can become a status rule. When that happens, `DataCompleteness` flags can become true where the evidence actually exists.
- **Evaluator / Reflection** could later check a specialized analysis against its evidence set. Not designed here.
- Explicitly **not** part of this ADR: Tool Use, Reflection, Parallelization, planning loops, autonomous agents, multi-agent orchestration and any remediation.

---

## Implementation outline (detailed in the [implementation plan](../implementation-plans/0019-ai-saga-analysis-routing-implementation-plan.md))

1. `ai/workflow/routing/`: `AnalysisRoute`, `RoutingRule`, `RoutingInput`, `RoutingDecision`, `SagaAnalysisRouter` and `SagaAnalysisRouterTest`. Pure code, built and tested first.
2. `ai/workflow/routing/analysis/`: `EvidenceField`, `SpecializedAnalysisInput`, `SpecializedAnalysisOutput` (with `JSON_SCHEMA` via `JsonSchemaSupport`), then the four stages with their tests. Add the four `StageName` values.
3. `SagaAnalysisResult` and `SagaAnalysisResponse`: add `routing` and `specializedAnalysis`.
4. `SagaAnalysisPromptChain`: after a successful classification, route, run the selected stage under a `catch (Exception)` guard, and update `complete`. Extend its tests.
5. Controller test and manual test plan updates. Run `mvn spotless:apply` and `mvn test` after each step.

No new Maven dependency, configuration property or bean qualifier is required.

---

## Related ADRs

- ADR-0008 Service Failure Handling in Sagas
- ADR-0014 Step-Based Saga Orchestration Model
- ADR-0015 Saga Timeout and Manual Review for Missing Responses
- ADR-0018 AI-Assisted Saga Analysis via Prompt Chaining
