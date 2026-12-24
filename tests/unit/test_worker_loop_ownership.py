"""Inject a failed poll without opening sockets, databases or provider clients."""

import asyncio
import selectors
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock

from billiard.exceptions import SoftTimeLimitExceeded

from apps.worker.runtime import WorkerRuntime


class _Poll(selectors.SelectSelector):
    fault: BaseException | None = None

    def select(self, timeout=None):
        if self.fault is not None:
            fault, self.fault = self.fault, None
            raise fault
        if timeout is None:
            raise AssertionError("unexpected external wait")
        return []


class _LocalLoop(asyncio.SelectorEventLoop):
    # Single-threaded tests need no socket pair for cross-thread notifications.
    def _make_self_pipe(self):
        pass

    def _close_self_pipe(self):
        pass


class TestWorkerLoopOwnership(TestCase):
    def setUp(self):
        self.poll = _Poll()
        self.loop = _LocalLoop(selector=self.poll)
        self.worker = WorkerRuntime()
        self.worker._loop = self.loop
        self.worker._ensure_database_async = AsyncMock(return_value=object())
        self.settings = SimpleNamespace(workspace_quotas=None, workspace_rls_enabled=False)

    def tearDown(self):
        # Only the test harness may finish the synthetic pending work.
        self.poll.fault = None
        try:
            if pending := asyncio.all_tasks(self.loop):
                self.loop.run_until_complete(asyncio.wait(pending))
        finally:
            self.loop.close()

    def test_poll_error_quarantines_root_and_pending_dispatch(self):
        fault = OSError("failed poll")
        events = []

        async def charge():
            events.append("sent")
            self.poll.fault = fault
            await asyncio.sleep(0)
            events.append("settled")

        async def first(_factory):
            await asyncio.create_task(charge())

        with self.assertRaises(OSError) as caught:
            self.worker.run(first, settings=self.settings)
        self.assertIs(caught.exception, fault)
        pending = asyncio.all_tasks(self.loop)
        self.assertEqual(len(pending), 2)
        second = AsyncMock()
        with self.assertRaisesRegex(RuntimeError, "retire"):
            self.worker.run(second, settings=self.settings)
        with self.assertRaisesRegex(RuntimeError, "retire"):
            self.worker.initialize(self.settings)
        self.worker.shutdown()
        with self.assertRaisesRegex(RuntimeError, "retire"):
            self.worker.run(second, settings=self.settings)
        second.assert_not_called()
        self.assertEqual(events, ["sent"])
        self.assertFalse(self.loop.is_closed())
        self.assertEqual(asyncio.all_tasks(self.loop), pending)
        self.assertFalse(any(task.cancelling() for task in pending))

    def test_poll_failure_after_initializer_returns_still_blocks_reuse(self):
        fault = OSError("failed before completion callback")

        async def initialize(_settings):
            self.poll.fault = fault
            return object()

        self.worker._ensure_database_async = initialize
        with self.assertRaises(OSError) as caught:
            self.worker.initialize(self.settings)
        self.assertIs(caught.exception, fault)
        self.assertFalse(asyncio.all_tasks(self.loop))
        with self.assertRaisesRegex(RuntimeError, "retire"):
            self.worker.run(AsyncMock(), settings=self.settings)

    def test_job_oserror_preserves_reuse(self):
        fault = OSError("ordinary task failure")
        with self.assertRaises(OSError) as caught:
            self.worker.run(AsyncMock(side_effect=fault), settings=self.settings)
        self.assertIs(caught.exception, fault)
        self.assertEqual(self.worker.run(AsyncMock(return_value=42), settings=self.settings), 42)
        self.assertIs(self.worker.loop, self.loop)
        self.assertFalse(asyncio.all_tasks(self.loop))

    def test_nested_entry_never_queues_a_callback(self):
        nested = AsyncMock()

        async def job(_factory):
            with self.assertRaisesRegex(RuntimeError, "synchronous"):
                self.worker.run(nested, settings=self.settings)
            await asyncio.sleep(0)

        self.worker.run(job, settings=self.settings)
        self.worker.run(AsyncMock(return_value=True), settings=self.settings)
        nested.assert_not_called()

    def test_stop_between_callbacks_quarantines_pending_task(self):
        async def stop(_factory):
            self.loop.stop()
            await asyncio.sleep(0)

        with self.assertRaisesRegex(RuntimeError, "stopped"):
            self.worker.run(stop, settings=self.settings)
        with self.assertRaisesRegex(RuntimeError, "retire"):
            self.worker.run(AsyncMock(), settings=self.settings)
        self.assertEqual(len(asyncio.all_tasks(self.loop)), 1)

    def test_soft_limit_in_poll_does_not_resume_work_on_the_next_job(self):
        limit = SoftTimeLimitExceeded()
        events = []

        async def first(_factory):
            events.append("started")
            self.poll.fault = limit
            await asyncio.sleep(0)
            events.append("resumed")

        with self.assertRaises(SoftTimeLimitExceeded) as caught:
            self.worker.run(first, settings=self.settings)
        self.assertIs(caught.exception, limit)
        self.worker.shutdown()
        with self.assertRaisesRegex(RuntimeError, "retire"):
            self.worker.run(AsyncMock(), settings=self.settings)
        self.assertEqual(events, ["started"])

    def test_concurrent_callers_are_rejected_before_scheduling(self):
        rejected = AsyncMock()

        async def first(_factory):
            with ThreadPoolExecutor(max_workers=1) as other:
                for method, args, kwargs in [
                    (self.worker.run, (rejected,), {"settings": self.settings}),
                    (self.worker.initialize, (self.settings,), {}),
                    (self.worker.shutdown, (), {}),
                ]:
                    with self.assertRaisesRegex(RuntimeError, "already in use"):
                        other.submit(method, *args, **kwargs).result(timeout=5)
            await asyncio.sleep(0)
            return 1

        self.assertEqual(self.worker.run(first, settings=self.settings), 1)
        second = AsyncMock(return_value=2)
        self.assertEqual(self.worker.run(second, settings=self.settings), 2)
        rejected.assert_not_called()
        self.assertEqual(self.worker.tasks_executed, 2)
        self.assertFalse(asyncio.all_tasks(self.loop))
