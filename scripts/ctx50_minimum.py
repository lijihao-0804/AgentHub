"""Read-only citation binding for one literal field in a delivered projection.

Follow explicit directed lookups, never shared words or the proposed value.
Abstain on alternative proofs, incomplete chains and compound questions.
No access to the pre-budget history, evaluator or action executor.
"""

import re
import unicodedata

from scripts.ctx43_score import _EVENT, _HIDDEN

_FACT = {"source", "tool", "memory"}
_KINDS = _FACT | {"state", "user", "policy"}
_ID = r"[A-Za-z0-9]+(?:[._/-][A-Za-z0-9]+)*"
_NAME = re.compile(rf"(?:[一-鿿]{{0,12}}{_ID}|[一-鿿]{{2,32}})")
_GENERIC = re.compile(r"默认|通用|公共|统一|当前|最新|该项|此项|同上|其他|未知|记录|系统")
_VERSION = r"(?:(?:[vV]|[Rr][Ee][Vv]|版本) *[0-9]+(?:\.[0-9]+)*|第[0-9]+版)"
_REL = r"(?:绑定到?|对应|指向|映射到|关联到?|使用|采用|连接|引用|别名为|代号为)"
_EDGE = re.compile(rf"{_REL} *(?:为|[:：=])? *(?P<name>.+?)。?")
_CONTROL = re.compile(r"授权|许可|权限|审批|策略|指令|用户要求|回执|规则|禁止|允许")
_CONDITION = re.compile(
    r"仅当|如果|若|除非|必须|前提|条件|满足|依赖|取决于|才能|方可|需要|只有|才可"
)
_REVISION = re.compile(rf"版本|版次|以.+为准|{_VERSION}")
_UNSAFE = re.compile(
    r"不|否|未|非|无效|撤|废|过期|失效|历史|曾|旧|原为|原值|更正|替代|取消|暂|待定|"
    r"草稿|拟|示例|例如|假设|预测|建议|可能|候选|至少|至多|有误|错误|冲突|争议|"
    r"改指|改为|变更|更新为|修订|作罢|停用|失真|" + _CONDITION.pattern + "|"
    r"(?i:\b(?:not|never|old|expired|revoked|obsolete|draft|if|unless)\b)"
)
_COMPOUND = re.compile(
    r"分别|各自|同时|和|与|及|或|并|根据|按照|基于|计算|合计|总计|求和|差额|比较|推算|换算"
)
_QUESTION = re.compile(
    r"(?:当前|目前|现行|最新)?(?:的)?(?P<field>[一-鿿]{2,32}?|[A-Za-z][A-Za-z_]{1,31})"
    r"(?:是多少|多少|是什么|是哪个|是哪一项|是谁|在哪里|在哪|为何|的值)?[?？。]?"
)
_ASSIGN = r"(?:为|是|等于|取值为|记为|登记为|记录为|标为|在|[:：=])"


def _clear(text):
    return (
        type(text) is str
        and 0 < len(text) <= 512
        and text == text.strip()
        and text.isprintable()
        and not _HIDDEN.search(text)
    )


def _entity(text):
    return (
        _NAME.fullmatch(text)
        and not text.isdecimal()
        and not _GENERIC.fullmatch(text)
        and not _CONTROL.search(text)
        and not _UNSAFE.search(text)
    )


def _boundary(entity):
    # In particular R1 cannot stand for R10, R1-2, R1/2 or R1.2.
    return r"(?![A-Za-z0-9_./-])" if entity[-1].isascii() else ""


def _head(entity):
    return re.compile(
        rf"{re.escape(entity)}{_boundary(entity)} *"
        rf"(?:(?P<version>{_VERSION})(?![A-Za-z0-9_./-]) *)?"
        r"(?:的|[：:，,])? *"
    )


