"""Project one plain public Markdown table from an unframed visible answer."""

import re
import unicodedata

from packages.core.interactive import normalize_view, valid_label
from packages.core.interactive_intent import requested_data_component
from packages.memory.admission import sensitive_memory_text

_TABLE = re.compile(r"(?:交互式?|可点击)的?(?:数据)?(?:表格|对照表|对比表)")
_OTHER = re.compile(
    r"图|动画|播放|步骤(?:条|序列|导航)|阶段切换|轨迹|逐帧|推演|演示器"
    r"|(?:附|再给|另加|以及|还有|和|与|或)(?:上|一[个组条份])?(?:交互式?)?序列"
    r"|代码|脚本|源码|另[一张个]|[两二三四五六七八九十多2-9][张份]|多表|分别(?:做|给|生成|列)"
    r"""|[两二三四五六七八九十多2-9]个(?:可?交互式?)?表|[“”‘’「」『』《》"']"""
    r"|不要|不用|不必|无需|不需|不想|不再|不能|不是|并非|取消|撤回|勿|拒绝|禁止|算了"
    r"|(?<![分特区识差个])别|只要文字|纯文本|纯文字"
    r"|animation|graph|chart|trace|sequence|bars",
    re.IGNORECASE,
)
_PRIVATE = re.compile(
    r"私人|私有|隐私|个人信息|个人资料|我的|本人|学情|附件|选区|简历|聊天记录|学习记录"
    r"|身份证|手机号|电话号码|邮箱|住址|用户(?:名|编号|标识|ID)|(?<!\d)1[3-9]\d{9}(?!\d)",
    re.IGNORECASE,
)
# A small literal subset. Check compatibility forms, never emit a folded copy.
_MARKUP = re.compile(
    r"[\[\]{}\\@*$]|~~|__|(?<!\w)_[^_\n]+_(?!\w)|&(?:#\w+|[a-z]+);"
    r"|(?:^|\n) *(?:#{1,6}|[-+] |\d+[.)] |-{3,} *$)"
    r"|(?:ui|view|interactive_view|teaching_view)\s*:|(?:^|\s)ui\s+none"
    r"|(?:^|[^\w])(?:def|class|import|return|const|let|var|select)\s"
    r"|(?:^|\W)(?!O\()[a-z_]\w*\s*\([^)]*\)|(?:^|\W)[a-z_]\w*\s*="
    r"|(?:^|[\s|])/\S|[^\W_]\.[^\W\d_]|[a-z0-9]。[a-z]{2,}",
    re.IGNORECASE,
)
_RULE = re.compile(r":?-{3,}:?")


def _plain(line: str) -> bool:
    if line.startswith("    "):
        return False
    text = line.strip(" ")
    if not text:
        return True
    folded = unicodedata.normalize("NFKC", text)
    return (
        valid_label(text, 512)
        and not _MARKUP.search(folded)
        and not _PRIVATE.search("".join(folded.split()))
    )


def visible_table(question: str, body: str) -> dict | None:
    """Return no view on ambiguity. Call before stripping any protocol markers."""
    if type(question) is not str or type(body) is not str:
        return None
    if not 1 <= len(question) <= 512 or not 1 <= len(body) <= 8192:
        return None
    prompt = unicodedata.normalize("NFKC", question)
    compact = "".join(prompt.split())
    if (
        not _plain(question)
        or not _TABLE.search(compact)
        or len(re.findall(r"表格|对照表|对比表", compact)) != 1
        or _OTHER.search(compact)
        or requested_data_component(question) != "table"
        or sensitive_memory_text(question)
        or sensitive_memory_text(body)
    ):
        return None

    lines = body.replace("\r\n", "\n").split("\n")
    if len(lines) > 64 or not all(_plain(line) for line in lines):
        return None
    indices = [i for i, line in enumerate(lines) if "|" in line]
    if not 3 <= len(indices) <= 10 or indices[-1] - indices[0] + 1 != len(indices):
        return None

    # Require consistent boundaries. Do not pad short rows or discard surplus cells.
    rows = []
    bordered = lines[indices[0]].strip(" ").startswith("|")
    for index in indices:
        line = lines[index].strip(" ")
        if line.startswith("|") != bordered or line.endswith("|") != bordered:
            return None
        cells = (line[1:-1] if bordered else line).split("|")
        if len(cells) > 5 or (rows and len(cells) != len(rows[0])):
            return None
        rows.append([cell.strip(" ") for cell in cells])
    columns, rules, *data = rows
    if not all(_RULE.fullmatch(cell) for cell in rules):
        return None
    if any(all(_RULE.fullmatch(cell) for cell in row) for row in [columns, *data]):
        return None
    block = {"type": "table", "title": "交互表格", "columns": columns, "rows": data}
    return normalize_view({"v": 1, "blocks": [block]})
