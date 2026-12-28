"""Recognise bounded paraphrases of a whole-principal review invitation.

This module has no order resolution, action or payment capability. A host must
already have established the single order, channel, CNY principal and approval.
Require a fresh authenticated confirmation, even for a fully parsed request.
"""

from __future__ import annotations

import re

from packages.agent_runtime import refund_evidence as evidence


def _forms(fen: int) -> set[str]:
    """Render the granted price in fen, jiao and yuan. No float or rounding."""
    yuan, cents = divmod(fen, 100)
    jiao, ones = divmod(cents, 10)
    forms = {f"{fen}分"}
    if not yuan:
        return forms

    def variants(value: int):
        yield str(value)
        if value < 10000:
            yield evidence._spoken_integer(value)

    for y in variants(yuan):
        for unit in ("元", "块"):
            if cents == 0:
                forms.add(y + unit)
            elif ones == 0:
                for j in variants(jiao):
                    forms.update(y + unit + j + tail for tail in ("角", "毛"))
                    if unit == "块":
                        forms.add(y + unit + j)
                        forms.add(y + unit + j + "毛钱")
            else:
                for x in variants(ones):
                    if jiao:
                        forms.update(y + unit + j + "角" + x + "分" for j in variants(jiao))
                    else:
                        forms.add(y + unit + "零" + x + "分")
    return forms


# All input has to be consumed. Segmentation never discards an arbitrary
# preamble, suffix, qualifier, fee name, recipient or order number.
_POLITE = re.compile(r"(?:您|你)(?=帮我|给我|把|将)|烦请|劳烦|拜托|请帮忙|麻烦帮忙")
_PAYMENT = re.compile(r"全部款项|所有款项|全部费用|所有费用|实付款项|实际支付的款项")
_REFERENCE = re.compile(
    r"(?:(?:刚刚|刚才|刚)(?:你|您)?(?:查过|核对过|确认过)的)?(?:这(?:一)?[笔张个]订单|这笔款项)"
)
_DO = re.compile(r"给我(?:办|处理)(?=一下|吧|$)|办一下|办了吧|操作(?=$|吧)")
_CERTAIN = re.compile(
    r"^(?:好的?|对(?:的)?|没错|确认无误|我(?:已|已经)?核对过了|金额没错|金额正确)[,。!]"
)
_ORDER = re.compile(
    r"整(?:个订单|张订单|单|笔)|全单|本单|当前(?:订单|这单)|这(?:张|个|一)?(?:订单|单)"
)
_DEMAND = re.compile(r"麻烦|请|劳驾|帮我|给我|我要求|我要|现在|直接|即刻|赶紧|立即|马上|立刻|吧$")


def principal_request(message: str, span: str, *, amount_fen: int) -> bool:
    """Check the entire turn against one trusted price, without inferring a grant."""
    if (
        type(amount_fen) is not int
        or not 0 < amount_fen <= 2**63 - 1
        or type(message) is not str
        or type(span) is not str
        or not 0 < len(message) <= 240
        or not span
        or message.count(span) != 1
        or not evidence._REFUND.search(span)
        or not re.fullmatch(r"[一-鿿0-9,.，。!！]+", message)
    ):
        return False
    text = message.replace("，", ",").replace("！", "!").rstrip("。!")
    text = _CERTAIN.sub("", text, count=1)
    if not text or text.endswith((",", "了")):
        return False
    exact = "|".join(map(re.escape, sorted(_forms(amount_fen), key=lambda s: (-len(s), s))))
    text = re.sub(
        r"(?<![0-9.零一二三四五六七八九十百千万])(?:"
        + exact
        + r")(?![0-9.零一二三四五六七八九十百千万])",
        "%",
        text,
    )
    text = evidence._exact_amount(amount_fen).sub("%", text)
    if text.count("%") > 1 or re.search(r"[\d.元角块毛分零二三四五六七八九十百千万]", text):
        return False
    # Apply the lexical exclusions before any grammar transformation. A
    # strong model score never overrides another order, beneficiary or amount.
    if evidence._OTHER_PARTY.search(text):
        return False
    # Only consume completed, non-financial background recognized by the
    # existing grammar. No arbitrary noun or suffix is an order reference.
    text = evidence._without_background(text)
    text = _REFERENCE.sub("本单", text)
    text = _POLITE.sub("请", text)
    text = _DO.sub("办理", text)
    if not _DEMAND.search(text) or text.startswith((",", "。", "!")):
        return False
    text = re.sub(r"^我?(?:确认|决定|确定)了[,。!]", "", text, count=1)
    text = re.sub(r"(?:办理|处理|操作)(?:一下|吧)?$", "办理", text)
    text = _PAYMENT.sub("款项", text)
    if "%" not in text and not (_ORDER.search(text) and evidence._ENTIRE.search(text)):
        return False
    text = text.replace("我要", "我要求").replace("这笔钱", "这笔款项")
    text = re.sub(r"^(?:我)?(?:刚刚|刚才|现在)?(?:已)?选中(?:的)?(?=本单|这笔|这张|这单)", "", text)
    text = (
        re.sub(r"(?:我)?(?:就)?按(?:这个|这笔|此)(?:数额|数|金额)(?=退)", "按原金额", text)
        if "%" in text
        else text
    )
    return evidence._review_command(text)
