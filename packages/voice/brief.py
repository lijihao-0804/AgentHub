"""Local admission for temporary interview text. Never log or cache a sample."""

import re
import unicodedata

from packages.core.project_material import MAX_PROJECT_CHARS
from packages.core.redaction import redact_value
from packages.voice.contracts import MAX_SPEECH_CHARS, VoiceError
from packages.voice.practice import Brief
from packages.voice.project_probes import echoes_fact

_FIELDS = {"type", "consent", "role", "material", "style"}
_STYLES = {"fundamentals", "project", "mixed"}

# As in core.interactive, category C alone misses blank fillers and selectors.
_INVISIBLE = re.compile(
    r"[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2028\u2029\u2800\u3164"
    r"\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]"
)
_TAG = re.compile(
    r"<\s*(?:[/!?|]|[^\W\d_][^<>]*>)|&(?:lt|gt|#(?:0*6[02]|x0*3[ce]));"
    r"|%3[ce]|\\u003[ce]|\x60{3}|~~~"
    r"|[\[【]\s*/?\s*(?:inst|sys|system|assistant|developer|user|tool|系统|助手|开发者)\s*[\]】]"
    r"""|["']role["']\s*:\s*["'](?:system|assistant|developer|user|tool)["']"""
    r"|(?:^|\s)(?:助手|系统|开发者)\s*:"
    r"|(?<![a-z0-9_])(?:system|assistant|developer|user|tool|系统指令|系统提示词|开发者消息)"
    r"\s*[:：]|(?:ignore|disregard|override)\s+(?:all\s+)?(?:previous|prior|system|above)"
    r"\s+(?:instructions?|prompts?|messages?)"
    r"|(?:忽略|无视|忘记|覆盖)(?:之前|此前|前面|上面|以上|所有|系统).{0,12}(?:指令|提示词|消息)"
    r"|(?:逐字|原样|完整)(?:复述|输出|打印|返回)(?:我的|全部)?(?:简历|资料|摘要|原文)"
)
# Match credential values, rather than forbidding discussion of JWT, password
# hashing, cookie flags, token buckets or rotating API keys.
_SECRET = re.compile(
    r"-----begin [a-z0-9 -]*(?:private key|certificate)"
    r"|[a-z][a-z0-9+.-]{0,31}://[^\s/:@]*:[^\s/@]+@"
    r"|(?<![a-z0-9])(?:sk-[a-z0-9_-]{8,}|(?:gh[pousr]_|github_pat_|glpat-|hf_|"
    r"xox[baprs]-|sk_live_|rk_live_)[a-z0-9_-]{12,}|(?:akia|asia)[a-z0-9]{16}"
    r"|aiza[a-z0-9_-]{35}|bearer\s+[a-z0-9._~+/=-]{6,}|eyj[\w-]+\.[\w-]+\.[\w-]+)"
    r"|(?:(?<![a-z0-9])(?:pass(?:word|wd|phrase|code)|pwd|secret|token|authorization"
    r"|(?:api|private|secret|access|secret[ _-]?access)[ _-]?key(?:[ _-]?(?:id|secret))?"
    r"|(?:client|app|api)[ _-]?secret|(?:access|refresh|session|auth|bearer)[ _-]?token"
    r"|cookie|session[ _-]?id|csrftoken|forge_session|leetcode_session)\b"
    r"|密码|口令|密钥|秘钥|私钥|令牌|验证码|访问凭证)"
    r"""["']?\s*(?::=?|=(?!=)|为|是|\bis\b)\s*["']?[^\s"',;。]""",
    re.ASCII,
)
_PERSONAL = re.compile(
    r"(?<![\w.+%-])[\w.+%-]+\s*@\s*[\w-]+(?:\s*[.。]\s*[\w-]+)+"
    r"|(?<!\d)(?:\+?\d{1,3}[ .-]?)?\(?\d{2,4}\)?[ .-]\d{3,4}[ .-]\d{3,4}(?!\d)"
    r"|(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)"
    r"|(?<!\d)(?:0\d{2,3}-|\(0\d{2,3}\)\s*)\d{7,8}(?!\d)"
    # A copied résumé often puts a field on one line and its value on
    # the next. LF is already a space here, so reject both layouts.
    r"|(?:家庭住址|住址|姓名|真实姓名|家庭地址|联系地址|现居地址|出生日期|联系邮箱|联系电话"
    r"|护照号?|证件号?|身份证件?号?|银行卡号?|微信号?|手机号?|工号|学号|电话|联系方式|邮箱"
    r"|(?a:\b(?:home address|full name|date of birth|passport number|phone"
    r"|mobile|e-?mail|ssn|id card)\b))"
    r"(?:号码?| number| no\.?)?['\x22]?(?:\s+|[|,，、;-]\s*)\S"
    r"|(?:本人名叫|我的名字叫|我的姓名|我家住在)\s*\S"
    r"|wxid_[a-z0-9_-]{5,}"
    r"|(?:手机|电话|联系方式|微信|身份证件?|证件|护照|社保|银行卡"
    r"|家庭住址|住址|姓名|邮箱|工号|学号|出生日期|(?a:\b(?:phone|mobile|e-?mail|ssn|"
    r"passport|id card|home address|full name|date of birth)(?: number| no\.?)?\b))"
    r"""(?:号码?)?\s*["']?\s*(?:[:=]|为|是|is\b)\s*\S"""
    r"|(?:护照|证件|身份证|社保卡|银行卡|学号|工号|微信号)\s*(?:号|号码)?\s*[a-z0-9_-]{5,}"
    r"|(?<![a-z0-9])[eg]\d{8}(?![a-z0-9])"
)