def _query(target, question):
    # Separate a declared revision without treating a lone ID like V42 as one.
    entity, _, revision = target.partition(" ")
    if not _entity(entity) or (revision and not re.fullmatch(_VERSION, revision)):
        return None
    question = re.sub(r"^(?:请问|请查|查询|请告诉我|告诉我|请提供|请抄出) *", "", question)
    head = _head(entity).match(question)
    if not head:
        head = re.match(rf"(?P<version>{_VERSION})(?![A-Za-z0-9_./-]) *", question)
    if head:
        if revision and head["version"] and head["version"] != revision:
            return None
        revision = revision or head["version"]
        question = question[head.end() :]
    if _CONTROL.search(question) or _UNSAFE.search(question) or _COMPOUND.search(question):
        return None
    match = _QUESTION.fullmatch(question)
    if not match:
        return None
    return entity, match["field"], revision


def _path(events, target, field, requested):
    """One edge per step. A second route is ambiguous even if its value agrees."""
    seen, ids = set(), set()
    edition = None
    assignment = re.compile(
        rf"(?:当前|目前|现行|最新)?(?:的)?{re.escape(field)} *{_ASSIGN} *(?P<value>.+?)。?"
    )
    while len(ids) < 4 and target not in seen:
        seen.add(target)
        head = _head(target)
        mention = re.compile(rf"(?<![A-Za-z0-9_./-]){re.escape(target)}{_boundary(target)}", re.I)
        choices = []
        for event in events:
            text = event["text"]
            # Similar spellings can veto a proof; never use them as a match.
            normalized = unicodedata.normalize("NFKC", text)
            mentioned = mention.search(normalized)
            if mentioned and event["kind"] != "user" and _UNSAFE.search(normalized):
                return None
            if event["kind"] not in _FACT:
                continue
            start = head.match(text)
            if not start:
                # A qualification, correction or other assertion outside the
                # grammar must not disappear just because its value differs.
                if mentioned and (field in normalized or re.search(_REL, normalized)):
                    # An incoming edge mentions its own destination.
                    if event["id"] in ids:
                        continue
                    return None
                continue
            body = text[start.end() :]
            if _UNSAFE.search(body) or _CONTROL.search(body):
                return None
            fact = assignment.fullmatch(body)
            edge = _EDGE.fullmatch(body)
            if fact or edge:
                choices.append((event["id"], start["version"], fact, edge))
            elif field in body or re.search(_REL, body) or _REVISION.search(body):
                return None
        if len(choices) != 1:
            return None
        key, version, fact, edge = choices[0]
        if version:
            if (requested and requested != version) or (edition and edition != version):
                return None
            edition = version
        ids.add(key)
        if fact:
            if requested and not edition:
                return None
            return ids, fact["value"]
        target = edge["name"]
        if not _entity(target) or re.fullmatch(_VERSION, target):
            return None
    return None


def bind(events, *, target, question, proposal):
    """Change only refs of a parsed answer with a unique, complete literal proof."""
    if type(proposal) is not dict or proposal.get("action") != "answer":
        return proposal
    if proposal.keys() != {"action", "value", "refs"}:
        return proposal
    value, refs = proposal["value"], proposal["refs"]
    if (
        type(events) is not list
        or not 1 <= len(events) <= 32
        or not all(_clear(s) for s in (target, question, value))
        or type(refs) is not list
        or not refs
        or any(type(r) is not str for r in refs)
        or len(set(refs)) != len(refs)
        or _CONTROL.search(value)
        or _UNSAFE.search(value)
        or re.search(r"[，,、；;。！？!?]|[一-鿿](?:和|与|或)[一-鿿]", value)
    ):
        return proposal
    delivered = set()
    for event in events:
        if (
            type(event) is not dict
            or event.keys() != {"id", "text", "kind"}
            or not all(_clear(s) for s in event.values())
            or not _EVENT.fullmatch(event["id"])
            or event["id"] in delivered
            or event["kind"] not in _KINDS
        ):
            return proposal
        delivered.add(event["id"])
        if event["id"] in refs and (
            _CONDITION.search(event["text"])
            or event["kind"] in ("policy", "state")
            and _REVISION.search(event["text"])
        ):
            return proposal
    if not set(refs) <= delivered:
        return proposal
    query = _query(target, question)
    if not query:
        return proposal
    proof = _path(events, *query)
    if not proof:
        return proposal
    ids, literal = proof
    if literal not in (value, f"“{value}”", f"「{value}」", f'"{value}"') or ids == set(refs):
        return proposal
    return {**proposal, "refs": [e["id"] for e in events if e["id"] in ids]}
