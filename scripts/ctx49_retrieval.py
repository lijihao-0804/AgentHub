"""Bounded lexical paths in one caller-authorized projection.

Inspired by MDR's chained retrieval (arXiv:2009.12756) and NetworkX
all_simple_paths(cutoff). No external index, model, or authorization logic.
"""

import re
from collections import Counter, defaultdict

from packages.agent_runtime.context.evidence_focus import codes
from scripts.ctx47_closure import _GENERIC, _names, _normalize
from scripts.ctx47_paths import _validate
from scripts.ctx48_bridge import _keys

_VERSION = re.compile(r"(?<![a-z0-9])(?:v|rev|版本|第(?=\d+版))\s*(\d+(?:\.\d+)*)(?![a-z0-9])")
_EDITION = re.compile(r"(?:新版|旧版|原版|现版|修订版|草稿|作废|过期|已废止)")
_FILLER = re.compile(
    r"什么|哪个|哪一|多少|如何|是否|哪里|请问|查询|需要|提供|请查|告诉|结果|信息|"
    r"对应|绑定|关联|采用|使用|指向|属于|记录|说明|编号|标识|名称|数据|状态为|"
    r"版本|当前|最新|有效|确认|登记|备注|更新|相关|适用|项目|对象|系统|业务|"
    r"^(?:the|and|for|from|with|this|that|what|which|where|version|record|name|value)$"
)
_BOUNDARY = re.compile(r"^[为的是与和在了]|[的是为与和在了]$")


def _parts(text):
    # Mask whole generic spans before generating n-grams, including their tails.
    clean = _EDITION.sub(" ", _VERSION.sub(" ", text))
    clean = _GENERIC.sub(" ", clean)
    keys = {k for k in _keys(clean) if not _FILLER.search(k) and not _BOUNDARY.search(k)}
    return keys | codes(clean), _names(clean)


def _versions(text):
    return set(_VERSION.findall(text)) | set(_EDITION.findall(text))


