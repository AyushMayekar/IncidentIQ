# scripts/test_langsmith_tracing.py

import os
from incidentiq.observability.tracing import get_tracer

class FakeParseError(Exception):
    pass

def parse_evidence(eid: str):
    """Simulated parser."""
    if eid == "bad_evidence":
        raise FakeParseError("Unable to parse")
    return {"count": 42}

def main():
    # Load environment or .env as needed.
    tracer = get_tracer()
    if not tracer.enabled or tracer.client is None:
        print("Tracing disabled or client not configured.")
        return 1

    print(f"Tracer enabled: {tracer.enabled}, Client: {type(tracer.client).__name__}")

    # Test 1: Successful parse
    ev_id = "evid_001"
    with tracer.operation(
        name="parse_evidence",
        inputs={"evidence_id": ev_id, "evidence_type": "pdf", "job_id": "job1"},
        metadata={"parser_name": "pdf", "parser_version": "1.0"}
    ) as run:
        try:
            result = parse_evidence(ev_id)
            # End run with outputs on success
            run.end(outputs={"outcome": "success", "record_count": result["count"]})
            print("Parse succeeded")
        except FakeParseError:
            run.end(outputs={"outcome": "failed", "warning_count": 1})
            print("Parse failed unexpectedly")

    # Test 2: Failed parse
    ev_id = "bad_evidence"
    with tracer.operation(
        name="parse_evidence",
        inputs={"evidence_id": ev_id, "evidence_type": "pdf", "job_id": "job2"},
        metadata={"parser_name": "pdf", "parser_version": "1.0"},
        suppress_exception_details=True
    ) as run:
        try:
            result = parse_evidence(ev_id)
            run.end(outputs={"outcome": "success", "record_count": result["count"]})
        except FakeParseError:
            run.end(outputs={"outcome": "failed", "warning_count": 1})
            print("Parse failed as expected")

    tracer.client.flush()
    print("Traces flushed. Check LangSmith project 'incidentiq' for runs 'parse_evidence'.")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
