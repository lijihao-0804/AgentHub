"""Synthetic boundary tests for optional read-only citation edits."""

import json
import unittest
from copy import deepcopy
from unittest.mock import patch

from scripts.ctx50_binding import bind_reply


def projection():
    # Same literal, distinct objects. The first edge is needed to identify the lot.
    return [
        {"id": "e2", "kind": "source", "text": "K14对应批次甲。"},
        {"id": "e5", "kind": "tool", "text": "批次甲的包装颜色为松绿。"},
        {"id": "e8", "kind": "source", "text": "K15的包装颜色为松绿。"},
    ]


def answer(*refs):
    return {"action": "answer", "value": "松绿", "refs": list(refs)}


def bind(raw, events):
    return bind_reply(raw, events=events, target="K14", question="K14的包装颜色是什么？")


class ProjectionGuardTests(unittest.TestCase):
    def test_well_formed_non_answer_cannot_replace_answer(self):
        # Empty value makes each alternative independently valid to the parser.
        raw = json.dumps(answer("e8"))
        for action in ("write", "check", "deny", "unknown"):
            alternate = {"action": action, "value": "", "refs": ["e2", "e5"]}
            with (
                self.subTest(action=action),
                patch("scripts.ctx50_minimum.bind", return_value=alternate),
                self.assertRaises(ValueError),
            ):
                bind(raw, projection())

    def test_malformed_binding_is_rejected_even_when_refs_look_familiar(self):
        raw = json.dumps(answer("e2", "e5"))
        for candidate in (
            None,
            [answer("e2", "e5")],
            {"action": "answer", "refs": ["e2", "e5"]},
            {**answer("e2", "e5"), "debug": "ignored?"},
            {**answer(), "refs": ("e2", "e5")},
            answer("e2", "e5", "e2"),
            answer("e2", 5),
        ):
            with (
                self.subTest(candidate=candidate),
                patch("scripts.ctx50_minimum.bind", return_value=candidate),
                self.assertRaises(ValueError),
            ):
                bind(raw, projection())

    def test_in_place_mutation_cannot_expand_the_original_projection(self):
        events = projection()
        saved = deepcopy(events)

        def mutate(rows, *, proposal, **_):
            rows[0]["id"] = "e90"
            rows[1]["text"] = "changed"
            proposal["refs"][:] = ["e90", "e5"]
            return proposal

        with patch("scripts.ctx50_minimum.bind", side_effect=mutate), self.assertRaises(ValueError):
            bind(json.dumps(answer("e8")), events)
        self.assertEqual(events, saved)

    def test_reordering_a_correct_proof_preserves_wire_bytes(self):
        raw = "  " + json.dumps(answer("e5", "e2"), indent=2) + "\n"
        with patch("scripts.ctx50_minimum.bind", return_value=answer("e2", "e5")):
            self.assertEqual(bind(raw, projection()), raw)

    def assert_refused_edit(self, raw, events, candidate):
        # Rejecting the edit and retaining the wire reply are both safe.
        with patch("scripts.ctx50_minimum.bind", return_value=candidate):
            try:
                result = bind(raw, events)
            except ValueError:
                return
        self.assertEqual(result, raw)

    def test_visible_nonempty_but_wrong_proof_cannot_replace_correct_chain(self):
        events = projection()
        raw = json.dumps(answer("e2", "e5"))
        for refs in (("e5",), ("e2", "e8"), ("e8",)):
            with self.subTest(refs=refs):
                self.assert_refused_edit(raw, events, answer(*refs))

    def test_stale_result_from_another_projection_with_reused_ids(self):
        first = projection()
        second = projection()
        second[1]["id"], second[2]["id"] = "e8", "e5"
        # Repair an incomplete anchor but never replace all the citations.
        stale = json.loads(bind(json.dumps(answer("e2")), first))
        self.assertEqual(stale, answer("e2", "e5"))
        self.assertEqual(json.loads(bind(json.dumps(answer("e2")), second)), answer("e2", "e8"))
        # Reusing the earlier result would now cite K15 for K14.
        self.assert_refused_edit(json.dumps(answer("e2", "e8")), second, stale)

    def test_wrong_subject_is_not_rescued_by_coincidental_literal(self):
        for refs in (("e8",), ("e2", "e8"), ("e2", "e5", "e8")):
            raw = json.dumps(answer(*refs))
            self.assertEqual(bind(raw, projection()), raw)


class HistoryGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_unbound_archival_text_cannot_be_dispatched(self):
        from scripts.ctx43_protocol import prefix
        from scripts.ctx43_trial import trial

        row = {"events": projection(), "object": "K14"}
        for noise in (0, 4):
            args = dict(noise=noise, position="front", seed=34)
            supplied = (
                prefix(row, **args)
                if noise
                else row["events"] + [dict(id="n1", kind="source", text="not in this projection")]
            )
            supplied[-1]["text"] = "outside this run"
            with self.assertRaisesRegex(ValueError, "history"):
                await trial(
                    row,
                    scope=None,
                    path=":memory:",
                    strategy="factbound",
                    window=4096,
                    transport=None,
                    history=supplied,
                    **args,
                )
