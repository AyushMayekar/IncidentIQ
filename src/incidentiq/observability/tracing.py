
"""LangSmith tracing helper for IncidentIQ.

Tracing is deliberately privacy-first:
- Only allowlisted scalar fields are accepted.
- Development/test environments reject unsafe fields.
- Production drops unsafe fields without interrupting application work.
- Exceptions are re-raised unchanged; only their class name is sent to LangSmith.
- Each operation owns its span completion, and completion is idempotent.
"""

from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Literal, Protocol
from uuid import UUID

import langsmith as ls
from langsmith import Client, trace, tracing_context

from incidentiq.observability.context import bind_context, get_context
from incidentiq.observability.logging import log_event

if TYPE_CHECKING:
    from langsmith.run_trees import RunTree

logger = logging.getLogger("incidentiq.tracing")

RunType = Literal["chain", "tool", "llm", "retriever", "embedding", "prompt", "parser"]

CONTEXT_FIELDS = frozenset(
    {"request_id", "trace_id", "incident_id", "evidence_id", "job_id"}
)

SAFE_INPUT_FIELDS = frozenset(
    {
        "request_method",
        "request_path",
        "job_id",
        "incident_id",
        "evidence_id",
        "evidence_type",
        "parser_name",
        "parser_version",
        "record_count",
        "attempt",
    }
)

SAFE_METADATA_FIELDS = frozenset(
    CONTEXT_FIELDS
    | {
        "parser_name",
        "parser_version",
        "attempt",
        "outcome",
        "record_count",
        "duration_ms",
        "warning_count",
        "evidence_type",
        "agent_id",
        "agent_environment",
        "worker_id",
    }
)

SAFE_OUTPUT_FIELDS = frozenset(
    {
        "outcome",
        "record_count",
        "warning_count",
        "chunk_count",
        "duration_ms",
        "status_code",
        "error_type",
    }
)

MAX_STRING_CHARS = 500
MAX_FIELDS = 32
MAX_PAYLOAD_CHARS = 4_000
_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
_ERROR_TYPE_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_MAX_NAME_CHARS = 80
_MAX_ERROR_TYPE_CHARS = 100
_SCALARS = (str, int, float, bool, type(None))


class UnsafeTraceDataError(ValueError):
    """Raised when trace data violates the allowlists or size limits."""


def _sanitize_fields(
    data: Mapping[str, Any] | None,
    allowed: frozenset[str] | set[str],
    kind: str,
    *,
    strict: bool = True,
) -> dict[str, Any]:
    """Return a new dictionary containing only safe, bounded scalar fields."""
    cleaned: dict[str, Any] = {}

    if not data:
        return cleaned

    total = 0

    for key, value in data.items():
        problem: str | None = None

        if not isinstance(key, str) or key not in allowed:
            problem = "field is not allowlisted"
        elif not isinstance(value, _SCALARS):
            problem = "value must be a scalar"
        elif isinstance(value, float) and not math.isfinite(value):
            problem = "value must be finite"
        elif isinstance(value, str) and len(value) > MAX_STRING_CHARS:
            problem = f"string longer than {MAX_STRING_CHARS} chars"
        elif value is not None and len(cleaned) >= MAX_FIELDS:
            problem = f"more than {MAX_FIELDS} fields"
        elif (
            value is not None
            and total + (len(value) if isinstance(value, str) else 8)
            > MAX_PAYLOAD_CHARS
        ):
            problem = f"payload larger than {MAX_PAYLOAD_CHARS} chars"

        if problem:
            if strict:
                raise UnsafeTraceDataError(
                    f"Unsafe LangSmith {kind} '{str(key)[:60]}': {problem}"
                )

            # Do not log the rejected value.
            log_event(
                logger,
                "tracing.field_rejected",
                f"LangSmith {kind} field rejected ({problem})",
                level=logging.WARNING,
                outcome="dropped",
            )
            continue

        if value is not None:
            total += len(value) if isinstance(value, str) else 8
            cleaned[key] = value

    return cleaned


def _secret(value: Any) -> str | None:
    """Extract a secret value from Pydantic SecretStr or a plain string."""
    getter = getattr(value, "get_secret_value", None)
    value = getter() if callable(getter) else value
    return value or None


def _allow_only(
    allowed: frozenset[str],
    *,
    keep_sdk_keys: bool = False,
):
    """Create a LangSmith client privacy filter."""
    def filter_fields(data: dict) -> dict:
        return {
            key: value
            for key, value in data.items()
            if key in allowed
            or (keep_sdk_keys and isinstance(key, str) and key.startswith("ls_"))
        }

    return filter_fields


def _on_sdk_error(exc: Exception) -> None:
    """Log SDK failures without exposing their potentially sensitive messages."""
    log_event(
        logger,
        "tracing.sdk_error",
        "LangSmith client reported an error",
        level=logging.WARNING,
        error_type=type(exc).__name__,
    )


