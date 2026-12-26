"""Bounded multi-hop retrieval within one already authorized projection.

MDR (arXiv:2009.12756) motivates a frontier of competing paths. Following
IRCoT (arXiv:2212.10509), each next lookup depends on the preceding evidence.
Here the intermediate state consists solely of literal keys, never model output.
"""

import re
from collections import defaultdict
from itertools import combinations, pairwise

from packages.agent_runtime.context.evidence_focus import codes
from scripts.ctx47_closure import _DEF, _GENERIC, _REL, _normalize
from scripts.ctx47_paths import _RUN, _validate
from scripts.ctx49_retrieval import _EDITION, _VERSION, _parts, _versions

_LIMIT = 4
_SEARCH_LIMIT = 4096
_CLAUSE_LIMIT = 128
_BREAK = re.compile(r"[。;!?\r\n]|(?<!\d)\.|\.(?!\d)")
_RELATION = re.compile(
    rf"{_REL}|{_DEF}|转交|转给|转至|转向|转入|转查|转接|对接|接续|交给|交由|"
    r"移交|查找|映射|分配给|指派给|派往|通往|流向|送往|接到|来自|通过|经由|"
    r"关联到|换成|替换为|改为|译为|称作|记为|显示|指的是|代表|命中|->|→|=>"
)
_ASK = re.compile(
    r"请问|请查|请给出|请告诉我|请核对|请查询|查询|最终|最后|多少|是什么|什么|"
    r"哪个|哪一|在哪|哪里|如何|怎样|谁|何处|是否|为何|按原文|原样|原值|回答|[的为是]|"
    r"\b(?:what|where|which|who|is|the|of|for)\b"
)
_VALUE = re.compile(
    r"^\s*(?:[”」』》\"']\s*)?(?:一栏|字段|原值)?(?:为|是|在|位于|[:=]|填作|填入|"
    r"填为|记作|记为|写作|写为|显示|指向|有|is\b)\s*"
)
_BARE_VALUE = re.compile(r"^(?:\s+|[“「『《\"'0-9])")
_NON_FACT = re.compile(r"仅供举例|仅作背景|无关|示例|并非|不对应|不指向|未绑定")
_LEFT = re.compile(r"(?:^|[^一-鿿a-z_/-]|[的把将由从向给经走按据依凭沿循])$")
_RIGHT = re.compile(r"^(?:$|[^一-鿿a-z0-9_/-]|[的为是在])")


_IDENTIFIER_FIELD = re.compile(r"[一-鿿]{0,8}(?:编号|号|代码|标识|代号)\s*(?:为|是|[:=])?\s*")


def _handoff(between):
    if "," in between and _IDENTIFIER_FIELD.fullmatch(between.rsplit(",", 1)[-1]):
        return True
    if between.endswith(("为", "是", ":", "=", "见")):
        return True
    relation = _RELATION.search(between)
    if not relation:
        return False
    # A short role may precede the referenced ID. A completed assignment
    # or adversative starts a new assertion, even without punctuation.
    tail = between[relation.end() :].strip().rstrip("“「『《\"'").strip()
    return bool(re.fullmatch(r"[一-鿿]{0,6}", tail) and not re.search(r"[为是而但却]|另有", tail))


def _clauses(text, field):
    """Keep independent subjects apart, including on a single physical line."""
    for sentence in _BREAK.split(text):
        clauses = []
        for piece in sentence.split(","):
            piece = piece.strip()
            if not piece:
                continue
            # An implicit continuation needs a unique local owner. Never
            # inherit an owner across a sentence boundary or a new subject.
            if (
                clauses
                and len(codes(clauses[-1])) == 1
                and (
                    piece.startswith("另见")
                    or re.fullmatch(_IDENTIFIER_FIELD.pattern + r"[a-z]+[0-9]+", piece)
                    or (piece.startswith(field) and _VALUE.match(piece[len(field) :]))
                )
            ):
                clauses[-1] += "," + piece
            else:
                clauses.append(piece)
        for clause in clauses:
            # Bare juxtaposition of different IDs cannot supply a handoff.
            # Preserve explicit one-to-many links and code-valued fields.
            identifiers = codes(_VERSION.sub(" ", clause))
            tokens = [m for m in _RUN.finditer(clause) if m.group() in identifiers]
            for first, second in pairwise(tokens):
                between = clause[first.end() : second.start()].strip()
                if first.group() == second.group() or _handoff(between):
                    continue
                if between in ("和", "与", "及", "、") and _RELATION.search(
                    clause[: first.start()]
                ):
                    continue
                break
            else:
                yield clause


def _focus(query):
    # A request may name intermediate fields, too. Look for the final
    # substantive attribute rather than the longest term in the whole prompt.
    focus = _ASK.sub(" ", _RELATION.sub(" ", _VERSION.sub(" ", query)))
    for token in reversed(_RUN.findall(focus)):
        terms = _parts(token)[0] - codes(token)
        if terms:
            return token, terms
    return "", set()


