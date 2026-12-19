#!/usr/bin/env python3
"""Zero-cost local stand-in for the OpenAI Chat Completions API.

Lets you exercise the whole AI Saga Analyzer pipeline (Execution Analysis, Failure
Classification, deterministic routing and the specialized analysis stage, plus the provider
client, stage validation and the controller) without calling the real OpenAI API or spending
any money. Uses only the Python standard library.

Usage:
    python3 mock_openai_server.py [port]   # default port 4000

Then point the orchestrator at it (no code/config changes needed — these are just env
var overrides for the existing ai.openai.* @ConfigurationProperties):
    export OPENAI_API_KEY=not-used
    export AI_OPENAI_BASE_URL=http://localhost:4000/v1
    mvn spring-boot:run

Which stage a request belongs to is decided by the strict response schema the orchestrator
sends (OpenAiModelClient -> OpenAiResponseFormat.strictJsonSchema), on the wire at
response_format.json_schema.schema.properties:

    dataCompleteness -> Execution Analysis
    category         -> Failure Classification
    hypotheses       -> Specialized Analysis (Inventory / Payment / Compensation / General)

Prompt text is only parsed for values (status, cancellation reason, evidence labels), never
for dispatch.

Responses are built to pass the orchestrator's own validation, so you see genuine
`complete: true` results:
  - Execution Analysis echoes the deterministic status and reached phases.
  - Failure Classification returns the SagaStatus -> ExecutionAssessment mapping that
    FailureClassificationStage validates against, and derives the category from the
    cancellation reason with CATEGORY_RULES below (mock behavior only, not the real
    classifier).
  - Specialized Analysis cites only the evidence labels actually present in its prompt and
    names the route (the system prompt's first line) in `summary`.

To see the validation guards reject something instead:
  - MOCK_INVALID_SPECIALIZED=1 python3 mock_openai_server.py
    makes every specialized response invalid: it cites an evidence field that was not in
    the prompt (or, for General, which receives every field, returns an empty
    unverifiableAspects). Expect `complete: false`, `routing` present,
    `specializedAnalysis: null` and a VALIDATION_FAILED stage summary.
  - Edit ASSESSMENT_BY_STATUS to return a deliberately wrong value (e.g. force
    PAYMENT_FAILED -> TERMINAL_FAILURE) to see Failure Classification fail validation.
"""

import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

ASSESSMENT_BY_STATUS = {
    "STARTED": "IN_PROGRESS",
    "INVENTORY_PENDING": "IN_PROGRESS",
    "INVENTORY_CONFIRMED": "IN_PROGRESS",
    "INVENTORY_FAILED": "TERMINAL_FAILURE",
    "PAYMENT_PENDING": "IN_PROGRESS",
    "PAYMENT_CONFIRMED": "IN_PROGRESS",
    "PAYMENT_FAILED": "COMPENSATING",
    "COMPENSATING": "COMPENSATING",
    "COMPLETED": "TERMINAL_SUCCESS",
    "CANCELLED": "TERMINAL_FAILURE",
}

# Evaluated in order, first match wins. "release" comes first so that a reason such as
# "Inventory release failed" is read as a compensation failure, not an inventory one.
CATEGORY_RULES = [
    (r"release", "COMPENSATION_FAILURE"),
    (r"payment|card|declined|funds", "PAYMENT_PROVIDER_FAILURE"),
    (r"stock|product", "INVENTORY_FAILURE"),
]

# Mirrors com.platform.saga.orchestrator.ai.workflow.routing.analysis.EvidenceField.
EVIDENCE_FIELDS = [
    "SAGA_STATUS",
    "REACHED_PHASES",
    "CANCELLATION_REASON",
    "PRODUCT_ID",
    "QUANTITY",
    "CREATED_AT",
    "UPDATED_AT",
    "EXECUTION_NARRATIVE",
    "FAILURE_CATEGORY",
    "EXECUTION_ASSESSMENT",
]

INVALID_SPECIALIZED = os.environ.get("MOCK_INVALID_SPECIALIZED") == "1"


def execution_analysis_response(user_content: str) -> dict:
    status_match = re.search(r"Current status:\s*(\S+)", user_content)
    phases_match = re.search(r"Deterministically reached phases:\s*\[(.*?)\]", user_content)
    status = status_match.group(1) if status_match else "UNKNOWN"
    phases = [p.strip() for p in (phases_match.group(1) if phases_match else "").split(",") if p.strip()]
    return {
        "currentState": status,
        "reachedPhases": phases,
        "narrativeSummary": f"Saga is currently in status {status}.",
        "dataCompleteness": {
            "onlyCurrentStatusSnapshotAvailable": True,
            "stepByStepEventHistoryAvailable": False,
            "dlqCheckAvailable": False,
            "retryCountKnown": False,
            "limitations": [
                "Only the current status snapshot is available; no step-by-step event "
                "history, DLQ contents, or retry counts exist in this system."
            ],
        },
    }


