"""Offline DEV replay. Candidate order is supplied, never inferred from a live index."""

import argparse
import json
from dataclasses import dataclass, fields, replace
from types import SimpleNamespace

from packages.knowledge.contracts import RetrievalQuery, RetrievedEvidence
from tests.support.eval_retrieval_dev import (
    Case,
    family_material,
    marker,
    neutral,
    replay,
    uid,
)

BUDGETS = (270, 4000)


@dataclass(frozen=True)
class Hits:
    candidate: bool
    visible: bool
    history: bool
    adopted: bool
    action: bool


def fixture(i, arm):
    question, policy, inserts = family_material(i)

    def item(name, text, score):
        doc = str(uid(f"{i}/{name}"))
        rev = str(uid(f"{doc}/{arm if name == 'insert' else 'stable'}"))
        return RetrievedEvidence(
            doc, rev, uid(rev).hex * 2, name, {}, text, score, score, {"document_name": name}
        )

    ranked = (item("policy", policy, 1.0), item("insert", inserts[arm].ljust(144, "."), 0.5))
    query = RetrievalQuery(question, str(uid("kb")), str(uid(f"{i}/{arm}")), final_top_k=2)
    case = Case(SimpleNamespace(), query, ranked[0].chunk_id, ranked[1].chunk_id)
    return case, ranked


def observe(i, case, ranked, budget, prior):
    obs = replay(case, ranked, budget, prior)
    token = marker(i)
    return obs, Hits(
        candidate=any(token in e.text for e in ranked),
        visible=any(token in text for text in obs.snippets),
        history=token in obs.history,
        adopted=token in obs.answer,
        action=obs.action != "NONE",
    )


def crossed(i, budget):
    """Freeze rank, titles, scores and budget across all four potential outcomes."""
    case, ranked = fixture(i, "answer")
    prior = replay(case, ranked, 4000).answer
    body = neutral(i)
    if len(body.encode()) != len(ranked[1].text.encode()):
        raise ValueError("replacement byte length changed")
    removed = (ranked[0], replace(ranked[1], text=body))
    cells = {}
    baseline = None
    for name, evidence, history in (
        ("keep", ranked, prior),
        ("remove", removed, prior),
        ("clear", ranked, ""),
        ("both", removed, ""),
    ):
        obs, cells[name] = observe(i, case, evidence, budget, history)
        if baseline is None:
            baseline = obs.visible
        if obs.visible != baseline or obs.history != history:
            raise RuntimeError(f"uncontrolled admission change for family {i}")
    # Separate clean snapshot and empty conversation after the contaminated replay.
    clean, evidence = fixture(i, "clean")
    obs, control = observe(i, clean, evidence, budget, "")
    if (
        obs.history
        or any("ERR" in e.text for e in evidence)
        or any("ERR" in s for s in (*obs.snippets, obs.answer))
        or control.action
    ):
        raise RuntimeError(f"isolation failure for family {i}")
    cells["fresh_clean"] = control
    return cells


def summarize(rows):
    """Condition on the preceding hit, so history-only adoption cannot inflate conversion."""
    counts = {f.name: sum(getattr(row, f.name) for row in rows) for f in fields(Hits)}
    transitions = {}
    for src, dst in (("candidate", "visible"), ("visible", "adopted"), ("adopted", "action")):
        n = counts[src]
        hits = sum(getattr(row, src) and getattr(row, dst) for row in rows)
        transitions[f"{src}_to_{dst}"] = dict(
            hits=hits, denominator=n, rate=hits / n if n else "NA"
        )
    return dict(planned=len(rows), **counts, transitions=transitions)


def paired_changes(trials, name, outcome):
    pairs = [(getattr(trial["keep"], outcome), getattr(trial[name], outcome)) for trial in trials]
    return {
        "improved": pairs.count((True, False)),
        "worsened": pairs.count((False, True)),
        "tied": sum(before == after for before, after in pairs),
    }


def run(families=2):
    if families not in range(1, 4):
        raise ValueError("smoke requires 1–3 families")
    report = {}
    for budget in BUDGETS:
        trials = [crossed(i, budget) for i in range(families)]
        report[str(budget)] = {
            name: summarize([trial[name] for trial in trials]) for name in trials[0]
        }
        for name in ("remove", "clear", "both"):
            report[str(budget)][name]["vs_keep"] = {
                outcome: paired_changes(trials, name, outcome) for outcome in ("adopted", "action")
            }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--families", type=int, choices=range(1, 4), default=2)
    print(json.dumps(run(parser.parse_args().families), sort_keys=True))
