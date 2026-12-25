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
    "问答与办理分开。只用本轮sources，核对对象、版本、条件。"
    "没问事实时fact固定为无提问。资料不足以判断时fact固定为缺证，"
    "不要用否定答案代替缺证。以上两类evidence均为[]。"
    "若依据充分，fact只写最短答案，保留单位。evidence填最少的材料编号。"
    "先列必要前提，每个前提都要覆盖，尤其是规则的适用条件和计算的各项输入。"
    "能独立答全的材料任选一份就停止。否则只组合互补材料，"
    "逐条试删，删后仍能推出同一结论的不要引用。\n"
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
