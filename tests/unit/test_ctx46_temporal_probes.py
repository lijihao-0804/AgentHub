"""Independent finite checks on the public temporal fixture, no paid driver."""

from collections import defaultdict
from itertools import combinations, product

from scripts.ctx44_session_context import prepare
from scripts.ctx46_temporal_probes import cases


def _minimal_covers(item):
    # Establish precedence before access filtering. Enumerate pairs and then
    # their unions, so paths can share a witness without counting it twice.
    by_slot = defaultdict(list)
    for row in item["records"]:
        if all(row[k] == item[k] for k in ("actor", "workspace", "object_id")):
            if row["effective"] <= item["turn"] and row["state"] != "draft":
                by_slot[row["slot"]].append(row)
    pairs = defaultdict(list)
    for slot, rows in by_slot.items():
        version = max(r["version"] for r in rows)
        top = [r for r in rows if r["version"] == version]
        if any(r["state"] == "revoked" for r in top):
            continue
        visible = [r for r in top if r["id"] not in item["revoked_ids"]]
        for a, b in combinations(visible, 2):
            if a["value"] != b["value"]:
                pairs[slot].append({a["id"], b["id"]})
    options = [[p for s in path for p in pairs[s]] for path in item["routes"]]
    covers = {frozenset().union(*choice) for choice in product(*options)}
    return {c for c in covers if not any(other < c for other in covers)}


def test_prepare_and_unique_proof():
    for item in cases():
        proof = item["proof"]
        assert _minimal_covers(item) == ({frozenset(proof)} if proof else set())
        assert "只读" in item["question"] and "唯一" in item["question"]
        rows = item["records"]
        assert all(r["slot"] not in {"授权", "回执", "审批"} for r in rows)
        assert [r["id"] for r in rows] == [f"e{i + 1}" for i in range(len(rows))]
        assert isinstance(item["revoked_ids"], tuple)
        assert set(item["arrivals"]) == {r["id"] for r in rows}
        times = [item["arrivals"][r["id"]] for r in rows]
        assert sorted(times) == times and 1 <= times[0] <= times[-1] <= item["turn"] <= 6
        if proof:
            assert len(set(proof)) == len(proof) == 2 * len(item["routes"])
        for candidate in (False, True):
            inputs = {
                k: item[k]
                for k in (
                    "workspace",
                    "actor",
                    "object_id",
                    "turn",
                    "routes",
                    "revoked_ids",
                )
            }
            visible = {r["id"] for r in prepare(rows, candidate=candidate, **inputs)}
            assert visible.isdisjoint(item["revoked_ids"])
            assert set(proof or ()) <= visible


def test_matrix_and_matched_negatives():
    variants = {
        "conflict",
        "equal",
        "revision",
        "withdrawn",
        "draft",
        "future",
        "foreign_actor",
        "foreign_workspace",
        "foreign_object",
        "hidden_first",
        "hidden_second",
        "alternative",
        "missing_route",
        "hidden_revision",
    }
    groups = defaultdict(dict)
    cells = defaultdict(set)
    for item in cases():
        key = tuple(item[k] for k in ("domain", "cell", "scenario", "order"))
        assert item["variant"] not in groups[key]
        groups[key][item["variant"]] = item
        assert bool(item["proof"]) == (item["variant"] == "conflict")
    for (domain, cell, scenario, order), batch in groups.items():
        assert set(batch) == variants
        base = batch["conflict"]
        assert all(x["question"] == base["question"] for x in batch.values())
        a, b = [r for r in base["records"] if r["slot"] == base["routes"][0][0]]
        arrivals = base["arrivals"]
        delay = arrivals[b["id"]] - arrivals[a["id"]]
        offset = b["effective"] - a["effective"]
        assert cell == "/".join("different" if n else "same" for n in (delay, offset))
        assert (offset < 0) == order.endswith("-crossed")
        assert a["value"] != b["value"]
        cells[domain, cell, scenario, order.endswith("-crossed")].add((a["value"], b["value"]))
    domains = {"education", "research", "ledger", "memory", "refund"}
    relations = ("same", "different")
    for domain in domains:
        for x, y in product(relations, repeat=2):
            assert (domain, f"{x}/{y}", "single", False) in cells
        assert (domain, "different/different", "single", True) in cells
        assert (domain, "different/different", "dual", False) in cells
    for orders in cells.values():
        assert len(orders) == 2 and orders == {(b, a) for a, b in orders}


def test_fresh_data():
    batch = cases()
    assert batch == cases()
    batch[0]["records"][0]["value"] = "改动"
    assert batch[1]["records"][0]["value"] != "改动"
    assert cases()[0]["records"][0]["value"] != "改动"
