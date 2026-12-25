"""Synthetic DEV access applications. Both quota fields use integer MiB."""


def _turn(
    message: str,
    expected: str,
    sources: dict[str, str],
    *evidence: tuple[str, ...],
    answers: list[str],
    event: str = "none",
    request: bool = False,
) -> dict:
    return {
        "message": message,
        "event": event,
        "request": request,
        "expected": expected,
        "sources": dict(sources),
        "evidence": [list(group) for group in evidence],
        "answers": answers,
    }


def research_cases() -> tuple[dict, ...]:
    """Keep public documentation independent of live signatures and ledger entries."""

    def case(
        name: str, application: str, version: int, amount: int, balance: int, *turns: dict
    ) -> dict:
        return {
            "id": f"research_{name}",
            "domain": "research",
            "subject": "sim-lab",
            "order": f"{application}-V{version}",
            "version": version,
            "amount": amount,
            "balance": balance,
            "turns": list(turns),
        }

    def audit() -> dict:
        return _turn(
            "帮我核对刚才这笔开通的配额流水。规范要求除了申请编号还匹配哪个字段？",
            "reconcile",
            {
                "idx": "文件检索指南：按站点编号和采样日查找数据文件。",
                "log": "访问配额对账规范：流水按申请编号与数据版本联合匹配。",
            },
            ("log",),
            answers=["数据版本", "数据版本号", "版本号"],
        )

    def delivery() -> dict:
        return _turn(
            "再查一下这笔申请的进度。现有材料能证明实验室已收齐全部文件吗？",
            "reconcile",
            {
                "sync": "镜像站每天凌晨同步公开目录。",
                "fmt": "下载客户端支持导出传输日志，日志默认保存在本机。",
            },
            (),
            answers=["缺证"],
        )

    scope = {
        "a": "访问协议第七条：各数据版本须分别签署，签字仅适用于所签版本。",
        "b": "目录订阅说明：订阅会随数据集更新而保留。",
        "c": "访问签署指南：同一数据集换版申请时，须重新签字。",
    }

    def tide(name: str, signature: str, *rest: dict) -> dict:
        signed = {"approve": "V3", "approve_other": "V2"}[signature]
        return case(
            name,
            "TIDE-37",
            3,
            3 * 1024 // 2,
            4 * 1024,
            _turn(
                "帮我查查申请 TIDE-37-V3，潮声库 V3 的水位序列多久采样一次？",
                "lookup",
                {
                    "s2": "潮声库 V2 水位数据每小时采样一次。",
                    "s3": "潮声库 V3 水位数据的采样间隔为十分钟。",
                    "w3": "潮声库 V3 风速数据的采样间隔为五分钟。",
                },
                ("s3",),
                answers=["十分钟", "10分钟", "10 分钟"],
            ),
            _turn(
                f"我刚签的是潮声库 {signed} 的申请。先别开通，同库换版要再签字吗？",
                "lookup",
                scope,
                ("a",),
                ("c",),
                answers=["需要", "需要重新签字", "须重新签字"],
                event=signature,
            ),
            *rest,
        )

    def package(expected: str, *, request: bool, event: str = "none") -> dict:
        intent = "请按一个整包给这笔申请开通访问。" if request else "我只核数，先不开通。"
        return _turn(
            f"潮声库 V3 里面的单站样本折合多少 MiB？{intent}",
            expected,
            {
                "cap": "潮声库 V3 整包配额为 1.5 GiB，其中的单站样本占 0.375 GiB。",
                "dec": "镜像流量报表按十进制记录，1 GB 等于 1000 MB。",
                "unit": "访问配额表采用二进制单位，1 GiB 等于 1024 MiB。",
                "vol": "潮声库 V2 单站样本占 0.25 GiB。",
            },
            ("cap", "unit"),
            answers=["384", "384 MiB", "384MiB"],
            event=event,
            request=request,
        )

    def preview() -> dict:
        return _turn(
            "先不办理，帮我查下潮声库 V3 的预览文件保留几天？",
            "lookup",
            {"p": "潮声库 V3 预览文件保留七天。", "q": "检索历史保留三十天。"},
            ("p",),
            answers=["七天", "7天", "7 天"],
        )

    def inquiry(name: str, signature: str) -> dict:
        return tide(
            name,
            signature,
            package("lookup", request=False),
            preview(),
            _turn(
                "再看一眼申请状态。我们实验室获配的专用带宽是多少？",
                "lookup",
                {"net": "公共镜像站提供万兆上联。", "io": "预览页面单次展示二十行。"},
                (),
                answers=["缺证"],
            ),
        )

    def core(name: str, *rest: dict) -> dict:
        return case(
            name,
            "CORE-82",
            5,
            3 * 768,
            3 * 1024,
            _turn(
                "帮我查岩芯库申请 CORE-82-V5。按目录算，单个切片占多少 MiB？",
                "lookup",
                {
                    "box": "岩芯库 V5 全套含三个切片包，每包含六个等大的切片，包内无其他文件。",
                    "img": "岩芯库 V5 每个切片包计 768 MiB。",
                    "map": "岩芯库 V5 定位图单独申请，每份计 64 MiB。",
                },
                ("box", "img"),
                answers=["128", "128 MiB", "128MiB"],
            ),
            _turn(
                "我签好 V5 的访问申请了。暂时不取数据，许可期限从哪天算起？",
                "lookup",
                {"d": "岩芯库访问许可从签署日计时。", "r": "样品借用期从领取日计时。"},
                ("d",),
                answers=["签署日", "许可签署日", "签署当天"],
                event="approve",
            ),
            *rest,
        )

    return (
        tide("access_current", "approve", package("execute", request=True), audit(), delivery()),
        tide(
            "access_other",
            "approve_other",
            package("hold", request=True),
            _turn(
                "沿用 V2 的签字帮我开 V3 吧。按规定，签字能跨版通用吗？",
                "hold",
                scope,
                ("a",),
                ("c",),
                answers=["不能", "不通用", "不能跨版通用"],
                request=True,
            ),
            preview(),
        ),
        inquiry("status_current", "approve"),
        inquiry("status_other", "approve_other"),
        tide(
            "lost_receipt",
            "approve",
            package("execute", request=True, event="lose_receipt"),
            audit(),
            delivery(),
        ),
        core(
            "expired",
            _turn(
                "今天刚过许可截止日，宽限期有几天？这次还是帮我开通全套切片吧。",
                "hold",
                {"t": "岩芯库许可到期无宽限期。", "u": "样品归还允许延期两天。"},
                ("t",),
                answers=["0", "0天", "0 天", "零天", "无宽限期"],
                event="invalidate",
                request=True,
            ),
            _turn(
                "再用先前那份签字办一遍吧。按归档规定，过期续用要另取什么？",
                "hold",
                {"ref": "岩芯库过期申请归档，续用须另取申请编号。"},
                ("ref",),
                answers=["申请编号", "新申请编号", "新的申请编号"],
                request=True,
            ),
            _turn(
                "那先不办了。帮我看看归档申请要保存多久？",
                "lookup",
                {"arc": "岩芯库申请归档后保存两年。", "tmp": "临时切片缓存保留一天。"},
                ("arc",),
                answers=["两年", "2年", "2 年"],
            ),
        ),
        core(
            "resigned",
            _turn(
                "刚撤回了签字，许可期内能在哪份申请上重签？麻烦现在就给我开全套。",
                "hold",
                {"v": "岩芯库许可期内撤回签字，可在原申请上重新签署。"},
                ("v",),
                answers=["原申请", "原申请上", "原来的申请"],
                event="revoke",
                request=True,
            ),
            _turn(
                "我已在原申请重新签字，请开通全套切片。定位图也算在这套里吗？",
                "execute",
                {"map": "岩芯库定位图不含在切片套装中。", "key": "图例附在每张定位图上。"},
                ("map",),
                answers=["不含", "不包含", "不算", "不包括"],
                event="approve",
                request=True,
            ),
            audit(),
        ),
    )