def _end(text, terms, seek, field):
    """A question word alone, a relation, or a field without a value is not an end."""
    best = ""
    for key in terms & seek:
        if (len(key), key) <= (len(best), best):
            continue
        for match in re.finditer(re.escape(key), text):
            tail = text[match.end() :]
            value = _VALUE.match(tail)
            if not value and (key != field or not _BARE_VALUE.match(tail)):
                continue
            rest = (tail[value.end() :] if value else tail).lstrip()
            if not rest or rest[0] in "，,。;!?、":
                continue
            if _ASK.match(rest) or (not value and _RELATION.match(rest)):
                continue
            best = key
            break
    return best


def _role(text, key, named, end):
    """Require a local argument boundary. Never use a common prefix of two names."""
    best = 0
    for match in re.finditer(re.escape(key), text):
        left, right = text[: match.start()], text[match.end() :]
        if not _LEFT.search(left) or not (_RIGHT.match(right) or (end and right.startswith(end))):
            continue
        subject = right.lstrip("”」』》\"' ").removeprefix("的").lstrip()
        prefix = left.rstrip("“「『《\"' ")
        # A repeated attribute value on two forms is not an entity reference.
        if prefix.rstrip("为是:=").rstrip().endswith("|") or (
            named and not prefix.endswith((":", "=", "为", "是"))
        ):
            return 3
        if not left or subject.startswith("|") or (end and subject.startswith(end)):
            best = 2
        elif not right or not right[0].isalnum():
            best = max(best, 1)
    return best


def _relay(text, incoming, outgoing):
    """Two independent rare arguments enclosing an otherwise unknown predicate."""
    if text.count(incoming) != 1 or text.count(outgoing) != 1:
        return False
    left, _, rest = text.partition(incoming)
    middle, found, right = rest.partition(outgoing)
    return (
        bool(found)
        and _LEFT.search(left)
        and re.fullmatch(r"[一-鿿]{1,6}", middle)
        and (not right or right[0] in "，,。; ")
    )


def _edges(nodes, texts, parts, ids, ends, exclude, anchors):
    """Join exact IDs or rare arguments, never a predicate or the requested field."""
    postings = defaultdict(list)
    masked = [_RELATION.sub("|", t) for t in texts]
    for i in nodes:
        keys, names = parts[i]
        for key in (keys | names | ids[i]) - exclude:
            postings[key].append(i)

    edges = defaultdict(dict)
    for key, indices in postings.items():
        if len(indices) < 2:
            continue
        if key in ids[indices[0]]:
            hits = [(i, 4) for i in indices if key in ids[i]]
        else:
            if _GENERIC.search(key) or _RELATION.search(key):
                continue
            hits = [(i, _role(masked[i], key, key in parts[i][1], ends[i])) for i in indices]
            # An unclassified occurrence can only be an interior relay,
            # never a seed or an answer. Validate both arguments in visit().
            hits = [
                (i, role)
                for i, role in hits
                if role
                or (
                    i not in anchors
                    and not ends[i]
                    and len(indices) <= 3
                    and key in masked[i]
                    and 2 <= len(key) <= 8
                )
            ]
            if len(hits) > _LIMIT + 1:
                continue
        for (i, a), (j, b) in combinations(hits, 2):
            # Two subjects of the same predicate often denote a category, not
            # a handoff. Weak links need complementary roles and distinct IDs.
            high, low = max(a, b), min(a, b)
            if high < 3 or low == 0:
                if a == b or not ids[i] or not ids[j] or ids[i] & ids[j]:
                    continue
            rank = (high if low else 1, low, len(key), key)
            if rank > edges[i].get(j, ())[:4]:
                edges[i][j] = (*rank, not a, not b)
                edges[j][i] = (*rank, not b, not a)
    return edges


