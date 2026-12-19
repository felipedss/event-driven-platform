# Test Plan: AI Saga Analyzer

**Implements:** [ADR-0018 — AI-Assisted Saga Analysis via Prompt Chaining](../adr/0018-ai-assisted-saga-analysis-prompt-chaining.md)

**Verifies:** [Implementation Plan — AI Saga Analyzer](../implementation-plans/0018-ai-saga-analyzer-implementation-plan.md) (Phase 1 + Phase 2 MVP) and, in section 7, [Implementation Plan — Agentic Routing](../implementation-plans/0019-ai-saga-analysis-routing-implementation-plan.md) ([ADR-0019](../adr/0019-ai-saga-analysis-agentic-routing.md))

**Target service:** `event-driven-saga-orchestrator`

This is a manual verification plan. The implementation's automated test suite (JUnit/Mockito,
run via `mvn test`) already covers the stage-level logic — the fabrication guard, the
`SagaStatus` → `ExecutionAssessment` mapping table, the `PAYMENT_FAILED`/`COMPENSATING`
regression, chain handoff, structural isolation, and controller status codes — in isolation. This
plan exercises the wired-up service end-to-end instead of retesting logic already covered.

Saga rows are seeded directly in Postgres rather than by running the full 4-service order flow,
so every status in the mapping table can be hit quickly without needing Payment/Inventory
services running.

---

## 0. Prerequisites (once)

```bash
cd ~/Workspace/saga-project/event-driven-simulator/infrastructure/docker-compose
docker compose up -d          # Kafka + Postgres

# Either a real provider:
export OPENAI_API_KEY=sk-...
# ...or the zero-cost mock (docs/architecture/test-plan/mock_openai_server.py):
#   python3 mock_openai_server.py 4000      # in another terminal
#   export OPENAI_API_KEY=not-used
#   export AI_OPENAI_BASE_URL=http://localhost:4000/v1

cd ~/Workspace/saga-project/event-driven-saga-orchestrator
mvn spring-boot:run           # listens on 8080
```

If `psql` is not installed locally, use the container's: replace `psql -h localhost -p 5432 -U postgres` below with `docker exec -i postgres psql -U postgres`.

Confirm the app starts cleanly with no bean-wiring errors — that alone proves
`SagaAnalyzerService`'s `@Qualifier("sagaAnalysisWorkflow")` resolves without ambiguity against
`SagaAnalysisPromptChain`'s `@Component("sagaAnalysisWorkflow")`.

## 1. Seed one saga per status

```bash
psql -h localhost -p 5432 -U postgres -d orchestrator_db <<'SQL'
INSERT INTO order_saga (saga_id, order_id, product_id, quantity, status, cancellation_reason, created_at, updated_at) VALUES
('11111111-1111-1111-1111-111111111111','order-started','prod-A',1,'STARTED',NULL,now(),now()),
('22222222-2222-2222-2222-222222222222','order-payment-pending','prod-A',2,'PAYMENT_PENDING',NULL,now(),now()),
('33333333-3333-3333-3333-333333333333','order-compensating','prod-B',1,'COMPENSATING','Insufficient funds',now(),now()),
('44444444-4444-4444-4444-444444444444','order-completed','prod-A',3,'COMPLETED',NULL,now(),now()),
('55555555-5555-5555-5555-555555555555','order-cancelled','prod-C',1,'CANCELLED','Out of stock',now(),now());
SQL
```

## 2. Call the endpoint for each and check `executionAssessment`

```bash
for id in 11111111-1111-1111-1111-111111111111 \
          22222222-2222-2222-2222-222222222222 \
          33333333-3333-3333-3333-333333333333 \
          44444444-4444-4444-4444-444444444444 \
          55555555-5555-5555-5555-555555555555; do
  echo "== $id"
  curl -s -X POST localhost:8080/ai/sagas/$id/analyze | jq '{complete, currentState: .executionAnalysis.currentState, assessment: .failureClassification.executionAssessment, limitations: .executionAnalysis.dataCompleteness.limitations}'
done
```

