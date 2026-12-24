"""In-memory calibration list and rubric contracts. No database fixtures."""

from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock
from uuid import uuid4

from pydantic import ValidationError

from apps.api.routes.evaluation_v2 import list_calibration_runs
from apps.api.routes.judge_calibration import Rubric
from packages.control_plane.rbac import EVALUATION_MANAGE, EVALUATION_READ
from packages.evaluation.calibration.reviews import METHOD


class BallotContractTest(IsolatedAsyncioTestCase):
    async def test_availability_requires_manager_and_active_blind_run(self):
        workspace = uuid4()

        def row(method, reviews, status="LABELING"):
            return SimpleNamespace(
                id=uuid4(),
                rubric_version_id=uuid4(),
                status=status,
                report_hash=None,
                method_version=method,
                review_set=reviews,
            )

        data = {"reviews": {}, "samples": [{"key": "synthetic"}]}
        rows = [
            row(METHOD, data),
            row("judge-cal-v1", None),
            row("judge-cal-v1", data),
            row(METHOD, None),
            row(METHOD, {}),
            row(METHOD, data, "CALIBRATED"),
            row(METHOD, data, "REJECTED"),
        ]
        session = SimpleNamespace(scalars=AsyncMock(return_value=rows))
        for permission in (EVALUATION_MANAGE, EVALUATION_READ):
            context = SimpleNamespace(permissions={permission})
            result = await list_calibration_runs(workspace, context, session)
            self.assertEqual(
                [item.get("blind_packet_available", False) for item in result],
                [permission == EVALUATION_MANAGE] + [False] * 6,
            )
            for item in result:
                self.assertEqual(
                    set(item),
                    {"id", "rubric_version_id", "status", "report_hash"}
                    | ({"blind_packet_available"} if permission == EVALUATION_MANAGE else set()),
                )
            query = session.scalars.call_args.args[0]
            self.assertIn(workspace, query.compile().params.values())

    def test_new_rubric_rejects_blank_descriptions(self):
        for blank in ("", "  ", "\t\n", "\u3000"):
            with self.subTest(blank=blank), self.assertRaises(ValidationError):
                Rubric(name="Demo", version="1", dimensions={"Logic": "Check", "Detail": blank})
        valid = Rubric(name="Demo", version="1", dimensions={"Logic": "  Check  "})
        self.assertEqual(valid.dimensions, {"Logic": "Check"})