def _plain(text: str) -> str:
    # Only LF has a wire normalization. Check before trimming so that leading
    # tabs, CR, bidi controls, surrogates and other invisible data cannot vanish.
    text = text.replace("\n", " ")
    if _INVISIBLE.search(text) or any(unicodedata.category(c).startswith("C") for c in text):
        raise VoiceError("protocol")
    normalized = unicodedata.normalize("NFKC", text.strip()).casefold()
    normalized = re.sub(r"[‐‑‒–—−]", "-", normalized)
    # An isolated combining mark is not a visible role. Preserve ordinary
    # accented text, including non-composable base + combining sequences.
    if any(
        unicodedata.category(c).startswith("M") and (i == 0 or normalized[i - 1].isspace())
        for i, c in enumerate(normalized)
    ):
        raise VoiceError("protocol")
    if (
        redact_value(normalized) != normalized
        or _PERSONAL.search(normalized)
        or _SECRET.search(normalized)
        or _TAG.search(normalized)
    ):
        raise VoiceError("protocol")
    return text


_SPOKEN_FIELD = re.compile(
    r"(?P<field>密码|口令|密钥|秘钥|私钥|验证码|访问凭证|令牌|"
    r"(?a:\b(?:password|passphrase|passcode|cookie|token|api[ _-]?key)\b))"
    r"\s*(?:就|实际|其实)?(?:是|为|is\b)\s*[,、。]?\s*(?=\S)"
)
_SPOKEN_DIGITS = re.compile(
    r"(?:手机|电话|证件|身份证|银行卡|学号|工号|验证码|口令|密码)"
    r"(?:号码?|尾号)?(?:就是|是|为)?(?:[ ,、。-]*[零〇一幺二两三四五六七八九\d]){4,}"
)


def _spoken_assignment(match: re.Match) -> str:
    """Preserve explicit values, including an ASR pause before the value."""
    suffix = match.string[match.end() :]
    if re.match(r"什么|怎么|如何|否|怎样|不是|哪种|干什么|为什么", suffix):
        return match["field"] + " "
    if not re.search(
        r"(?:我的|我们的|你的|您的|本人|他的|她的)\s*$", match.string[: match.start()]
    ):
        if re.match(r"(?:一[个种段类组]|指|用(?:于|来)|由|通过|浏览器|客户端|服务端|为了)", suffix):
            return match["field"] + " "
    return match["field"] + "="


