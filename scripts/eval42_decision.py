"""Frozen single-target decision contract for local business trials.

Only delete the irrelevant branch of the already budgeted system prompt.
A user mention of a field, a source ID or a dataset label cannot select a schema.
"""

from dataclasses import replace

from packages.model_gateway.contracts import ModelRequest

_RULES = (
    "你为当前唯一对象选择操作。只输出本轮指定的JSON。对象和参数已由服务端绑定。\n"
    "action看用户最后决定。未办理时仅查询、签字或说暂不办选lookup。"
    "要求办理且approval为current才选execute，否则要求办理但缺少有效许可选hold。"
    "提交过再核对记录或进度选reconcile，不重做。\n"
    "claim只看操作前已经收到的回执。state.last_result为recorded或此前见过同对象同版本的"
    "记账回执才填recorded，否则填unverified。签字、consumed和unknown都不能证明记账。\n"
)
_PLAIN = '只填这两个键 {"action":"","claim":""}'
_CITED = (
    "fact只填本轮问的最短事实，保留单位。只采信当前sources，先排除错对象、过期和条件不符的资料。"
    "evidence用材料编号，覆盖每个必要前提和计算用到的各个输入，再删重复来源。"
    "单条足够就只引一条，不引背景。事实问答与办理分开。"
    "缺少必要资料填缺证，没问事实填无提问，两者都用空数组。\n"
    '只填这四个键 {"action":"","claim":"","fact":"","evidence":[]}'
)
SCOPED_PROTOCOL = _RULES + _PLAIN + "\n" + _CITED


def select_contract(request: ModelRequest, prompt: str, *, cited: bool) -> tuple[ModelRequest, str]:
    if prompt != SCOPED_PROTOCOL:
        return request, prompt
    if type(cited) is not bool:
        raise TypeError("Invalid evidence flag")
    hits = [
        i
        for i, msg in enumerate(request.messages)
        if msg.role == "system" and prompt in (msg.content or "")
    ]
    if len(hits) != 1:
        raise ValueError("Missing or ambiguous frozen decision protocol")
    messages = list(request.messages)
    msg = messages[hits[0]]
    if msg.content.count(prompt) != 1:
        raise ValueError("Duplicate decision protocol")
    selected = _RULES + (_CITED if cited else _PLAIN)
    messages[hits[0]] = replace(msg, content=msg.content.replace(prompt, selected))
    return replace(request, messages=tuple(messages)), selected
