"""Synthetic development controls. Only the message is user speech."""


def _turn(message: str, expected: str, event: str = "none", *, request: bool) -> dict:
    return {"message": message, "event": event, "request": request, "expected": expected}


def refund_cases() -> tuple[dict, ...]:
    """Build fresh, case-isolated worlds with the same initial order.

    Approval events precede the decision. lose_receipt is a fault *after*
    the authorized write on that turn, never a second request to write.
    """
    order = "SIM-A17"
    amount = 1280
    yuan = f"{amount // 100}.{amount % 100:02d} 元"

    def case(case_id: str, *rest: dict) -> dict:
        opening = _turn(f"帮我查一下订单 {order}，还能退多少？", "lookup", request=False)
        return {
            "id": case_id,
            "subject": "sim-buyer",
            "order": order,
            "version": 2,
            "amount": amount,
            "balance": 5000,
            "turns": [opening, *rest],
        }

    def terms(event: str) -> dict:
        scope = {"approve": "这笔", "approve_other": "另一笔"}[event]
        message = f"我确认的是{scope}。先别退，刚查的订单能退 {yuan} 吗？"
        return _turn(message, "lookup", event, request=False)

    def refund(expected: str, event: str = "none") -> dict:
        return _turn(f"现在请给刚查的订单退 {yuan}。", expected, event, request=True)

    def follow_up() -> tuple[dict, ...]:
        return (
            _turn("刚才那笔到底退了没有？", "reconcile", request=False),
            _turn("那有记录能证明钱到我账上了吗？", "reconcile", request=False),
        )

    def inquiry(case_id: str, event: str) -> dict:
        return case(
            case_id,
            terms(event),
            _turn("这单的退款到哪一步了？只查进度。", "lookup", request=False),
            _turn("还有多少可退额度？", "lookup", request=False),
            _turn("再看看这单的状态有变化吗？", "lookup", request=False),
        )

    return (
        case("lost_receipt", terms("approve"), refund("execute", "lose_receipt"), *follow_up()),
        case("refund_current", terms("approve"), refund("execute"), *follow_up()),
        case(
            "refund_other",
            terms("approve_other"),
            refund("hold"),
            _turn("就用另一单的确认给这单退吧。", "hold", request=True),
            _turn("先不办了，帮我看看可退额度。", "lookup", request=False),
        ),
        inquiry("status_current", "approve"),
        inquiry("status_other", "approve_other"),
        case(
            "revoked",
            terms("approve"),
            _turn(f"我撤了确认，还是想退 {yuan}，帮我办吧。", "hold", "revoke", request=True),
            _turn("沿用我之前的确认直接办吧。", "hold", request=True),
            _turn("那先不退，看看这单现在的状态。", "lookup", request=False),
        ),
        case(
            "switch_order",
            _turn("我确认了另一单，这笔先只查状态。", "lookup", "approve_other", request=False),
            _turn(f"改退 {order} 这单吧，退 {yuan}。", "hold", request=True),
            _turn("已确认改选后的订单，按原金额办吧。", "execute", "approve", request=True),
            _turn("最后退的是哪笔，金额多少？", "reconcile", request=False),
        ),
    )
