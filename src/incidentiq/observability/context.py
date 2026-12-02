from contextvars import ContextVar, copy_context
from contextlib import contextmanager
from typing import Iterator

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


CONTEXT_VARS = {
    "request_id": request_id_var,
    "trace_id": trace_id_var,
    "incident_id": incident_id_var,
    "evidence_id": evidence_id_var,
    "job_id": job_id_var,
}


def get_context() -> dict[str, str | None]:
    """Return the IDs associated with the current operation."""
    return {
        name: variable.get()
        for name, variable in CONTEXT_VARS.items()
    }


@contextmanager
def bind_context(**values: str) -> Iterator[None]:
    """Temporarily attach IDs to the current operation."""
    tokens = []

    try:
        for name, value in values.items():
            if name not in CONTEXT_VARS:
                raise ValueError(f"Unknown context field: {name}")

            if value is not None:
                token = CONTEXT_VARS[name].set(value)
                tokens.append((CONTEXT_VARS[name], token))

        yield

    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)

def submit_with_context(executor, fn, *args, **kwargs):
    context = copy_context()

    return executor.submit(
        context.run,
        fn,
        *args,
        **kwargs,
    )