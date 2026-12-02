# incidentiq/observability/tracing.py

import logging
import langsmith as ls
from contextlib import contextmanager
from typing import Any, Dict, Iterator

from langsmith import Client, trace, tracing_context
from incidentiq.config import Settings, get_settings
from incidentiq.observability.context import bind_context, get_context
from functools import lru_cache

logger = logging.getLogger("incidentiq.tracing")

# Whitelists for inputs, metadata, and outputs:
SAFE_INPUT_FIELDS = {"request_method", "request_path", "job_id",
                        "incident_id", "evidence_id", "evidence_type", "record_count"}
SAFE_METADATA_FIELDS = {"parser_name", "parser_version", "attempt",
                        "outcome", "record_count", "duration_ms", "warning_count", 
                        "evidence_type", "agent_id", "agent_environment"}
SAFE_OUTPUT_FIELDS = {"outcome", "record_count", "warning_count", "duration_ms"}

def _sanitize_fields(data: Dict[str, Any], allowed: set, kind: str) -> Dict[str, Any]:
    """
    Return a new dict containing only keys in `allowed` with scalar values <= 500 chars.
    Raise ValueError if disallowed keys or values are encountered.
    """
    for key in data:
        if key not in allowed:
            raise ValueError(f"Unsafe LangSmith {kind} field: {key}")
    cleaned = {}
    for key, value in data.items():
        if not isinstance(value, (str, int, float, bool, type(None))):
            raise ValueError(f"LangSmith {kind} '{key}' must be scalar.")
        if isinstance(value, str) and len(value) > 500:
            raise ValueError(f"LangSmith {kind} '{key}' is too long.")
        if value is not None:
            cleaned[key] = value
    return cleaned

@lru_cache(maxsize=1)
def get_tracer() -> "LangSmithTracer":
    return LangSmithTracer(get_settings())

class LangSmithTracer:
    def __init__(self, settings: Settings):
        self.enabled = settings.langsmith_tracing
        self.api_key = settings.langsmith_api_key
        self.agent_id = settings.langsmith_agent_id
        self.agent_env = settings.langsmith_agent_environment

        self.client = None
        if self.enabled:
            if not self.api_key:
                raise ValueError("LangSmith tracing enabled but API key is missing.")
            # Create LangSmith client with privacy filters
            self.client = Client(
                api_key=self.api_key,
                api_url=settings.langsmith_endpoint,
                # hide_metadata could remove fields not in SAFE_METADATA_FIELDS
                hide_metadata=lambda meta: {k:v for k,v in meta.items() if k in SAFE_METADATA_FIELDS}
            )

    @contextmanager
    def operation(
        self,
        name: str,
        inputs: Dict[str, Any],
        metadata: Dict[str, Any] = None,
        suppress_exception_details: bool = False,
    ) -> Iterator:
        """
        Context manager to create a LangSmith run. 
        Example usage:
        
            with tracer.operation("parse", inputs={"file_id": id}, metadata={"parser_name": "pdf"}) as run:
                result = do_parsing(...)
                run.end(outputs={"outcome": "success", "record_count": result.count})
        """
        if not self.enabled or self.client is None:
            # Tracing disabled, do nothing.
            yield None
            return

        # Sanitize inputs/metadata against our allow-lists.
        safe_inputs = _sanitize_fields(inputs, SAFE_INPUT_FIELDS, "input")
        safe_meta = {}
        if metadata:
            safe_meta = _sanitize_fields(metadata, SAFE_METADATA_FIELDS, "metadata")
        # Add context identifiers (request_id, trace_id, etc.) from incidentiq.context
        safe_meta.update({k: v for k, v in get_context().items() if v is not None})
        if self.agent_id:
            safe_meta["agent_id"] = self.agent_id
        if self.agent_env:
            safe_meta["agent_environment"] = self.agent_env

        # Start the LangSmith trace.
        with tracing_context(
            enabled=True,
            client=self.client,
            address=ls.agent_address(
                self.agent_id,
                self.agent_env,
            ),
        ):
            with trace(
                name=name,
                run_type="chain",
                inputs=safe_inputs,
                metadata=safe_meta,
                client=self.client,
            ) as run:

                ctx = get_context()

                if ctx.get("trace_id") is None and run is not None:
                    with bind_context(trace_id=str(run.id)):
                        yield run
                else:
                    yield run
        try:
            self.client.flush()
        except Exception as e:
            logger.error(f"LangSmith flush failed: {e}")