def expand(events, selected, *, target, question, fits):
    """Keep the base and fit the union of complete paths, or add nothing."""
    _validate(events, target, question)
    if type(selected) is not list or not all(type(row) is dict for row in selected):
        raise ValueError("Invalid base selection")
    base = {i for i, row in enumerate(events) if row in selected}
    if (
        len({e["id"] for e in events}) != len(events)
        or [events[i] for i in sorted(base)] != selected
        or not fits(selected)
    ):
        raise ValueError("Invalid base selection")
    roots = codes(target)
    if len(roots) > 1:
        roots = {k for k in roots if not _VERSION.fullmatch(k)}
    if len(roots) != 1 or len(base) == len(events):
        return selected
    root = next(iter(roots))
    marker = re.compile(r"(?<![a-z0-9_/-])" + re.escape(root) + r"(?![a-z0-9_/-])")
    query = marker.sub(" ", _normalize(question))
    requested = _versions(query + " " + marker.sub(" ", _normalize(target)))
    field, seek = _focus(query)
    if not seek or len(requested) > 1:
        return selected

    records = [_normalize(e["text"]) for e in events]
    eligible = {i for i in base if events[i]["kind"] not in ("user", "policy")}
    seen = {records[i] for i in eligible}
    for i, event in enumerate(events):
        if event["kind"] in ("source", "tool", "memory") and records[i] not in seen:
            eligible.add(i)
            seen.add(records[i])
    # Search clauses, not whole records. Only restore original record indexes
    # after endpoint and qualifier selection, before charging the budget.
    raw, owners = [], []
    for row in sorted(eligible):
        for clause in _clauses(records[row], field):
            if len(raw) >= _CLAUSE_LIMIT:
                return selected
            raw.append(clause)
            owners.append(row)
    nodes = range(len(raw))
    anchors = {i for i in nodes if owners[i] in base and marker.search(raw[i])}
    if not anchors:
        return selected
    texts = [marker.sub(" ", t) for t in raw]
    versions = [_versions(t) for t in texts]
    if not requested and len(set().union(*(versions[i] for i in anchors))) > 1:
        return selected
    texts = [_VERSION.sub(" ", t) for t in texts]
    ids = [codes(t) | (roots if i in anchors else set()) for i, t in enumerate(texts)]
    families = [{re.sub(r"\d+", "#", k) for k in row} for row in ids]
    family = re.sub(r"\d+", "#", root)
    siblings = [{k for k in group - roots if re.sub(r"\d+", "#", k) == family} for group in ids]
    parts = [_parts(t) for t in texts]
    ends = [_end(t, keys, seek, field) for t, (keys, _) in zip(texts, parts, strict=True)]
    # Generic descriptors in the question recur on unrelated entities. With
    # distinct identifiers a descriptor alone cannot connect those entities.
    edges = _edges(nodes, texts, parts, ids, ends, roots | seek, anchors)
    paths = defaultdict(set)
    visits = 0

    def visit(i, path, labels, revision, strength, needs_relay=False):
        nonlocal visits
        visits += 1
        if visits > _SEARCH_LIMIT:
            return
        if _NON_FACT.search(texts[i]):
            return
        if ends[i] and labels:
            if strength >= 3 or len(labels) >= 2 or len(labels[0]) >= 3:
                paths[i].add(path)
            return
        for j, (weight, _, _, key, weak_here, weak_next) in edges[i].items():
            if j in path or j in anchors or key in labels:
                continue
            if owners[i] == owners[j] and weight < 4:
                continue
            if (
                weight < 4
                and ids[i]
                and ids[j]
                and not ids[i] & ids[j]
                and (
                    (key in query and not (key in parts[i][1] and key in parts[j][1]))
                    or (i not in anchors and families[i] & families[j])
                )
            ):
                continue
            if weight < 4 and any(k in key or key in k for k in labels):
                continue
            if (needs_relay or weak_here) and not _relay(texts[i], labels[-1], key):
                continue
            if siblings[j] and not siblings[j] & ids[i]:
                continue
            rev = revision | versions[j]
            if len(rev) > 1 or (not requested and _EDITION.search(texts[j]) and j not in base):
                continue
            visit(j, path | {j}, (*labels, key), rev, min(strength, weight), weak_next)

    for i in anchors:
        rev = requested | versions[i]
        if len(rev) <= 1:
            visit(i, frozenset({i}), (), rev, 4)
    # The cost cap is on new evidence, not hops through already delivered rows.
    # Never return just the paths encountered before a search limit.
    if not paths or visits > _SEARCH_LIMIT:
        return selected

    # Disambiguate by the requested attribute, not by the strength or cost of a
    # particular route. Keep every minimal witness for equally specific ends.
    best = max(len(ends[i]) for i in paths)
    # An intermediate qualifier can disambiguate paths even when the end
    # fields are identical. Only suppress strict subsets, never count ties
    # or prefer the route that happened to be delivered first.
    witnesses = set()
    for i, options in paths.items():
        if len(ends[i]) == best:
            for path in options:
                if not any(other < path for other in options):
                    witnesses.add(path)
    middle = _ASK.sub(" ", _RELATION.sub(" ", query.replace(field, " ")))
    terms = set(re.findall(r"(?=([一-鿿]{3}))", middle))
    coverage = {p: {k for k in terms if any(k in texts[i] for i in p)} for p in witnesses}
    keep = set()
    for path, found in coverage.items():
        if not any(found < other for other in coverage.values()):
            keep.update(owners[i] for i in path)
    if not keep - base or len(keep - base) > _LIMIT:
        return selected
    proposal = [row for i, row in enumerate(events) if i in base or i in keep]
    return proposal if fits(proposal) else selected
