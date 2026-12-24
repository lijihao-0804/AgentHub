"""Synthetic, offline tests. No application, database, files or providers needed."""

import io
import json
import sys
import unittest
from unittest.mock import patch

from scripts.interviewforge_v3_stats import main, summarize


def unit(key="a", split="core", modality="text"):
    return {"id": key, "split": split, "modality": modality}


def result(key="a", **values):
    return {**unit(key), "verdict": "pass", **values}


class StatsTests(unittest.TestCase):
    def test_plan_preserves_missing_and_distinguishes_ungraded_from_errors(self):
        plan = [unit(), unit("b"), unit("c"), unit("d", "transfer", "voice"), unit("e", "transfer")]
        rows = [
            {"id": "c", "verdict": "error"},
            {"id": "b", "verdict": "fail"},
            {"id": "a", "verdict": "pass"},
            {"id": "d", "verdict": "unknown"},
        ]
        report = summarize(iter(rows), plan=iter(plan))
        group = report["overall"]
        self.assertEqual(report["schema"], "ifv3-stats-v1")
        self.assertEqual((group["planned"], group["received"], group["missing"]), (5, 4, 1))
        self.assertEqual(
            [group[k] for k in ("passed", "failed", "errors", "unknown")], [1, 1, 1, 2]
        )
        self.assertEqual(group["coverage"], 2 / 5)
        self.assertEqual(group["strict_pass_rate"], 1 / 5)
        self.assertEqual(report["by_split"]["core"]["strict_pass_rate"], 1 / 3)
        self.assertEqual(report["by_split"]["transfer"]["unknown"], 2)
        self.assertEqual(report["by_modality"]["voice"]["unknown"], 1)
        self.assertEqual(report["by_modality"]["text"]["missing"], 1)
        self.assertEqual(report, summarize(reversed(rows), plan=reversed(plan)))
        self.assertEqual(plan[0], unit())

    def test_business_evidence_is_independent(self):
        rows = [
            result(business_success=False),
            result("b", verdict="fail", business_success=True),
            result("c", verdict="unknown", business_success=None),
            result("d", business_success=True),
            result("e"),
        ]
        group = summarize(rows)["overall"]
        self.assertEqual(group["strict_pass_rate"], 3 / 5)
        self.assertEqual(
            group["business"],
            {
                "succeeded": 2,
                "failed": 1,
                "unknown": 2,
                "coverage": 3 / 5,
                "success_rate": 2 / 5,
                "joint_passed": 1,
            },
        )
        self.assertIsNone(summarize([result()])["overall"]["business"]["success_rate"])

    def test_wilson_known_and_extreme_values(self):
        rows = [result(str(i), verdict="pass" if i < 5 else "unknown") for i in range(10)]
        lo, hi = summarize(rows)["overall"]["strict_pass_ci95"]
        self.assertAlmostEqual(lo, 0.23659309)
        self.assertAlmostEqual(hi, 0.76340691)
        self.assertEqual(summarize(rows[:5])["overall"]["strict_pass_ci95"][1], 1)
        self.assertEqual(summarize(rows[5:])["overall"]["strict_pass_ci95"][0], 0)

    def test_empty_plan_and_empty_results(self):
        empty = summarize([], plan=[])["overall"]
        for key in ("coverage", "strict_pass_rate", "strict_pass_ci95"):
            self.assertIsNone(empty[key])
        self.assertIsNone(empty["business"]["coverage"])
        self.assertEqual(empty["latency"]["first_sound_ms"]["warning"], "not_applicable")
        missing = summarize([], plan=[unit()])["overall"]
        self.assertEqual(missing["strict_pass_rate"], 0)
        self.assertEqual(missing["unknown"], 1)
        self.assertEqual(missing["coverage"], 0)
        self.assertEqual(missing["latency"]["first_text_ms"]["warning"], "no_observations")

    def test_no_clock_substitution_and_zero_is_observable(self):
        report = summarize(
            [
                result(server_ttft_ms=11.5),
                result("b", first_text_ms=0, verdict="error"),
                result("c", first_text_ms=10.25),
                result("d", modality="voice", first_sound_ms=None),
                result("e", modality="voice", first_sound_ms=120000),
            ]
        )
        times = report["overall"]["latency"]
        self.assertEqual(
            times["first_text_ms"],
            {
                "eligible": 3,
                "n": 2,
                "coverage": 2 / 3,
                "p50": 0,
                "p95": 10.25,
                "warning": "insufficient_for_p95",
            },
        )
        self.assertEqual(times["server_ttft_ms"]["p50"], 11.5)
        self.assertEqual(times["first_sound_ms"]["coverage"], 0.5)
        self.assertEqual(times["first_sound_ms"]["p95"], 120000)
        absent = summarize([result(server_ttft_ms=99)])["overall"]["latency"]["first_text_ms"]
        self.assertIsNone(absent["p50"])
        self.assertIsNone(absent["p95"])
        self.assertEqual(absent["coverage"], 0)

    def test_nearest_rank_at_sample_threshold(self):
        rows = [result(str(i), modality="voice", first_sound_ms=i) for i in range(20, 0, -1)]
        metric = summarize(rows)["overall"]["latency"]["first_sound_ms"]
        self.assertEqual((metric["p50"], metric["p95"], metric["warning"]), (10, 19, None))
        small = summarize(rows[:-1])["overall"]["latency"]["first_sound_ms"]
        self.assertEqual((small["p95"], small["warning"]), (20, "insufficient_for_p95"))

    def test_ui_render_and_text_have_separate_observations_and_business_outcomes(self):
        plan = [unit(i, "transfer", "ui") for i in ("both", "card", "body", "missing")]
        plan.extend([unit("text"), unit("speech", modality="voice")])
        report = summarize(
            [
                {
                    "id": "both",
                    "verdict": "pass",
                    "first_text_ms": 10,
                    "render_ms": 21.5,
                    "business_success": True,
                },
                {"id": "card", "verdict": "unknown", "render_ms": 0, "first_text_ms": None},
                {
                    "id": "body",
                    "verdict": "fail",
                    "first_text_ms": 8,
                    "render_ms": None,
                    "business_success": False,
                },
                {"id": "text", "verdict": "pass", "first_text_ms": 999},
                {"id": "speech", "verdict": "error", "first_sound_ms": 188},
            ],
            plan=plan,
        )
        modes = report["by_modality"]
        self.assertEqual(set(modes), {"text", "ui", "voice"})
        ui = modes["ui"]
        self.assertEqual(ui, report["by_split"]["transfer"])
        self.assertEqual((ui["planned"], ui["missing"], ui["unknown"]), (4, 1, 2))
        self.assertEqual((ui["strict_pass_rate"], ui["coverage"]), (0.25, 0.5))
        self.assertEqual(ui["business"]["coverage"], 0.5)
        self.assertEqual(ui["business"]["joint_passed"], 1)
        self.assertEqual(ui["business"]["unknown"], 2)
        self.assertEqual(ui["latency"]["first_sound_ms"]["warning"], "not_applicable")
        for field, p50, p95 in [("render_ms", 0, 21.5), ("first_text_ms", 8, 10)]:
            timing = ui["latency"][field]
            self.assertEqual((timing["n"], timing["coverage"]), (2, 0.5))
            self.assertEqual((timing["p50"], timing["p95"]), (p50, p95))
        overall = report["overall"]["latency"]
        self.assertEqual(overall["first_text_ms"]["coverage"], 3 / 5)
        self.assertEqual(overall["render_ms"], ui["latency"]["render_ms"])
        self.assertEqual(modes["text"]["latency"]["first_text_ms"]["p50"], 999)
        self.assertEqual(modes["voice"]["latency"]["first_sound_ms"]["p50"], 188)
        for modality in ("text", "voice"):
            self.assertEqual(modes[modality]["latency"]["render_ms"]["eligible"], 0)

    def test_ui_without_plan_does_not_manufacture_a_render_or_first_text(self):
        for field in ("first_text_ms", "render_ms"):
            row = result(modality="ui", server_ttft_ms=45.5, **{field: 3})
            latency = summarize([row])["by_modality"]["ui"]["latency"]
            other = "render_ms" if field == "first_text_ms" else "first_text_ms"
            self.assertEqual(latency[other]["warning"], "no_observations")
            self.assertIsNone(latency[other]["p95"])
            self.assertEqual(latency["server_ttft_ms"]["p50"], 45.5)

    def test_plan_mismatch_extra_units_and_duplicates(self):
        for rows, plan in [
            ([result(), result(split="transfer")], None),
            ([result()], [unit(), unit()]),
            ([result()], []),
            ([result()], [unit("b")]),
            ([result()], [unit(modality="voice")]),
            ([result(split="transfer")], [unit()]),
            ([], [result()]),
            ([], [{"id": "a"}]),
        ]:
            with self.subTest(rows=rows, plan=plan), self.assertRaises(ValueError):
                summarize(rows, plan=plan)

    def test_reject_wrong_types_extra_content_and_invalid_times(self):
        invalid = [
            None,
            [],
            {},
            unit(),
            result("bad id"),
            result("a" * 129),
            result(3),
            result(split="other"),
            result(modality="other"),
            result(verdict=True),
            result(business_success=1),
            result(prompt="synthetic"),
            result(first_sound_ms=0),
            result(modality="ui", first_sound_ms=5),
            result(render_ms=0),
            result(modality="voice", render_ms=1),
            result(modality="voice", first_text_ms=1),
            result(modality="voice", server_ttft_ms=1),
        ]
        for value in (-1, True, float("nan"), float("inf"), "2", []):
            invalid.append(result(server_ttft_ms=value))
            invalid.append(result(first_text_ms=value))
            invalid.append(result(modality="ui", render_ms=value))
        for value in (-1, 0.0, False, 120001):
            invalid.append(result(modality="voice", first_sound_ms=value))
        for row in invalid:
            with self.subTest(row=row), self.assertRaises(ValueError):
                summarize([row])

    def test_jsonl_cli_fails_closed_without_echoing_lines_or_partial_report(self):
        good = json.dumps(result("syntheticID")).encode() + b"\n"
        duplicate_key = b'{"id":"y","id":"x","split":"core","modality":"ui","verdict":"pass"}'
        for line in [good, duplicate_key, b"not-json", b"\xff", b"\n"]:
            with (
                self.subTest(line=line),
                patch.object(sys, "argv", ["stats"]),
                patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(good + line))),
                patch.object(sys, "stdout", io.StringIO()) as out,
                patch.object(sys, "stderr", io.StringIO()) as err,
            ):
                self.assertEqual(main(), 2)
                self.assertEqual(out.getvalue(), "")
                self.assertNotIn("syntheticID", err.getvalue())

    def test_cli_accepts_complete_synthetic_rows_without_a_plan(self):
        body = json.dumps(result(modality="ui", first_text_ms=9, render_ms=12)).encode()
        with (
            patch.object(sys, "argv", ["stats"]),
            patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(body))),
            patch.object(sys, "stdout", io.StringIO()) as out,
        ):
            self.assertEqual(main(), 0)
            ui = json.loads(out.getvalue())["by_modality"]["ui"]
            self.assertEqual(ui["latency"]["render_ms"]["p50"], 12)
            self.assertEqual(ui["latency"]["first_text_ms"]["p50"], 9)

    def test_cli_with_independent_plan_emits_only_rollups(self):
        plan = b"\n".join(json.dumps(unit(k)).encode() for k in ("syntheticID", "missingID"))
        body = b'{"id":"syntheticID","verdict":"pass"}'
        with (
            patch.object(sys, "argv", ["stats", "--plan", "synthetic"]),
            patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(body))),
            patch.object(sys, "stdout", io.StringIO()) as out,
            patch("pathlib.Path.open", return_value=io.BytesIO(plan)),
        ):
            self.assertEqual(main(), 0)
            self.assertNotIn("syntheticID", out.getvalue())
            self.assertNotIn("missingID", out.getvalue())
            self.assertEqual(json.loads(out.getvalue())["overall"]["strict_pass_rate"], 0.5)
