"""Offline checks using the native request builder and response parser."""

import asyncio
import sqlite3
import unittest
from contextlib import asynccontextmanager, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from scripts.eval4_gateway import EvaluationGateway, EvaluationLedger, IncompleteAttempt

HOST = "ws-unit42.cn-beijing.maas.aliyuncs.com"
KEY = "synthetic-only-fixture"


class _GatewayFixture(unittest.IsolatedAsyncioTestCase):
    path: Path

    def setUp(self):
        self.calls = []
        self.response = {
            "choices": [{"message": {"content": "synthetic reply"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 7, "total_tokens": 47},
        }
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.start_patch = patch(
            "packages.model_gateway.adapters.openai_compatible.adapter.guarded_http_client",
            self.transport,
        )
        self.start_patch.start()
        self.addCleanup(self.start_patch.stop)

    @asynccontextmanager
    async def transport(self, provider, base_url, timeout, **kwargs):
        yield SimpleNamespace(client=self, base_url=base_url)

    @asynccontextmanager
    async def stream(self, method, url, *, headers, json):
        self.calls.append((method, url, json))
        if len(self.calls) == 4:
            self.entered.set()
        await self.release.wait()
        if self.response is None:
            raise httpx.ReadTimeout("synthetic timeout")
        yield httpx.Response(200, json=self.response)

    def gateway(self):
        return EvaluationGateway(HOST, KEY, self.path)

    def rows(self):
        with closing(sqlite3.connect(self.path / "eval4.sqlite3")) as db:
            return db.execute("SELECT status,reserved_fen,cost_cny FROM attempts").fetchall()


class MemoryGatewayTests(_GatewayFixture):
    def setUp(self):
        super().setUp()
        self.path = Path(".")
        # Keep this test's database alive across gateway close/reopen.
        connect = sqlite3.connect
        uri = f"file:eval4-{id(self)}?mode=memory&cache=shared"
        keeper = connect(uri, uri=True)
        self.addCleanup(keeper.close)

        def open_memory(path):
            self.assertEqual(path, self.path / "eval4.sqlite3")
            return connect(uri, uri=True)

        self.enterContext(patch("scripts.eval4_gateway.sqlite3.connect", open_memory))

    async def test_only_explicit_stop_settles(self):
        choice = self.response["choices"][0]
        reasons = (
            {},
            {"finish_reason": None},
            {"finish_reason": "length"},
            {"finish_reason": "STOP"},
            {"finish_reason": ""},
        )
        async with self.gateway() as g:
            for i, fields in enumerate(reasons):
                with self.subTest(fields=fields):
                    self.response["choices"] = [{"message": choice["message"], **fields}]
                    with self.assertRaises(IncompleteAttempt):
                        await g.ask(str(i), "s", "u")
        self.assertEqual(self.rows(), [("RESERVED_OR_UNKNOWN", 5, None)] * len(reasons))
        self.response["choices"] = [choice]
        async with self.gateway() as g:
            for i in range(len(reasons)):
                with self.assertRaisesRegex(ValueError, "Duplicate"):
                    await g.ask(str(i), "s", "u")
            await g.ask("complete", "s", "u")
        self.assertEqual(len(self.calls), len(reasons) + 1)
        self.assertCountEqual(
            self.rows(),
            [("RESERVED_OR_UNKNOWN", 5, None)] * len(reasons)
            + [("SETTLED_ESTIMATE", 5, "0.000136")],
        )


class GatewayTests(_GatewayFixture):
    def setUp(self):
        super().setUp()
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)

    async def test_native_request_and_privacy(self):
        async with self.gateway() as g:
            result = await g.ask("private-id", "secret-system", "private-user")
            await g.ask("second", "s", "u", thinking=True, max_tokens=1024)
        self.assertEqual(len(self.calls), 2)
        method, url, body = self.calls[0]
        self.assertEqual(
            (method, url), ("POST", f"https://{HOST}/compatible-mode/v1/chat/completions")
        )
        self.assertEqual(body["model"], "deepseek-v4.1-flash-1214")
        self.assertIs(body["enable_thinking"], False)
        self.assertIs(body["stream"], False)
        self.assertEqual(body["max_tokens"], 512)
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
        self.assertIs(self.calls[1][2]["enable_thinking"], True)
        self.assertEqual(self.calls[1][2]["max_tokens"], 1024)
        self.assertGreaterEqual(result.pop("latency_ms"), 0)
        self.assertEqual(
            result,
            dict(
                text="synthetic reply",
                input_tokens=40,
                output_tokens=7,
                first_text_ms=None,
                cost_cny="0.000136",
            ),
        )
        self.assertEqual(self.rows(), [("SETTLED_ESTIMATE", 5, "0.000136")] * 2)
        for file in self.path.iterdir():
            for value in (KEY, "secret-system", "private-user", "private-id", "synthetic reply"):
                self.assertNotIn(value.encode(), file.read_bytes())

    async def test_extended_limit_requires_opt_in_and_shares_budget(self):
        async with EvaluationGateway(HOST, KEY, self.path, extended=True) as gateway:
            await gateway.ask("long", "s", "u", thinking=True, max_tokens=3072)
            with self.assertRaises(ValueError):
                await gateway.ask("excess", "s", "u", max_tokens=3073)
        with EvaluationLedger(self.path) as ledger:
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                ledger.reserve("long", input_bytes=10, max_tokens=512)
        self.assertEqual(self.calls[0][2]["max_tokens"], 3072)
        self.assertEqual(self.rows(), [("SETTLED_ESTIMATE", 5, "0.000136")])

    async def test_bounds_before_dispatch(self):
        for host in (
            "dashscope.aliyuncs.com",
            HOST + ".invalid",
            HOST + ":443",
            HOST + "/",
            HOST.upper(),
            HOST + "\n",
            "https://" + HOST,
            "ws-.cn-beijing.maas.aliyuncs.com",
        ):
            with self.assertRaises(ValueError):
                EvaluationGateway(host, KEY, self.path)
        async with self.gateway() as g:
            for n in (0, -1, True, 1.0, 1025):
                with self.assertRaises(ValueError):
                    await g.ask("b", "s", "u", max_tokens=n)
            with self.assertRaises(ValueError):
                await g.ask("b", "s", "u", thinking=1)
            with self.assertRaises(ValueError):
                await g.ask("b", "x", "字" * 2000)
            with patch(
                "scripts.eval4_gateway.ContextBudgetPolicy.admit",
                return_value=SimpleNamespace(messages=()),
            ):
                with self.assertRaises(ValueError):
                    await g.ask("b", "s", "u")
            self.assertFalse(self.rows())
            await g.ask("b", "字", "字" * 1999)
        self.assertEqual(len(self.calls), 1)

    async def test_failure_never_retried_or_refunded(self):
        self.response = None
        async with self.gateway() as g:
            with self.assertRaisesRegex(RuntimeError, "generation failed"):
                await g.ask("timeout", "s", "u")
        async with self.gateway() as g:
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                await g.ask("timeout", "s", "different")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.rows(), [("RESERVED_OR_UNKNOWN", 5, None)])

    async def test_four_in_flight_and_cancel(self):
        self.release.clear()
        async with self.gateway() as g:
            jobs = [asyncio.create_task(g.ask(str(i), "s", "u")) for i in range(4)]
            try:
                await asyncio.wait_for(self.entered.wait(), 3)
                self.assertEqual(self.rows(), [("RESERVED_OR_UNKNOWN", 5, None)] * 4)
                with self.assertRaisesRegex(ValueError, "Duplicate"):
                    await g.ask("0", "s", "u")
                jobs[0].cancel()
            finally:
                self.release.set()
                results = await asyncio.gather(*jobs, return_exceptions=True)
        self.assertIsInstance(results[0], asyncio.CancelledError)
        self.assertEqual(sum(isinstance(r, dict) for r in results), 3)
        async with self.gateway() as reopened:
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                await reopened.ask("0", "s", "u")
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.rows().count(("RESERVED_OR_UNKNOWN", 5, None)), 1)

    async def test_gross_cap_after_restart(self):
        async with self.gateway() as g:
            await g.ask("first", "s", "u")
        with closing(sqlite3.connect(self.path / "eval4.sqlite3")) as db, db:
            db.executemany(
                "INSERT INTO attempts(request_hash,reserved_fen) VALUES (?,5)",
                [(str(i),) for i in range(848)],
            )
        with EvaluationLedger(self.path) as worker:
            worker.reserve("last", input_bytes=6000, max_tokens=1024)
            self.assertEqual(
                worker.settle("last", input_tokens=6000, output_tokens=1024), "0.020192"
            )
            with self.assertRaisesRegex(RuntimeError, "budget exhausted"):
                worker.reserve("blocked", input_bytes=1, max_tokens=1)
        async with self.gateway() as g:
            with self.assertRaisesRegex(RuntimeError, "budget exhausted"):
                await g.ask("blocked", "s", "u")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(sum(row[1] for row in self.rows()), 4250)

    async def test_worker_and_gateway_share_identity_and_reservations(self):
        with EvaluationLedger(self.path) as worker, EvaluationLedger(self.path) as other:
            worker.reserve("worker-private", input_bytes=10, max_tokens=8)
            self.assertEqual(self.rows(), [("RESERVED_OR_UNKNOWN", 5, None)])
            with self.assertRaises(ValueError):
                other.settle("worker-private", input_tokens=5, output_tokens=3)
            async with self.gateway() as g:
                with self.assertRaisesRegex(ValueError, "Duplicate"):
                    await g.ask("worker-private", "s", "u")
                await g.ask("gateway", "s", "u")
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                worker.reserve("gateway", input_bytes=1, max_tokens=1)
            self.assertEqual(
                worker.settle("worker-private", input_tokens=5, output_tokens=3), "0.000034"
            )
            with self.assertRaises(ValueError):
                worker.settle("worker-private", input_tokens=9, output_tokens=8)
        self.assertEqual(len(self.calls), 1)
        self.assertCountEqual(
            self.rows(), [("SETTLED_ESTIMATE", 5, "0.000034"), ("SETTLED_ESTIMATE", 5, "0.000136")]
        )
        self.assertNotIn(b"worker-private", (self.path / "eval4.sqlite3").read_bytes())

    async def test_worker_unknown_survives_reopen(self):
        ledger = EvaluationLedger(self.path)
        with ledger:
            ledger.reserve("cancel", input_bytes=10, max_tokens=8)
        with self.assertRaises(RuntimeError):
            ledger.reserve("closed", input_bytes=10, max_tokens=8)
        with ledger:
            with self.assertRaises(ValueError):
                ledger.settle("cancel", input_tokens=1, output_tokens=1)
            with self.assertRaises(ValueError):
                ledger.reserve("cancel", input_bytes=1, max_tokens=1)
        self.assertEqual(self.rows(), [("RESERVED_OR_UNKNOWN", 5, None)])

    async def test_worker_bounds_and_untrusted_usage(self):
        with EvaluationLedger(self.path) as worker:
            for n, limit in [(0, 1), (6001, 1), (True, 1), (1, False), (1, 1025), (1, 0), (1, 1.0)]:
                with self.assertRaises(ValueError):
                    worker.reserve("x", input_bytes=n, max_tokens=limit)
            self.assertFalse(self.rows())
            invalid = [(True, 1), (0, 1), (1, -1), (1, 0), (1, 9), (1, True), (1.0, 1), (None, 1)]
            for i, (inputs, outputs) in enumerate(invalid):
                worker.reserve(str(i), input_bytes=1, max_tokens=8)
                with self.assertRaises(ValueError):
                    worker.settle(str(i), input_tokens=inputs, output_tokens=outputs)
                with self.assertRaises(ValueError):
                    worker.settle(str(i), input_tokens=1, output_tokens=1)
            worker.reserve("over", input_bytes=1, max_tokens=8)
            with self.assertRaisesRegex(RuntimeError, "exceeds reservation"):
                worker.settle("over", input_tokens=25000, output_tokens=1)
        self.assertEqual(self.rows(), [("RESERVED_OR_UNKNOWN", 5, None)] * (len(invalid) + 1))

    async def test_worker_failed_settlement_retains_reservation(self):
        with EvaluationLedger(self.path) as worker:
            worker.reserve("failure", input_bytes=1, max_tokens=1)
            with closing(sqlite3.connect(self.path / "eval4.sqlite3")) as db, db:
                db.execute("""CREATE TRIGGER block_update BEFORE UPDATE ON attempts
                              BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
            with self.assertRaises(sqlite3.IntegrityError):
                worker.settle("failure", input_tokens=1, output_tokens=1)
            with self.assertRaises(ValueError):
                worker.settle("failure", input_tokens=1, output_tokens=1)
        self.assertEqual(self.rows(), [("RESERVED_OR_UNKNOWN", 5, None)])

    async def test_unconfirmed_usage(self):
        async with self.gateway() as g:
            self.response.pop("usage")
            with self.assertRaises(RuntimeError):
                await g.ask("missing", "s", "u")
            self.response["usage"] = {"prompt_tokens": 4, "completion_tokens": 513}
            with self.assertRaises(RuntimeError):
                await g.ask("overflow", "s", "u")
        self.assertEqual(self.rows(), [("RESERVED_OR_UNKNOWN", 5, None)] * 2)
