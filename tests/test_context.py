import asyncio
from concurrent.futures import ThreadPoolExecutor

from threading import Barrier

import pytest

from incidentiq.observability.context import (
    bind_context,
    get_context,
    submit_with_context,
    wrap_with_context,
)


def test_defaults_are_none():
    assert set(get_context().values()) == {None}
    assert get_context(include_none=False) == {}


def test_nested_scopes_restore_previous_values():
    with bind_context(request_id="req-1", incident_id="inc-1"):
        with bind_context(incident_id="inc-2", job_id="job-1"):
            assert get_context(include_none=False) == {
                "request_id": "req-1",
                "incident_id": "inc-2",
                "job_id": "job-1",
            }
        assert get_context(include_none=False) == {"request_id": "req-1", "incident_id": "inc-1"}
    assert get_context(include_none=False) == {}


def test_none_is_ignored_and_restores_on_error():
    with pytest.raises(RuntimeError):
        with bind_context(job_id="job-1"):
            with bind_context(job_id=None):
                assert get_context()["job_id"] == "job-1"
            raise RuntimeError
    assert get_context()["job_id"] is None


def test_unknown_field_rejected_without_partial_binding():
    with pytest.raises(ValueError):
        with bind_context(job_id="job-1", nope="x"):
            pass
    assert get_context()["job_id"] is None


def test_async_tasks_are_isolated():
    async def work(job: str) -> str | None:
        with bind_context(job_id=job):
            await asyncio.sleep(0.01)
            return get_context()["job_id"]

    async def main():
        return await asyncio.gather(*(work(f"job-{i}") for i in range(20)))

    assert asyncio.run(main()) == [f"job-{i}" for i in range(20)]


def test_thread_pool_needs_submit_with_context():
    with ThreadPoolExecutor(max_workers=2) as pool, bind_context(request_id="req-9"):
        assert pool.submit(get_context).result()["request_id"] is None  # plain submit loses it
        assert submit_with_context(pool, get_context).result()["request_id"] == "req-9"
        assert pool.submit(wrap_with_context(get_context)).result()["request_id"] == "req-9"


def test_pool_threads_do_not_leak_between_tasks():
    with ThreadPoolExecutor(max_workers=1) as pool:
        with bind_context(job_id="job-a"):
            assert submit_with_context(pool, get_context).result()["job_id"] == "job-a"
        with bind_context(job_id="job-b"):
            assert submit_with_context(pool, get_context).result()["job_id"] == "job-b"
        assert submit_with_context(pool, get_context).result()["job_id"] is None

def test_same_wrapper_can_run_concurrently():
    barrier = Barrier(2)

    def read_context():
        barrier.wait(timeout=5)
        return get_context()["request_id"]

    with bind_context(request_id="shared-request"):
        wrapped = wrap_with_context(read_context)

    with ThreadPoolExecutor(max_workers=2) as executor:
        future1 = executor.submit(wrapped)
        future2 = executor.submit(wrapped)

        assert future1.result(timeout=10) == "shared-request"
        assert future2.result(timeout=10) == "shared-request"