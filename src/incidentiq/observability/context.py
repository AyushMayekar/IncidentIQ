
"""Correlation identifiers carried through an operation via ContextVars.

Why ContextVars: each asyncio task and each thread gets its own view of the
variables, so concurrent requests/jobs never see each other's IDs. Values set
inside ``bind_context`` are restored on exit, so scopes nest naturally.

Crossing boundaries
-------------------
* asyncio: ``asyncio.create_task`` and ``asyncio.to_thread`` copy the current
  context automatically. ``loop.run_in_executor`` does NOT - use
  ``wrap_with_context`` for that.
* ThreadPoolExecutor: worker threads do NOT inherit context. Submit with
  ``submit_with_context(executor, fn, ...)``. Each invocation gets its own
  independent copy of the captured context.
* Processes: ContextVars are not shared. Pass ``get_context()`` as a plain
  dictionary argument to the child and re-bind it there. Drop ``trace_id``
  unless LangSmith trace propagation is explicitly implemented.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import Executor, Future
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from uuid import UUID

request_id_var: ContextVar[str | None] = ContextVar(
    "request_id", default=None
)
trace_id_var: ContextVar[str | None] = ContextVar(
    "trace_id", default=None
)
incident_id_var: ContextVar[str | None] = ContextVar(
    "incident_id", default=None
)
evidence_id_var: ContextVar[str | None] = ContextVar(
    "evidence_id", default=None
)
job_id_var: ContextVar[str | None] = ContextVar(
    "job_id", default=None
)

CONTEXT_VARS: dict[str, ContextVar[str | None]] = {
    "request_id": request_id_var,
    "trace_id": trace_id_var,
    "incident_id": incident_id_var,
    "evidence_id": evidence_id_var,
    "job_id": job_id_var,
}


def get_context(
    *,
    include_none: bool = True,
) -> dict[str, str | None]:
    """Return IDs bound to the current operation."""
    values = {
        name: var.get()
        for name, var in CONTEXT_VARS.items()
    }

    if include_none:
        return values

    return {
        name: value
        for name, value in values.items()
        if value is not None
    }


@contextmanager
def bind_context(
    **values: str | UUID | None,
) -> Iterator[None]:
    """Temporarily bind IDs to the current task/thread.

    Unknown field names raise ValueError before anything is changed.
    None values are ignored.
    Non-string values are converted using str().
    Previous values are restored on exit, even on error.
    """
    unknown = values.keys() - CONTEXT_VARS.keys()

    if unknown:
        raise ValueError(
            f"Unknown context field(s): {', '.join(sorted(unknown))}"
        )

    tokens = []

    try:
        for name, value in values.items():
            if value is not None:
                var = CONTEXT_VARS[name]
                tokens.append((var, var.set(str(value))))

        yield

    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def wrap_with_context[**P, T](
    fn: Callable[P, T],
) -> Callable[P, T]:
    """Capture the current context and run fn inside an independent copy.

    The returned callable can safely be reused across multiple threads.
    Each invocation receives its own copy of the captured context.
    """
    captured = copy_context()

    def runner(
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        return captured.copy().run(
            fn,
            *args,
            **kwargs,
        )

    return runner


def submit_with_context[**P, T](
    executor: Executor,
    fn: Callable[P, T],
    /,
    *args: P.args,
    **kwargs: P.kwargs,
) -> Future[T]:
    """Submit fn to an executor with the caller's current context."""
    return executor.submit(
        wrap_with_context(fn),
        *args,
        **kwargs,
    )