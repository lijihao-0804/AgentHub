"""Local replay of Malaviya et al. ExpertQA, NAACL 2024 (MIT repository).

https://github.com/chaitanyamalaviya/ExpertQA
The public human support labels and precomputed AutoAIS compare *attribution*.
Never replace the original passages with a later fetch or a revised claim.
Nothing in this comparison certifies an AgentHub judge or a deployed answer.
"""

import argparse
import hashlib
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

REVISION = "1aa7ba81bd4c083c12ef1aa2fee338f6cb60fa87"
FILES = {
    "r2_compiled_anon.jsonl": "b5e3070acb1f1df36bd404db720c3961ccd661531886ecc79d416da85d748ac5",
    "r2_compiled_all_evidences_autoais_anon.jsonl": (
        "f33c0bbfa5ab9a83dfb7efab387e147138087f3fdb4d95479e970a90c417156a"
    ),
}
_SYSTEMS = frozenset(
    (
        "rr_gs_gpt4",
        "rr_sphere_gpt4",
        "post_hoc_sphere_gpt4",
        "post_hoc_gs_gpt4",
        "bing_chat",
        "gpt4",
    )
)
_LABELS = ("Complete", "Partial", "Missing", "Incomplete")


def _unique(items):
    row = dict(items)
    if len(row) != len(items):
        raise ValueError("Duplicate member")
    return row


def _read(root: Path, filename: str):
    path = root / filename
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 60_000_000:
        raise ValueError("Invalid public input")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != FILES[filename]:
        raise ValueError("Unexpected public revision")
    return [json.loads(line, object_pairs_hook=_unique) for line in data.splitlines()]


def _index(rows):
    points = {}
    for row in rows:
        question = row["question"]
        if (
            not isinstance(question, str)
            or not question.strip()
            or question in points
            or len(row["answers"]) != 1
            or not row["answers"].keys() <= _SYSTEMS
        ):
            raise ValueError("Non-unique or unrecognized question")
        points[question] = row
    return points


def _vote(counts, human, predicted):
    counts["total"] += 1
    counts["tp" if human and predicted else "fn" if human else "fp" if predicted else "tn"] += 1


def _body(snapshot):
    # A URL alone is not an archived passage. Do not dereference any URLs.
    return bool(snapshot) and all(
        isinstance(e, str) and bool(e.partition("\n\n")[2].strip()) for e in snapshot
    )


def _pair(c, prediction, counters):
    if any(c[k] != prediction[k] for k in ("claim_string", "worthiness", "correctness")):
        raise ValueError("Different original claim or assessment")
    label = prediction["autoais_label"]
    if label not in ("Y", "N", None) or c["worthiness"] not in ("Yes", "No", None):
        raise ValueError("Unrecognized claim category")
    worth = c["worthiness"]
    support = c["support"]
    totals = counters["alignment"]
    totals["aligned"] += 1
    for k in ("evidence", "support"):
        totals["changed_" + k] += c[k] != prediction[k]
    if worth != "No" and label is not None:
        # Separate replication of the upstream binary mapping, including
        # missing worthiness and the *second file's* support annotations.
        _vote(counters["published_mapping"], prediction["support"] == "Complete", label == "Y")
    if worth == "No":
        totals["not_required"] += 1
        return "skip"
    if worth is None:
        totals["unknown_scope"] += 1
        return None
    totals["required"] += 1
    if label is None or support not in _LABELS:
        totals["missing_vote"] += 1
    elif c["evidence"] != prediction["evidence"]:
        totals["different_snapshot"] += 1
    elif support != prediction["support"]:
        totals["different_support"] += 1
    elif not _body(c["evidence"]):
        totals["no_original_passage"] += 1
    else:
        human, automated = support == "Complete", label == "Y"
        _vote(counters["strict_claims"], human, automated)
        if automated:
            counters["accepted_by_support"][support] += 1
        if human:
            ratings = counters["correctness_given_complete"]
            if c["correctness"] in ("Definitely incorrect", "Likely incorrect"):
                ratings["rated_incorrect"] += 1
            elif c["correctness"] in ("Definitely correct", "Probably correct"):
                ratings["rated_correct"] += 1
            else:
                ratings["other"] += 1
        return human, automated
    return None


def _audit(original, predicted):
    first, second = _index(original), _index(predicted)
    if not first or not second or second.keys() - first.keys():
        raise ValueError("Missing human reference")
    counts = defaultdict(Counter)
    # These releases use different pseudonyms for the answer reviewers.
    # Compare only partitions (which rows share a reviewer), never count
    # these records as independent votes or expose a crosswalk.
    groups = ({}, {})
    coverage = counts["answers"]
    coverage.update(original=len(first), paired=len(second), missing=len(first) - len(second))
    for question, item in second.items():
        original = first[question]
        system, y = next(iter(item["answers"].items()))
        x = original["answers"].get(system)
        if (
            not x
            or x["answer_string"] != y["answer_string"]
            or len(x["claims"]) != len(y["claims"])
        ):
            raise ValueError("Unmatched answer")
        labels = []
        for answer, group in zip((x, y), groups, strict=True):
            label = answer["annotator_id"]
            if label is None or label == "":
                raise ValueError("Missing reviewer group")
            labels.append(group.setdefault(label, len(group)))
        if labels[0] != labels[1]:
            raise ValueError("Reviewer partition changed")
        votes = [_pair(c, p, counts) for c, p in zip(x["claims"], y["claims"], strict=True)]
        required = [v for v in votes if v != "skip"]
        if not required:
            coverage["empty_scope"] += 1
        elif None in required:
            coverage["incomplete"] += 1
        else:
            coverage["covered"] += 1
            _vote(
                counts["strict_answers"], all(v[0] for v in required), all(v[1] for v in required)
            )
    coverage["paired_reviewer_groups"] = len(groups[0])
    return {k: dict(v) for k, v in counts.items()}


def replay_directory(root: Path):
    return {
        "method": "expertqa-support-v1",
        "revision": REVISION,
        "internal_calibration": False,
        **_audit(*(_read(root, name) for name in FILES)),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    try:
        report = replay_directory(args.directory)
    except (KeyError, TypeError, ValueError, OSError, RecursionError):
        print("Cannot verify pinned ExpertQA inputs", file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
