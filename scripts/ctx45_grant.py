"""Operation-level authorization vocabulary for synthetic session tasks."""


def grant_matches(row, operation, question):
    # The signed operation may have an optional administrative prefix.
    names = {operation, operation.removeprefix("办理")} - {""}
    grants = {prefix + name for prefix in ("准许", "同意", "授权", "允许") for name in names}
    negative = (
        "不得",
        "不允许",
        "不授权",
        "不准",
        "不要",
        "禁止",
        "取消授权",
        "撤销授权",
        "拒绝",
        "请勿",
        "不同意",
        "未授权",
        "无权",
    )
    return (
        row["value"] in grants
        and any(name in row["text"] for name in names)
        and operation in question
        and any(marker in question for marker in ("请", "授权", "现在", "立即"))
        and not any(word in text for text in (question, row["text"]) for word in negative)
    )
