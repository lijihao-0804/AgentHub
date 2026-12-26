"""Digest-only fixtures. No credentials, provider, real cases, or database."""

import json
import unittest
from collections import Counter
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from sqlalchemy.engine import make_url

from scripts import business_binding as b


def samples():
    return [
        dict(id=f"s{i:03}", family=f"f{i // 2}", domain=f"d{i // 20}", sha256=b.digest(i))
        for i in range(120)
    ]


def settings():
    return dict(
        build="1" * 40,
        model="synthetic-v1",
        pricing={"input_price_per_1m": "0.1", "output_price_per_1m": 1},
        method={"arms": dict(A="as-is", B="rebuild", C="select"), "rubric": b.digest("v1")},
        seed=23,
        max_cost_cny="0",
    )


class BusinessFreeze(unittest.TestCase):
    def test_strict_dataset_and_stable_hash(self):
        rows = samples()
        items = b._items(rows)
        self.assertEqual(len(items), 120)
        self.assertTrue(all(i["split"] == "HOLDOUT" for i in items))
        self.assertEqual(b.dataset_content_hash(items), b.dataset_content_hash(b._items(rows)))
        frozen = b.freeze(rows, **settings())
        self.assertEqual(frozen, b.freeze(rows[::-1], **settings()))
        self.assertEqual(frozen, json.loads(json.dumps(frozen)))
        self.assertEqual(b._plan(frozen).method_hash, b.digest(frozen))
        self.assertEqual(b._plan(frozen).channel, "COACH")

    def test_bad_samples_and_unexpected_payload(self):
        for change in (
            {"id": "S001"},
            {"family": "f2"},
            {"domain": "d1"},
            {"sha256": b.digest(1)},
            {"sha256": "bad"},
            {"question": "not admissible"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                rows = samples()
                rows[0].update(change)
                b.freeze(rows, **settings())
        with self.assertRaises(ValueError):
            b.freeze(samples()[:-1], **settings())

    def test_all_commitments_change_request(self):
        rows = samples()
        frozen = b.freeze(rows, **settings())
        for change in (
            {"build": "a" * 40},
            {"model": "another"},
            {"seed": 24},
            {"pricing": dict(settings()["pricing"], cached_input_price_per_1m=0)},
            {"method": dict(settings()["method"], rubric=b.digest("v2"))},
            {"order": frozen["order"][::-1]},
            {"max_cost_cny": "1"},
        ):
            other = b.freeze(rows, **{**settings(), **change})
            self.assertNotEqual(b._plan(frozen).request_id, b._plan(other).request_id)
        rows[0]["sha256"] = b.digest("changed")
        self.assertNotEqual(frozen["samples_hash"], b.freeze(rows, **settings())["samples_hash"])

    def test_order_rejects_missing_duplicate_unbalanced_and_bool(self):
        for change in ({"order": "ABA"}, {"order": "BAC"}, {"repetition_index": False}):
            order = b.freeze(samples(), **settings())["order"]
            order[0].update(change)
            with self.assertRaises(ValueError):
                b.freeze(samples(), order=order, **settings())
        order[0] = order[1]
        with self.assertRaises(ValueError):
            b.freeze(samples(), order=order, **settings())
        with self.assertRaises(ValueError):
            b.freeze(samples(), order=order[1:], **settings())

    def test_schedule_is_bijection_not_database_order(self):
        order = b.freeze(samples(), **settings())["order"]
        self.assertEqual(Counter(o["order"] for o in order), dict.fromkeys(b._ORDERS, 40))
        variants = [
            SimpleNamespace(
                id=uuid4(), label=a, agent_version_id=uuid4(), resolved_spec_hash=b.digest(a)
            )
            for a in "ABC"
        ]
        rows = [
            dict(
                case_key=r["id"],
                variant_id=v.id,
                repetition_index=i,
                case_execution_key=b.digest([r["id"], v.label, i]),
            )
            for r in samples()
            for v in variants
            for i in range(2)
        ]
        schedule = b._schedule(order, variants, rows[::-1])
        self.assertEqual(Counter(s["arm"] for s in schedule), dict.fromkeys("ABC", 240))
        for i, block in enumerate(order):
            group = schedule[i * 3 : i * 3 + 3]
            self.assertEqual("".join(s["arm"] for s in group), block["order"])
            self.assertEqual({s["case_key"] for s in group}, {block["id"]})
            self.assertEqual({s["repetition_index"] for s in group}, {block["repetition_index"]})
        rows[-1]["case_execution_key"] = rows[0]["case_execution_key"]
        with self.assertRaises(ValueError):
            b._schedule(order, variants, rows)


class BusinessAdmission(unittest.IsolatedAsyncioTestCase):
    async def test_refuse_non_lab_before_connect(self):
        for url in (
            "sqlite://",
            "postgresql://127.0.0.1/lab",
            "postgresql://127.0.0.1:5555/postgres",
            "postgresql://other.invalid:5555/lab",
            "postgresql://127.0.0.1:5555/lab?host=other",
        ):
            engine = SimpleNamespace(url=make_url(url), begin=MagicMock())
            with self.assertRaises(ValueError):
                await b.archive(SimpleNamespace(kw={"bind": engine}), {}, uuid4())
            engine.begin.assert_not_called()

    async def test_exposure_recovery_never_republishes(self):
        ws, run_id = uuid4(), uuid4()
        result = MagicMock()
        db = SimpleNamespace(
            scalar=AsyncMock(return_value=ws), scalars=AsyncMock(return_value=result)
        )
        result.one_or_none.side_effect = [None] + [SimpleNamespace(experiment_run_id=run_id)] * 2

        @asynccontextmanager
        async def session(*args):
            yield db, None, ws

        async def read(*args):
            self.assertEqual(args[-1], run_id)
            return {"method_hash": b.digest(b.freeze(samples(), **settings()))}

        with (
            patch.object(b, "_session", session),
            patch.object(b, "_publish", AsyncMock(return_value=run_id)) as publish,
            patch.object(b, "_read", read),
        ):
            first = await b.bind(None, {}, samples(), **settings())
            again = await b.bind(None, {}, samples(), **settings())
            self.assertTrue(first["fresh"])
            self.assertFalse(again["fresh"])
            with self.assertRaises(ValueError):
                await b.bind(None, {}, samples(), **dict(settings(), seed=99))
            publish.assert_awaited_once()

    async def test_no_empty_or_invented_delivery(self):
        binding = dict(plan_hash="a" * 64, client_build="b" * 40, method_hash="c" * 64)
        for receipts in ([], [{"status": "FINAL"}]):
            with self.assertRaises(ValueError):
                await b.ingest(None, {}, binding, receipts)

    async def test_changed_method_or_foreign_workspace_rejected_before_database(self):
        frozen = b.freeze(samples(), **settings())
        workspace = str(uuid4())
        binding = dict(
            plan_hash="a" * 64,
            client_build=frozen["build"],
            method_hash=b.digest(frozen),
            frozen=frozen,
            workspace_id=workspace,
            used_exposures=1,
            max_exposures=1,
        )
        unknown = dict(
            case_execution_key=b.digest("slot"),
            agent_version_id=uuid4(),
            resolved_spec_hash=b.digest("spec"),
            evidence_hash=b.digest("missing"),
            status="UNKNOWN",
        )
        with self.assertRaises(ValueError):
            await b.ingest(None, {"workspace_id": str(uuid4())}, binding, [unknown])
        frozen["seed"] += 1
        with self.assertRaises(ValueError):
            await b.ingest(None, {"workspace_id": workspace}, binding, [unknown])