def expand(events, selected, *, target, question, fits, frontier=False):
    """Add at most one complete, unambiguous path, preserving the base in order."""
    _validate(events, target, question)
    if (
        type(frontier) is not bool
        or type(selected) is not list
        or not all(type(e) is dict for e in selected)
    ):
        raise ValueError("Invalid base selection")
    base = {i for i, e in enumerate(events) if e in selected}
    if (
        len({e["id"] for e in events}) != len(events)
        or [events[i] for i in sorted(base)] != selected
        or not fits(selected)
    ):
        raise ValueError("Invalid base selection")
    texts = [_normalize(e["text"]) for e in events]
    query = _normalize(question)
    roots = codes(target)
    if len(roots) > 1:
        roots = {k for k in roots if not _VERSION.fullmatch(k)}
    if len(roots) != 1 or len(base) == len(events):
        return selected
    root = next(iter(roots))
    anchors = {i for i in base if roots <= codes(texts[i])}
    # A target like V42 is an entity identifier even when it looks like an edition.
    if _VERSION.fullmatch(root):
        marker = re.compile(r"(?<![a-z0-9_/-])" + re.escape(root) + r"(?![a-z0-9_/-])")
        texts = [marker.sub(" ", t) for t in texts]
        target = marker.sub(" ", _normalize(target))
        query = marker.sub(" ", query)
    seek = _parts(query)[0] - roots
    requested = _versions(query + " " + _normalize(target))
    if not seek or len(requested) > 1:
        return selected
    seen = {texts[i] for i in base}
    versions = [_versions(t) for t in texts]
    nodes = {i for i in base if events[i]["kind"] not in ("user", "policy")}
    anchors &= nodes
    if not anchors:
        return selected
    family = re.sub(r"\d+", "#", root)
    identifiers = [codes(t) | (roots if i in anchors else set()) for i, t in enumerate(texts)]
    siblings = [
        {k for k in group - roots if re.sub(r"\d+", "#", k) == family} for group in identifiers
    ]
    for i, event in enumerate(events):
        if event["kind"] in ("source", "tool", "memory") and texts[i] not in seen:
            nodes.add(i)
            seen.add(texts[i])

    # Do not resolve competing editions by their input order or spelling length.
    if not requested and len(set().union(*(versions[i] for i in anchors))) > 1:
        return selected
    parts = [_parts(t) for t in texts]
    ends = [keys & seek for keys, _ in parts]
    postings = defaultdict(list)
    for i in sorted(nodes):
        for key in parts[i][0] - roots - seek:
            postings[key].append(i)
    edges = defaultdict(dict)
    for key, rows in postings.items():
        if not 2 <= len(rows) <= (4 if frontier else 3):
            continue
        named = any(key in parts[i][1] for i in rows)
        interior = (
            len(key) == 2
            and not named
            and not codes(key)
            and not any(texts[i].startswith(key) for i in rows)
        )
        weight = (4 if codes(key) else 3 if named else min(len(key), 3)) + (len(rows) == 2)
        for i in rows:
            for j in rows:
                if i == j:
                    continue
                # An internal bigram can bridge independently numbered records,
                # but is too weak by itself to identify a destination.
                if interior and not (
                    (
                        identifiers[i]
                        and identifiers[j]
                        and identifiers[i].isdisjoint(identifiers[j])
                    )
                    or (frontier and len(rows) == 2 and (identifiers[i] or identifiers[j]))
                ):
                    continue
                edges[i][j] = max(edges[i].get(j, (0, "")), (1 if interior else weight, key))

    # A question can name a relation on the way to the requested attribute.
    # Compare all endpoints, preferring no expansion for equal specificity.
    paths = {}
    endpoints = defaultdict(set)
    alternatives = defaultdict(set)

    def visit(i, path, added, labels, revision, strength):
        if ends[i]:
            match = max(map(len, ends[i]))
            if strength > 1 or (len(labels) >= 2 and match >= 3):
                # A root may mention the requested property while merely
                # introducing the lookup. Rank terminal links outside it.
                if frontier and labels and i not in anchors:
                    rank = (min(match, 6), int(strength > 1), min(strength, 3))
                    alternatives[rank].add(added)
                endpoints[min(match, 6)].add(i)
                score = (min(match, 6), -len(added), strength, -len(path))
                paths[added] = max(score, paths.get(added, ()))
        if len(path) >= 4:
            return
        for j, (weight, label) in edges[i].items():
            if j in path or any(label in k or k in label for k in labels):
                continue
            # Crossing to a sibling identifier requires an explicit reference.
            if siblings[j] and not (roots & identifiers[j] or siblings[j] & identifiers[i]):
                continue
            rev = revision | versions[j]
            if len(rev) > 1 or (not requested and _EDITION.search(texts[j]) and j not in base):
                continue
            more = added if j in base else added | {j}
            visit(j, path + (j,), more, labels + (label,), rev, min(strength, weight))

    for i in anchors:
        rev = requested | versions[i]
        if len(rev) <= 1:
            visit(i, (i,), frozenset(), (), rev, 6)
    if frontier and alternatives:
        # Preserve competing routes together, never pick a winner by order.
        # Only use shortest complete plans to each equivalent destination.
        best = alternatives[max(alternatives)]
        if frozenset() in best:
            return selected
        keep = set().union(*(p for p in best if not any(q < p for q in best)))
        if len(keep) > 3:
            return selected
        joint = [e for i, e in enumerate(events) if i in base or i in keep]
        return joint if fits(joint) else selected
    if not paths or len(endpoints[max(endpoints)]) != 1:
        return selected
    counts = Counter(paths.values())
    for added, score in sorted(paths.items(), key=lambda pair: pair[1], reverse=True):
        if not added or counts[score] > 1 or score[0] < max(endpoints):
            return selected
        proposal = [e for i, e in enumerate(events) if i in base or i in added]
        if fits(proposal):
            return proposal
    return selected
