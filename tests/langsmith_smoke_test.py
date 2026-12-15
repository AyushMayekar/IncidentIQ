"""Send one synthetic trace to your LangSmith agent (Local environment).

Run:  uv run python scripts/langsmith_smoke_test.py
Needs LANGSMITH_API_KEY, LANGSMITH_ENDPOINT, LANGSMITH_AGENT_ID, LANGSMITH_AGENT_ENVIRONMENT in the env.
Verify: LangSmith -> agent "incidentiq" -> Local -> trace "evidence.process" with 3 children; the
"evidence.persist" child shows error "RuntimeError" and no message text.
"""
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from dotenv import load_dotenv

from incidentiq.observability import (
    LangSmithTracer, bind_context, log_event, setup_logging, submit_with_context,
)

load_dotenv()
settings = SimpleNamespace(
    langsmith_tracing=True,
    langsmith_api_key=os.environ["LANGSMITH_API_KEY"],
    langsmith_endpoint=os.environ.get("LANGSMITH_ENDPOINT"),
    langsmith_agent_id=os.environ["LANGSMITH_AGENT_ID"],
    langsmith_agent_environment=os.environ["LANGSMITH_AGENT_ENVIRONMENT"],
)
setup_logging(service="smoke", log_dir="logs")
log = logging.getLogger("smoke")
tracer = LangSmithTracer(settings)


def parse_chunk(n: int) -> int:
    with tracer.operation("evidence.parse", inputs={"parser_name": "syslog"}) as op:
        op.set_outputs(record_count=n)
        return n


with bind_context(request_id="req-smoke-1", incident_id="inc-1001", evidence_id="ev-2002", job_id="job-3003"):
    with tracer.operation("evidence.process", root=True, inputs={"evidence_type": "log"},
                          metadata={"attempt": 1}) as root:
        log_event(log, "evidence.job.started", attempt=1)
        with ThreadPoolExecutor(max_workers=2) as pool:
            total = sum(f.result() for f in [submit_with_context(pool, parse_chunk, n) for n in (10, 20)])
        root.set_outputs(record_count=total, warning_count=0)
        try:
            with tracer.operation("evidence.persist"):
                raise RuntimeError("synthetic failure: this text must NOT appear in LangSmith")
        except RuntimeError:
            log_event(log, "evidence.processing.failed", level=logging.ERROR, exc_info=True, outcome="failed")
            root.set_outputs(outcome="partial")

tracer.shutdown()
print("done - check LangSmith Local environment")