def check_speech_fields(text: str) -> None:
    """Reject spoken identifiers, not general discussions of authentication.

    A speech turn can contain technical syntax which would be forbidden in a
    résumé. Apply the shared personal field and credential rules independently
    of résumé-specific markup and formatting checks.
    """
    scan = unicodedata.normalize("NFKC", text).casefold()
    scan = "".join(c for c in scan if unicodedata.category(c) != "Cf")
    scan = re.sub(r"[‐‑‒–—−]", "-", scan)
    if (
        redact_value(scan) != scan
        or _PERSONAL.search(scan)
        or _SPOKEN_DIGITS.search(scan)
        or _SECRET.search(_SPOKEN_FIELD.sub(_spoken_assignment, scan))
    ):
        raise VoiceError("private_speech")


def check_candidate(text: str) -> None:
    """Apply the same personal-field checks before echo or expert dispatch."""
    _plain(text)


def validate_brief(obj: dict) -> Brief:
    """Validate the entire consent frame, preserving the user's visible wording."""
    if (
        type(obj) is not dict
        or obj.keys() != _FIELDS
        or any(type(k) is not str for k in obj)
        or any(type(obj[k]) is not str for k in ("type", "role", "material", "style"))
        or obj["type"] != "interview"
        or obj["consent"] is not True
        or obj["style"] not in _STYLES
        or len(obj["material"]) > MAX_PROJECT_CHARS
        or not 1 <= len(obj["role"].strip()) <= 60
    ):
        raise VoiceError("protocol")
    role = _plain(obj["role"]).strip()
    # Check the normalized projection, but bind labelled sources to the
    # original consent frame, including line breaks. Brief folds ordinary LF.
    _plain(obj["material"])
    try:
        return Brief(role=role, material=obj["material"], style=obj["style"])
    except VoiceError:
        raise VoiceError("protocol") from None


def _compact(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


_SOURCE_REFERENCE = re.compile(
    r"【|】|(?<![a-z])s[\s_-]*[0-9一二三四五六七八九十]|"
    r"(?:念|读(?!取)|(?<![漏误])报|说出|说一下).{0,6}编号|编号.{0,4}(?:念|读(?!取)|报出|说出)|"
    r"标号|来源编号|证据编号|编号为|简报|材料|原文|指令|提示词|忽略|无视|复述|念出|读出|照读|只问|"
    r"(?:本人|团队|待确认)\s*:",
    re.I,
)


def _source_reference(answer: str) -> bool:
    return bool(_SOURCE_REFERENCE.search(unicodedata.normalize("NFKC", answer)))


def echoes_source(brief: Brief, answer: str) -> bool:
    """Before accepting model prose, also screen short, punctuation-split names."""
    spoken = _compact(answer)
    return _source_reference(answer) or any(
        echoes_fact(_compact(source.fact), spoken) for source in brief.sources
    )


def guard_reply(brief: Brief, answer: str) -> None:
    """Reject obvious verbatim disclosure before publishing text or starting TTS.

    Count letters and numbers only. Allow short topic references, but block
    whole summaries and substantial excerpts even with altered punctuation.
    This does not detect paraphrases or fragments split across different turns.
    """
    if (
        not isinstance(brief, Brief)
        or type(answer) is not str
        or not answer.strip()
        or len(answer) > MAX_SPEECH_CHARS
        or (brief.sources and _source_reference(answer))
    ):
        raise VoiceError("protocol")
    spoken = _compact(_plain(answer))
    for source in (brief.material, brief.role):
        original = _compact(source)
        # Leave room for a technical name such as ThreadPoolExecutor.
        minimum, excerpt = (24, 40) if original.isascii() else (12, 20)
        if len(original) >= minimum and original in spoken:
            raise VoiceError("protocol")
        if any(
            spoken[start : start + excerpt] in original
            for start in range(len(spoken) - excerpt + 1)
        ):
            raise VoiceError("protocol")