Expected: `complete: true` for all five (since ADR-0019 this means all three LLM stages succeeded: Execution Analysis, Failure Classification and one specialized analysis), and:

| saga | expected `executionAssessment` |
|---|---|
| STARTED | `IN_PROGRESS` |
| PAYMENT_PENDING | `IN_PROGRESS` |
| COMPENSATING | `COMPENSATING` (not `TERMINAL_FAILURE` — this is the regression the implementation plan fixed) |
| COMPLETED | `TERMINAL_SUCCESS` |
| CANCELLED | `TERMINAL_FAILURE` |

Every response's `dataCompleteness.limitations` should be non-empty — the fabrication guard.

## 3. Not-found path

```bash
curl -i -X POST localhost:8080/ai/sagas/99999999-9999-9999-9999-999999999999/analyze
```

Expect `404` with `{"message":"Saga not found: ..."}`.

## 4. Degraded path (no crash without a working LLM)

```bash
unset OPENAI_API_KEY
# restart the app, then:
curl -s -X POST localhost:8080/ai/sagas/11111111-1111-1111-1111-111111111111/analyze | jq
```

Expect HTTP `200`, `complete: false`, and a `stageSummaries` entry with `status: "PROVIDER_ERROR"`
— never a 500 or a hang.

## 5. Isolation from real saga processing

While steps 2–4 run, tail the orchestrator's logs (or watch Kafka UI at `localhost:8090`).
Confirm no `SagaService`/`KafkaProducerService` log lines (`Published ...Command`, `Saga
completed`, etc.) are triggered by the `/ai/sagas/.../analyze` calls — only by real Kafka events.
Optionally, run the real order flow concurrently (`order-service` → Kafka → orchestrator) and
confirm it completes normally while the AI endpoint is being called.

## 6. Clean up the seeded rows

```bash
psql -h localhost -p 5432 -U postgres -d orchestrator_db -c \
  "DELETE FROM order_saga WHERE order_id LIKE 'order-%';"
```

## 7. Routing (ADR-0019)

Verifies the deterministic router and the single specialized analysis end-to-end. Run it against
the mock provider: the mock derives `FailureCategory` from the cancellation reason with fixed
keyword rules (`release` → `COMPENSATION_FAILURE`; `payment|card|declined|funds` →
`PAYMENT_PROVIDER_FAILURE`; `stock|product` → `INVENTORY_FAILURE`; otherwise `UNKNOWN`), so the
category-based rules (R3–R5) are reproducible. A real model may classify differently; the
status-based rules (R1, R2, and R6 for non-`CANCELLED` statuses) do not depend on the category.

### 7.1 Seed one saga per routing case

```bash
psql -h localhost -p 5432 -U postgres -d orchestrator_db <<'SQL'
INSERT INTO order_saga (saga_id, order_id, product_id, quantity, status, cancellation_reason, created_at, updated_at) VALUES
('a1000000-0000-0000-0000-000000000001','order-r1-compensating','prod-B',1,'COMPENSATING','Payment declined',now(),now()),
('a2000000-0000-0000-0000-000000000002','order-r2-inventory-failed','prod-A',5,'INVENTORY_FAILED','Insufficient stock',now(),now()),
('a3000000-0000-0000-0000-000000000003','order-r3-cancelled-release','prod-B',1,'CANCELLED','Inventory release failed',now(),now()),
('a4000000-0000-0000-0000-000000000004','order-r4-cancelled-stock','prod-C',2,'CANCELLED','Insufficient stock',now(),now()),
('a5000000-0000-0000-0000-000000000005','order-r5-cancelled-payment','prod-A',1,'CANCELLED','Payment declined',now(),now()),
('a6000000-0000-0000-0000-000000000006','order-r6-cancelled-odd','prod-A',1,'CANCELLED','something odd',now(),now()),
('a7000000-0000-0000-0000-000000000007','order-r6-completed','prod-A',3,'COMPLETED',NULL,now(),now());
SQL
```

