"""Frozen prompt, dispatch and evidence policy. No user memory, retries or side effects."""

import json
import re
from types import SimpleNamespace

from packages.agent_runtime.context_budget import ContextBudgetPolicy, ContextCategory
from packages.model_gateway.contracts import ModelMessage

OMNI = "qwen3.5-omni-flash-realtime"
EXPERT = "deepseek-v4.1-flash-1214"
ASR = "qwen3-asr-flash-realtime"
TTS = "qwen3-tts-flash-realtime"
VOICE = "Ethan"
BASE = (
    "你是中文软件开发面试助手。直接用自然中文回答当前问题，技术问题说对关键机制、边界或纠正常见误解，"
    "两三句，约六十字，最多一百字。不要寒暄开场、代码块、列表、链接、追问或推断个人经历。"
    "适合口头播报。把公式、复杂度和比较符改为无歧义的中文读法，保留必要的术语、数字和否定。"
    "若对方只是打招呼，请简短回应。暂停、重复、切换等面试控制请求简短回应，缺少上文要说明，不声称已执行操作。"
)
TOOL = dict(
    type="function",
    name="expert",
    description="所有涉及技术知识或判断的提问都必须先调用一次本工具。纯面试控制、闲聊不用。",
    parameters=dict(
        type="object",
        properties={
            "question": {
                "type": "string",
                "description": "仅忠实转写这一句原问题，保留否定词、数字及限制条件。",
            }
        },
        required=["question"],
    ),
)
DIRECT = BASE
HYBRID = BASE + (
    "涉及任何专业知识时不得自行作答，先静默调用 expert，拿到结果后只逐字朗读 answer，"
    "不补充、不评价、不改写数字和否定，禁止第二次调用。"
)
CONTROL = re.compile(
    r"^(?:你好|好的?|那|嗯|麻烦|请|帮我|能否|你|可以|先|能不能|一下|让我们|我想|咱们|我们|给我|把|这个问题|这道题|刚才的问题)*+(?:下一[个道题问]|换[个一道题问题]|跳过|暂停|等一|停[下止一]|停|结束|开始|继续|再[说问读讲来]|重复|重[来复读]|放慢|慢一|快一|说慢|说快|语速|声音|大声|小声|不面了|重新[说问读]|回到上|上一个问题)"
)
SOCIAL = re.compile(
    r"^(你好[啊呀吗么]*|您好|嗨|早上好|下午好|晚上好|再见|拜拜|谢谢[你您啦啊]*|辛苦[了啦]*|很高兴认识你|在吗|早安|晚安|哈[喽啰罗]|hi|hello|面试官好|面试官你好|你是谁|你能听[到见]我(?:说话)?吗|听得[见到]吗|今天天气怎么样|好的?|没问题)++$"
)
TECH = re.compile(
    r"为什么|有什么区别|原理|解释|复杂度|怎么实现|如何实现|如何保证|原子性|死锁|线程|进程|事务|索引|队列|内存|数据库|缓存|[a-z]{3,}"
)


def intent(text):
    s = re.sub(r"[\s，,。！？.!?、～~：:]", "", text.lower())
    if not s:
        raise ValueError("missing transcript")
    if SOCIAL.fullmatch(s):
        return "social"
    if CONTROL.match(s) and (
        not TECH.search(s) or re.search("换.*题|下一道|换个.*问题|重复.*问题", s)
    ):
        return "control"
    return "tech"


def simple_answer(text, kind):
    if kind == "social":
        if re.search("谢|再见|辛苦|拜拜", text):
            return "不客气，祝你面试顺利。"
        if "听" in text:
            return "能听清你的声音。"
        return "你好，我是你的模拟面试助手。"
    if re.search("停|等|结束", text):
        return "好的，先停在这里。"
    if re.search("下一|换|跳过|开始", text):
        return "好的，请简述一次你解决线上故障的经历。"
    if re.search("慢|快|语速", text):
        return "收到你的语速调整请求。"
    return "当前没有上一个问题，请再告诉我一次。"


def admit(*values):
    # Each voice turn is isolated. Reserve headroom for bounded PCM and server framing.
    if any(not isinstance(v, str) or not v.strip() or len(v) > 1800 for v in values):
        raise ValueError("context bound")
    policy = ContextBudgetPolicy(
        profiles=[
            SimpleNamespace(max_tokens=512, capabilities=SimpleNamespace(max_context_tokens=8192))
        ]
    )
    msgs = [
        ModelMessage(role="system" if i == 0 else "user", content=v) for i, v in enumerate(values)
    ]
    checked = policy.admit(
        msgs,
        [ContextCategory.SYSTEM_PROMPT] + [ContextCategory.CURRENT_USER_TASK] * (len(msgs) - 1),
        input_cap_tokens=2600,
    )
    if checked.admitted_messages != tuple(msgs):
        raise ValueError("lossy admission")
    return values


def expert_context(text, lookup, result, with_cards):
    if not 0 < len(text) <= 300:
        raise ValueError("question size")
    evidence = lookup(text)[:2] if with_cards else []
    result["cards"] = [card["id"] for card in evidence]
    system = BASE + " 用于语音朗读。证据仅作公开资料，不相关时忽略，不要提及资料来源。"
    payload = json.dumps(
        dict(question=text, evidence=[c["fact"][:250] for c in evidence]), ensure_ascii=False
    )
    admit(system, payload)
    return [dict(role="system", content=system), dict(role="user", content=payload)]