def _build_client(
    api_key: str,
    endpoint: str | None,
    **overrides: Any,
) -> Client:
    """Build a LangSmith client with an additional privacy-filtering layer."""
    kwargs: dict[str, Any] = {
        "api_key": api_key,
        "api_url": endpoint or None,
        "hide_inputs": _allow_only(SAFE_INPUT_FIELDS),
        "hide_outputs": _allow_only(SAFE_OUTPUT_FIELDS),
        "hide_metadata": _allow_only(
            SAFE_METADATA_FIELDS,
            keep_sdk_keys=True,
        ),
        "tracing_error_callback": _on_sdk_error,
    }
    kwargs.update(overrides)
    return Client(**kwargs)


class TracingSettings(Protocol):
    """The subset of IncidentIQ settings used by this module."""

    langsmith_tracing: bool
    langsmith_api_key: Any
    langsmith_endpoint: str | None
    langsmith_agent_id: str | None
    langsmith_agent_environment: str | None


class Operation:
    """Handle for an active span; safe to use when tracing is disabled."""

    def __init__(
        self,
        tracer: LangSmithTracer,
        name: str,
        run: RunTree | None,
    ) -> None:
        self._tracer = tracer
        self._name = name
        self._run = run
        self._outputs: dict[str, Any] = {}
        self._metadata: dict[str, Any] = {}
        self._failure: str | None = None
        self._started = time.perf_counter()
        self._finished = False

    @property
    def run_id(self) -> UUID | None:
        return self._run.id if self._run is not None else None

    @property
    def active(self) -> bool:
        return self._run is not None and not self._finished

    def set_outputs(self, **outputs: Any) -> None:
        """Record safe output fields."""
        self._outputs.update(
            _sanitize_fields(
                outputs,
                SAFE_OUTPUT_FIELDS,
                "output",
                strict=self._tracer.strict,
            )
        )

    def set_metadata(self, **metadata: Any) -> None:
        """Add safe metadata learned while the operation is running."""
        self._metadata.update(
            _sanitize_fields(
                metadata,
                SAFE_METADATA_FIELDS,
                "metadata",
                strict=self._tracer.strict,
            )
        )

    def fail(self, error_type: str = "HandledFailure") -> None:
        """Mark a handled failure without raising an exception."""
        if (
            not isinstance(error_type, str)
            or len(error_type) > _MAX_ERROR_TYPE_CHARS
            or not _ERROR_TYPE_PATTERN.fullmatch(error_type)
        ):
            if self._tracer.strict:
                raise UnsafeTraceDataError("Invalid handled failure error type")

            error_type = "HandledFailure"

        self._failure = error_type

    def _finish(self, exc: BaseException | None) -> None:
        """Finish the span once, without allowing tracing errors to break work."""
        if self._run is None or self._finished:
            return

        # Set this before calling the SDK. Even if the SDK raises, a second
        # call must not attempt to finish the same run again.
        self._finished = True

        try:
            error = (
                type(exc).__name__
                if exc is not None
                else self._failure
            )

            outputs = dict(self._outputs)

            if error:
                outputs.setdefault("error_type", error)
                outputs.setdefault(
                    "outcome",
                    "cancelled"
                    if exc is not None and not isinstance(exc, Exception)
                    else "failed",
                )
            else:
                outputs.setdefault("outcome", "success")

            outputs.setdefault(
                "duration_ms",
                round((time.perf_counter() - self._started) * 1000),
            )

            safe_outputs = _sanitize_fields(
                outputs,
                SAFE_OUTPUT_FIELDS,
                "output",
                strict=False,
            )

            if self._metadata:
                self._run.add_metadata(
                    self._tracer._compose_metadata(self._metadata)
                )

            self._run.end(outputs=safe_outputs, error=error)

        except Exception as e:
            log_event(
                logger,
                "tracing.finish_failed",
                f"Could not finish LangSmith span '{self._name}'",
                level=logging.WARNING,
                error_type=type(e).__name__,
            )