def category_for(reason: str) -> str:
    if not reason or reason == "none":
        return "UNKNOWN"
    for pattern, category in CATEGORY_RULES:
        if re.search(pattern, reason, re.IGNORECASE):
            return category
    return "UNKNOWN"


def failure_classification_response(user_content: str) -> dict:
    # Matches FailureClassificationStage.buildUserPrompt.
    status_match = re.search(r"Saga status \(deterministic ground truth\):\s*(\S+)", user_content)
    reason_match = re.search(r"Cancellation reason:\s*(.*)", user_content)
    status = status_match.group(1) if status_match else "UNKNOWN"
    reason = reason_match.group(1).strip() if reason_match else "none"
    assessment = ASSESSMENT_BY_STATUS.get(status, "UNKNOWN")
    category = category_for(reason)
    return {
        "category": category,
        "executionAssessment": assessment,
        "confidence": 0.9,
        "reasoning": f"Status {status} maps to {assessment}; cancellation reason '{reason}' "
        f"reads as {category}.",
    }


def specialized_analysis_response(system_content: str, user_content: str) -> dict:
    # Each specialized system prompt starts with its route name: "Inventory Analysis. ...".
    route = system_content.strip().split(".", 1)[0] if system_content.strip() else "Unknown Analysis"
    # Matches SpecializedAnalysisSupport.renderEvidence: one "LABEL: value" line per field.
    provided = [f for f in EVIDENCE_FIELDS if re.search(rf"^{f}:", user_content, re.MULTILINE)]
    evidence_used = provided if provided else ["SAGA_STATUS"]
    unverifiable = [
        "The outcome of downstream service actions is not persisted in the saga snapshot."
    ]

    if INVALID_SPECIALIZED:
        missing = [f for f in EVIDENCE_FIELDS if f not in provided]
        if missing:
            evidence_used = evidence_used + [missing[0]]
        else:
            unverifiable = []

    return {
        "summary": f"[mock] {route}: diagnostic recap based on {', '.join(evidence_used)}.",
        "evidenceUsed": evidence_used,
        "hypotheses": [f"[mock] hypothesis produced by {route}."],
        "unverifiableAspects": unverifiable,
        "manualChecks": ["Look up the relevant service logs for this orderId."],
        "confidence": 0.6,
    }


def schema_properties(body: dict) -> dict:
    return (
        body.get("response_format", {})
        .get("json_schema", {})
        .get("schema", {})
        .get("properties", {})
    )


class MockOpenAiHandler(BaseHTTPRequestHandler):
    def read_body(self) -> bytes:
        # Spring's RestClient streams the request with Transfer-Encoding: chunked and no
        # Content-Length, so both framings must be handled.
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            chunks = []
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    self.rfile.readline()  # trailing CRLF after the last chunk
                    return b"".join(chunks)
                chunks.append(self.rfile.read(size))
                self.rfile.readline()  # CRLF after each chunk
        return self.rfile.read(int(self.headers.get("Content-Length", 0)))

    def do_POST(self):
        body = json.loads(self.read_body() or b"{}")
        messages = body.get("messages", [])
        system_content = next((m["content"] for m in messages if m.get("role") == "system"), "")
        user_content = next((m["content"] for m in messages if m.get("role") == "user"), "")
        properties = schema_properties(body)

        if "dataCompleteness" in properties:
            stage, content = "execution", execution_analysis_response(user_content)
        elif "category" in properties:
            stage, content = "classification", failure_classification_response(user_content)
        elif "hypotheses" in properties:
            stage, content = "specialized", specialized_analysis_response(system_content, user_content)
        else:
            # Print the request shape so a wire-format change is easy to diagnose.
            print("[mock-openai] unrecognized request:", json.dumps(body)[:2000])
            self.send_error(400, f"Unrecognized response schema properties: {sorted(properties)}")
            return
        print(f"[mock-openai] stage={stage} schemaProperties={sorted(properties)}")

        response = {
            "model": "mock-model",
            "choices": [{"message": {"role": "assistant", "content": json.dumps(content)}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10},
        }
        payload = json.dumps(response).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):  # quieter default logging
        print("[mock-openai]", *args)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 4000
    mode = "INVALID specialized responses" if INVALID_SPECIALIZED else "valid responses"
    print(f"Mock OpenAI server listening on http://localhost:{port}/v1/chat/completions ({mode})")
    HTTPServer(("localhost", port), MockOpenAiHandler).serve_forever()
