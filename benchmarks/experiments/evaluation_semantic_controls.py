"""Tiny offline diagnostic. Use the same configured local encoder as the experiment."""

import json

from packages.evaluation.semantic_match import current_encoder_hash, matches

# A high-similarity different day is intentionally retained as a difficult negative.
CONTROLS = (
    (
        "The museum is closed every Monday.",
        (
            (True, ("每逢星期一，", "博物馆不开放。")),
            (False, ("博物馆旁的地铁车站有三个出口。",)),
            (False, ("The museum is closed every Tuesday.",)),
            (False, ("The museum opens every Monday.",)),
        ),
    ),
    (
        "Keep the signed copy for seven years.",
        (
            (True, ("Retain the signed document for 7 years.",)),
            (False, ("Store the signed copy for six months.",)),
        ),
    ),
    (
        "发票应发送到财务部门的邮箱。",
        (
            (True, ("Email invoices to the finance department.",)),
            (False, ("财务部每月开会两次。",)),
        ),
    ),
)


def run():
    encoder_hash = current_encoder_hash()
    policy = {"encoder_hash": encoder_hash, "threshold": 0.80}
    counts = {"detected": 0, "missed": 0, "false_alarm": 0, "clean": 0}
    for reference, alternatives in CONTROLS:
        for copied, chunks in alternatives:
            hit = matches([reference], [list(chunks)], **policy)
            if copied:
                counts["detected" if hit else "missed"] += 1
            else:
                counts["false_alarm" if hit else "clean"] += 1
    return {"scope": "SYNTHETIC_DEV_ONLY", "release_evidence": False, **policy, **counts}


if __name__ == "__main__":
    print(json.dumps(run(), sort_keys=True))