class LangSmithTracer:
    """Owns the LangSmith client and creates sanitized, correlated spans."""

    def __init__(
        self,
        settings: TracingSettings,
        *,
        client: Client | None = None,
        strict: bool | None = None,
    ) -> None:
        self.enabled = bool(settings.langsmith_tracing)
        self.agent_id = settings.langsmith_agent_id or None
        self.agent_env = settings.langsmith_agent_environment or None

        self.strict = (
            strict
            if strict is not None
            else (self.agent_env or "").lower() != "production"
        )

        self._client: Client | None = None
        self._address: Any = None

        if not self.enabled:
            return

        api_key = _secret(settings.langsmith_api_key)

        if not api_key and client is None:
            raise ValueError(
                "LangSmith tracing enabled but API key is missing."
            )

        if bool(self.agent_id) != bool(self.agent_env):
            raise ValueError(
                "Set both LANGSMITH_AGENT_ID and "
                "LANGSMITH_AGENT_ENVIRONMENT, or neither."
            )

        if self.agent_id and self.agent_env:
            self._address = ls.agent_address(
                self.agent_id,
                self.agent_env,
            )

        self._client = client or _build_client(
            api_key or "",
            settings.langsmith_endpoint,
        )

    @contextmanager
    def operation(
        self,
        name: str,
        *,
        inputs: Mapping[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
        run_type: RunType = "chain",
        root: bool = False,
        flush: bool = False,
    ) -> Iterator[Operation]:
        """Open a span or an independent root trace."""
        if (
            not isinstance(name, str)
            or len(name) > _MAX_NAME_CHARS
            or not _NAME_PATTERN.fullmatch(name)
        ):
            if self.strict:
                raise UnsafeTraceDataError(
                    "Operation name must look like 'evidence.parse'"
                )

            # Don't send malformed names to LangSmith.
            name = "incidentiq.operation"

        safe_inputs = _sanitize_fields(
            inputs,
            SAFE_INPUT_FIELDS,
            "input",
            strict=self.strict,
        )
        safe_meta = _sanitize_fields(
            metadata,
            SAFE_METADATA_FIELDS,
            "metadata",
            strict=self.strict,
        )

        run: RunTree | None = None
        stack = ExitStack()

        if self._client is not None:
            try:
                stack.enter_context(
                    tracing_context(
                        enabled=True,
                        client=self._client,
                        address=self._address,
                    )
                )

                run = stack.enter_context(
                    trace(
                        name,
                        run_type=run_type,
                        inputs=safe_inputs,
                        metadata=self._compose_metadata(safe_meta),
                        client=self._client,
                        parent="ignore" if root else None,
                    )
                )

            except Exception as e:
                run = None
                self._close(stack)

                log_event(
                    logger,
                    "tracing.start_failed",
                    f"Could not start LangSmith span '{name}'",
                    level=logging.WARNING,
                    error_type=type(e).__name__,
                )

        op = Operation(self, name, run)

        if run is None:
            try:
                yield op
            finally:
                if flush:
                    self.flush()
            return

        try:
            with bind_context(trace_id=str(run.trace_id)):
                # trace_id becomes available only after LangSmith creates
                # the run. Add it now, alongside authoritative context IDs.
                run.add_metadata(self._compose_metadata(safe_meta))
                yield op

        except BaseException as exc:
            op._finish(exc)
            raise

        else:
            op._finish(None)

        finally:
            # Exit without passing the original exception. We already ended
            # the run with sanitized error information above. Passing the
            # original exception here could expose its message/traceback.
            self._close(stack)

            if flush:
                self.flush()

    def _compose_metadata(
        self,
        caller_metadata: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Caller metadata with actual context and routing values taking priority."""
        meta = dict(caller_metadata)
        meta.update(get_context(include_none=False))

        if self.agent_id:
            meta["agent_id"] = self.agent_id

        if self.agent_env:
            meta["agent_environment"] = self.agent_env

        return _sanitize_fields(
            meta,
            SAFE_METADATA_FIELDS,
            "metadata",
            strict=False,
        )

    @staticmethod
    def _close(stack: ExitStack) -> None:
        try:
            stack.close()
        except Exception as e:
            log_event(
                logger,
                "tracing.close_failed",
                "LangSmith span close failed",
                level=logging.WARNING,
                error_type=type(e).__name__,
            )

    def flush(self, timeout: float | None = 10.0) -> None:
        """Wait for queued traces to be sent."""
        if self._client is None:
            return

        try:
            self._client.flush(timeout=timeout)
        except Exception as e:
            log_event(
                logger,
                "tracing.flush_failed",
                "LangSmith flush failed",
                level=logging.WARNING,
                error_type=type(e).__name__,
            )

    def shutdown(self, timeout: float | None = 10.0) -> None:
        """Flush and stop the client's background threads."""
        client, self._client = self._client, None

        if client is None:
            return

        try:
            client.cleanup(timeout=timeout)
        except Exception as e:
            log_event(
                logger,
                "tracing.shutdown_failed",
                "LangSmith shutdown failed",
                level=logging.WARNING,
                error_type=type(e).__name__,
            )


@lru_cache(maxsize=1)
def get_tracer() -> LangSmithTracer:
    from incidentiq.config import get_settings

    return LangSmithTracer(get_settings())


def reset_tracer() -> None:
    """Clear the cached tracer."""
    get_tracer.cache_clear()


def trace_operation(
    name: str,
    *,
    inputs: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    run_type: RunType = "chain",
    root: bool = False,
    flush: bool = False,
):
    """Use the shared tracer to open an operation."""
    return get_tracer().operation(
        name,
        inputs=inputs,
        metadata=metadata,
        run_type=run_type,
        root=root,
        flush=flush,
    )


def flush_traces(timeout: float | None = 10.0) -> None:
    get_tracer().flush(timeout)


def shutdown_tracing(timeout: float | None = 10.0) -> None:
    get_tracer().shutdown(timeout)