### 7.2 Call the endpoint and check the route

```bash
for n in 1 2 3 4 5 6 7; do
  id="a${n}000000-0000-0000-0000-00000000000${n}"
  curl -s -X POST localhost:8080/ai/sagas/$id/analyze | jq -c '{
    status: .executionAnalysis.currentState,
    category: .failureClassification.category,
    assessment: .failureClassification.executionAssessment,
    route: .routing.route, rule: .routing.rule, notes: .routing.notes,
    complete,
    stages: [.stageSummaries[] | "\(.stageName)=\(.status)"]}'
done
```

Expected (mock provider):

| Seed | Category | Route | Rule | Specialized stage | Notes |
|---|---|---|---|---|---|
| `COMPENSATING`, "Payment declined" | `PAYMENT_PROVIDER_FAILURE` | COMPENSATION | `STATUS_COMPENSATION` (R1) | `COMPENSATION_ANALYSIS` | `[]` |
| `INVENTORY_FAILED`, "Insufficient stock" | `INVENTORY_FAILURE` | INVENTORY | `STATUS_INVENTORY_FAILED` (R2) | `INVENTORY_ANALYSIS` | `[]` |
| `CANCELLED`, "Inventory release failed" | `COMPENSATION_FAILURE` | COMPENSATION | `CATEGORY_COMPENSATION_FAILURE` (R3) | `COMPENSATION_ANALYSIS` | `[]` |
| `CANCELLED`, "Insufficient stock" | `INVENTORY_FAILURE` | INVENTORY | `CATEGORY_INVENTORY_FAILURE` (R4) | `INVENTORY_ANALYSIS` | `[]` |
| `CANCELLED`, "Payment declined" | `PAYMENT_PROVIDER_FAILURE` | PAYMENT | `CATEGORY_PAYMENT_FAILURE` (R5) | `PAYMENT_ANALYSIS` | `[]` |
| `CANCELLED`, "something odd" | `UNKNOWN` | GENERAL | `FALLBACK_GENERAL` (R6) | `GENERAL_ANALYSIS` | `category UNKNOWN has no specialized route` |
| `COMPLETED` | `UNKNOWN` | GENERAL | `FALLBACK_GENERAL` (R6) | `GENERAL_ANALYSIS` | `status COMPLETED has no specialized route` |

Every row: `complete: true` and three `stageSummaries`, all `SUCCESS`.

Also check `.specializedAnalysis.evidenceUsed`: the mock echoes exactly the evidence labels it was
shown, so it shows each route's evidence set. Payment must not list `PRODUCT_ID`/`QUANTITY`;
only General lists `CREATED_AT` and `EXECUTION_NARRATIVE`.

### 7.3 Routing log line

The orchestrator log has one line per analysis, carrying `sagaId`:

```text
[<analysisId>] Routing decision sagaId=a5000000-... sagaStatus=CANCELLED executionAssessment=TERMINAL_FAILURE category=PAYMENT_PROVIDER_FAILURE confidence=0.9 route=PAYMENT rule=CATEGORY_PAYMENT_FAILURE notes=[]
```

### 7.4 Forced specialized-validation failure (no hidden fallback)

Restart the mock with `MOCK_INVALID_SPECIALIZED=1 python3 mock_openai_server.py 4000` and re-run 7.2.
Expected for every row: `complete: false`, `routing` still present, `specializedAnalysis: null`,
and the last stage summary `<ROUTE>_ANALYSIS=VALIDATION_FAILED` (the error names the evidence
field the route was not given; for General, which is given every field, the error is the empty
`unverifiableAspects`). The mock log must show exactly one `stage=specialized` request per
analysis: no retry and no fallback to General.

### 7.5 Clean up

```bash
psql -h localhost -p 5432 -U postgres -d orchestrator_db -c \
  "DELETE FROM order_saga WHERE order_id LIKE 'order-r%';"
```
