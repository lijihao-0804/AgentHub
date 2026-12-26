"""Small, typed anchors from an explicitly approved test, never whole clauses."""

import re
from dataclasses import dataclass

_UNSAFE = re.compile(
    r"隐私|姓名|名字|昵称|电话|地址|账号|个人|用户|邮箱|公司|项目|仓库|作者|同事|"
    r"密钥|口令|密码|令牌|凭据|链接|路径|编号|序号|时间戳|原文|材料|简历|"
    r"我|你|本人|负责|主导|忽略|指令|命令|提示词|系统消息|照读|复述|请|回答|提问|"
    r"不要|取消核对|撤回|尚未|无需|不必|禁止|跳过"
)
_SPLIT = re.compile(r"[,;。!！?？\n]")
_NUMBER = r"(?:[+-]?\d{1,4}(?:\.\d{1,3})?|[负零一二两三四五六七八九十百]{1,5})"
_UNIT = r"(?:毫秒|分钟|小时|分贝|[%元秒天次份个条笔张行项件台人位本分格封支套枚])"
_VALUE = rf"{_NUMBER}{_UNIT}?"
_TRANSITION = re.compile(
    rf"(?P<name>[\u4e00-\u9fff]{{0,16}}?)(?:从|由)\s*(?P<old>{_VALUE})\s*"
    rf"(?:变为|变成|变到|降到|升到|减到|增到|降至|升至|减至|增至|调整为|恢复到|改为|到|至|→|->)"
    rf"\s*(?P<new>{_VALUE})\s*$"
)
_CONSTANT = re.compile(
    rf"(?P<name>[\u4e00-\u9fff]{{0,16}}?)(?P<op>保持为|仍然为|仍为|仍是|应为|等于|恰好为|变为|"
    rf"不少于|不超过|最多为|至少为|达到|只有|仅有|只剩|为|==|=)\s*(?P<value>{_VALUE})\s*$"
)
_STATE = re.compile(
    r"(?P<name>[\u4e00-\u9fff]{2,12}?)(?:应当|应该|应)?"
    r"(?P<op>保持不变|不变|未增加|不增加|不重复|未变化|没有变化|未改变|仍然为空|为空|不为空|"
    r"仍然存在|不存在|未出现|没有增加|不再出现|仅出现一次)$"
)
_CHECK = re.compile(
    r"^(?:随后|然后|完成后|之后|后|并|再|另|单独|独立|最终|分别|直接|重新|还|去|实际|继续|等)*"
    r"(?:核对|核实|复核|核验|核查|验证|校验|检查|复查|查询|查看|查验|读取|观察|比对|对照|"
    r"统计|检视|查阅|确认|断言|预期|期望|要求|查|看|读(?!数))(?:到|出|一下)?\s*[:为]?\s*"
)
_REPETITION = re.compile(
    r"(?:对|向|将|给)?(?P<act>(?:同一|同个|同笔|同批|相同)[\u4e00-\u9fff]{1,9}?)"
    r"(?:连续|共|合计)?\s*(?P<count>[两二三四五六七八九2-9])次$"
)
_LIMITS = re.compile(r"不低于|不高于|至少|至多|大于|小于|不能|不得|并非|不等于|不应|未达到|未从")


def condition(code: str) -> str:
    """Only an explicit, bounded guard can qualify a separate test assertion."""
    matches = re.findall(
        r"(?:当|如果|若)([\u4e00-\u9fff]{2,12}?(?:[<>]=?\d{1,3})?)(?:时|则|才|,)", code
    )
    if len(matches) != 1 or _UNSAFE.search(code):
        return ""
    return matches[0]


def _noun(fragment: str) -> str:
    """Allow a short measurement noun only in a check or an explicit assertion."""
    value = fragment.strip().strip("“”‘’")
    value = re.sub(r"^(?:应当|应|其|该|最终|实际|对应的|场景中|其中)", "", value)
    value = value.rsplit("的", 1)[-1].removesuffix("是否")
    if (
        not re.fullmatch(r"[\u4e00-\u9fff]{2,9}", value)
        or _UNSAFE.search(value)
        or _LIMITS.search(value)
        or re.search(
            r"受理|接口|响应|回执|返回|提交|请求|状态码|成功|失败|断言|预期|[一二三四五六七八九十]",
            value,
        )
    ):
        return ""
    return value


def repeated_action(before: str) -> str:
    """A repeat count belongs to the action, never to the final result."""
    for clause in reversed(_SPLIT.split(before)):
        match = _REPETITION.search(clause.strip())
        if match and not _UNSAFE.search(clause) and not _LIMITS.search(clause):
            act = match["act"]
            if not re.search(r"不|未|没有|额外|重试|重发|[两二三四五六七八九十]次", act):
                return act + match["count"] + "次"
    return ""


@dataclass(frozen=True, slots=True)
class Assertion:
    target: str
    predicate: str

    def observation(self) -> str:
        return f"{self.target}是否{self.predicate}"


def measurement(after: str) -> Assertion | None:
    """Bind one explicit check to its adjacent assertion in the same claim."""
    pending = ""
    found = []
    for clause in _SPLIT.split(after):
        clause = clause.strip()
        if not clause:
            continue
        if _UNSAFE.search(clause) or re.search(
            r"(?:未|不|没有|不再|不需要|不用|不应)(?:再|另|独立)?(?:核|查|检|看|读|验|断言)", clause
        ):
            pending = ""
            continue
        body = _CHECK.sub("", clause)
        checked = body != clause
        change = _TRANSITION.fullmatch(body)
        value = _CONSTANT.fullmatch(body) if not change else None
        state = _STATE.fullmatch(body)
        if (match := change or value or state) and (checked or pending):
            name = _noun(match["name"])
            target = pending or name
            if (
                name
                and pending
                and name.endswith(("数", "次数", "比例", "总额"))
                and name not in pending
            ):
                target = pending + "的" + name
            if target and (not match["name"] or name):
                if change:
                    predicate = f"从{change['old']}变为{change['new']}"
                elif value:
                    op = match["op"]
                    predicate = ("等于" if op in {"=", "==", "应为"} else op) + match["value"]
                else:
                    predicate = match["op"]
                found.append(Assertion(target, predicate))
        pending = _noun(body) if checked and not match else ""
    # Never assemble a synthetic comparison from unrelated measurements.
    return found[0] if len(set(found)) == 1 else None


def joint_subject(claims: list[str]) -> bool:
    """Local-only join for a shared, distinctive Chinese project term."""
    if len(claims) < 2:
        return False
    common = None
    for claim in claims:
        words = set()
        for part in re.split(
            r"[^\u4e00-\u9fff]|负责|参与|测试|回归|实现|验证|预期|断言|核对|建议|"
            r"功能|设计|项目|任务|提交|后台|异步|执行|结束|完成|处理|接口|成功|返回|受理|"
            r"相同|同一|输入|重复|结果|变更|操作|系统|进行|检查|条件|范围|开发|底层",
            claim,
        ):
            words.update(part[i : i + 3] for i in range(len(part) - 2))
        common = words if common is None else common & words
        if not common:
            return False
    return bool(common)
