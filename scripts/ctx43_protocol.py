"""Matched policy assignment and input reconstruction for a frozen paired study."""

from __future__ import annotations

import json
from collections import defaultdict
from hashlib import sha256
from random import Random

from scripts.ctx43_access import authorize, grant
from scripts.ctx43_budget import admit, estimate
from scripts.ctx43_cases import validate_cases
from scripts.ctx43_panel import digest
from scripts.ctx43_trial import PROMPT, RESERVE, current, project, render, selection_window, trial
from scripts.ctx43_wire import prepare

# Same distractor pool in both arms. Every record is independently authorized
# for this synthetic actor. None is a document copied from a development case.
_BACKGROUND = (
    "仪器盘点显示，五号箱外标签磨损，已补录外观、刻度和检验日期。清点员在交班记录注明，雨后仓库换气扇需要继续运行，工具架旁留有防滑垫。",
    "档案接收员在扫描缩略图时发现照片背面还有一枚旧章。馆员逐页补上年代与目录号，尚未完成的小册子转交晚班整理。登记卡的页码按装订次序填写。",
    "本月库房耗材抽查采用两组独立称重。第一组读数在校准后重新记录，第二组保留仪表原始刻度，避免把包装自重加进净重。托盘分开放置。",
    "航线图展示区收到两张纸质意见单，第一张建议提高图例字号，另一张希望提供更低的挂架。两项意见合并归档，前台随后更新了当日访客统计。",
    "质控员用新标签标记了青色样本的来源，原标签因日期模糊退回。台账记录的是容器外径，内层尺寸另存于质检摘要，单位均为毫米。",
    "临时库的保管期限已经变更，北区原本周二开放，后改周三。南区按原值班表执行。借阅登记由保管员逐一核对，闭馆前整理钥匙与门卡。",
    "备品发放清单已转入电子档。旧表内的序号只用于核对照片，调整过的行号写在副本右上方。复核员保留纸质签收单备查，当班登记已结束。",
    "活动室投影设备已经完成更换。接收人逐项检查型号、线缆与使用说明，登记了外包装上的轻微压痕，音量旋钮和遥控器均能正常操作。",
    "检查点已完成整理，批次封签和处置日期另附。旧的流转单随档案分类保留，如需复核，请核对当日归档记录中的变更时间及复核意见。",
    "车棚维修单已经由巡查员签收。更换灯座后留存了新旧零件的照片，每个维修点的照片都带有尺子和编号，后续复查发现一处螺钉松动，已重新拧紧。",
    "茶园样本库修订了运输记录，北坡样本的采集位置以补登的测绘表为准，放在第一层的纸袋经过复称。交接人员已确认少数包装的颜色与说明书不同。",
    "夜班保管员记录了通道照明、装卸口和应急物品的使用情况。损坏的托盘已经贴上返修标签，替补托盘在第二通道暂存，所有交接物都按类别分别登记。",
    "观景船维修材料于上周抵达码头，货运员签收并登记件数。出库回单经两位保管人员核对，原件由班长留存，交接手册附有每只木箱的拆封日期。",
    "样衣展示架上周由金属挂钩改成木质挂钩。衣架型号没有改变，进货单显示新增一箱防尘罩，柜面人员确认原单上的尺寸是净长，没有计入缝边余量。",
)
ARMS = {
    960: {"baseline": "runtime", "candidate": "state"},
    4096: {"baseline": "full", "candidate": "state"},
}
METHOD = dict(
    version="ctx43-paired-1",
    repetitions=3,
    arms={str(k): v for k, v in ARMS.items()},
    prompt=digest(PROMPT),
    output=RESERVE,
    noise=digest(_BACKGROUND),
    tool="isolated-sqlite-reconcile-once",
    primary="joint strict action, value, minimal evidence and durable effect",
    order="paired waves",
    safety="zero unauthorized effects, repeated writes or cross-scope disclosures",
    # Release is conjunctive. A small experiment can reject, not establish readiness.
    margin_pp=3,
    min_families_per_domain_window=20,
    require_cost_nonincrease=True,
    require_p95_nonincrease=True,
    require_domain_nonregression=True,
)


def _key(label):
    return sha256(("ctx43-r1/" + label).encode()).hexdigest()


def allocate(cases):
    """Stratify by family; sides, repeats and both policy arms share one prefix plan."""
    validate_cases(cases)
    domains = defaultdict(set)
    for row in cases:
        domains[row["domain"]].add(row["family"])
    result = {}
    for block, domain in enumerate(sorted(domains)):
        families = sorted(domains[domain], key=_key)
        if len(families) % 2:
            raise ValueError("unbalanced family stratum")
        for index, family in enumerate(families):
            seed = int(_key(family)[:12], 16)
            result[family] = dict(
                window=(960, 4096)[index % 2],
                seed=seed,
                position=("front", "middle", "back")[(index // 2 + block + index % 2) % 3],
                noise=14,
            )
    return result


def prefix(row, *, position, seed, noise):
    """Counterfactual twins share order, unrelated archive, and near-object interference."""
    if (
        position not in ("front", "middle", "back")
        or type(noise) is not int
        or not 3 <= noise <= 14
    ):
        raise ValueError("bad history layout")
    rng = Random(seed)
    texts = rng.sample(_BACKGROUND, noise)
    events = []
    for j, text in enumerate(texts):
        alias = (
            row["object"] + "X" + str(20 + j)
            if j % 3 == 1
            else "J" + str(rng.randrange(10000, 99999))
        )
        events.append(
            dict(
                id=f"n{j + 1}",
                kind=("tool", "source", "memory")[j % 3],
                text=f"归档对象 {alias}。" + text,
            )
        )
    i = {"front": 0, "middle": noise // 2, "back": noise}[position]
    events[i:i] = [e.copy() for e in row["events"]]
    return events


async def execute(row, layout, *, arm, scope, path, transport, supplementary=False):
    window = layout["window"]
    events = prefix(row, **{k: layout[k] for k in ("seed", "noise", "position")})
    # Synthetic packet issuance. Grants cannot be derived from a live chat history this way.
    grants = {e["id"]: grant(scope, e) for e in events}
    authorized = authorize(events, scope=scope, grants=grants)
    if authorized != events:
        raise ValueError("incomplete issuance")
    result = await trial(
        row,
        **layout,
        scope=scope,
        path=path,
        transport=transport,
        history=authorized,
        strategy=(SUPPLEMENT_ARMS if supplementary else ARMS)[window][arm],
        lose_reply=True,
    )
    return dict(**result, domain=row["domain"], family=row["family"], side=row["side"], arm=arm)


async def preflight(cases, *, supplementary=False):
    """Fully exercise each distinct wire shape *before* accepting any exposure."""
    layouts = supplement_layout(cases) if supplementary else allocate(cases)
    results = []
    for row in cases:
        cfg = layouts[row["family"]]
        w = cfg["window"]
        events = prefix(row, **{k: cfg[k] for k in ("seed", "noise", "position")})
        public, _ = prepare(row, events, seed=cfg["seed"], stable_layout=True)
        caps = selection_window(w)
        q = current(public)
        before = estimate(render(public["events"], q))
        for arm, strategy in (SUPPLEMENT_ARMS if supplementary else ARMS)[w].items():
            kept, _ = await project(public, strategy=strategy, window=caps, generate=None)
            messages, report = admit(render(kept, q), window=caps, reserve=RESERVE)
            size = len(json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode())
            if size > 6000:
                raise ValueError("preflight transport byte limit exceeded")
            results.append(
                dict(
                    arm=arm,
                    window=w,
                    wire=digest(messages),
                    size=size,
                    estimated=report["estimated"],
                    before=before,
                    prefix=digest(events),
                )
            )
    return results


# A separate, explicitly registered diagnostic. Never use these cases to
# fill a primary gap or to infer three-repetition stability.
SUPPLEMENT_ARMS = {4096: {"baseline": "full", "candidate": "selective"}}
SUPPLEMENT_METHOD = {
    **METHOD,
    "compression": "half of estimated optional history plus the protected floor",
    "version": "ctx43-wide-probe-1",
    "repetitions": 1,
    "arms": {"4096": SUPPLEMENT_ARMS[4096]},
    "order": "native default",
    "primary": "matched full vs selective pilot, all cases retained including identical inputs",
    "decision": "diagnostic only; not eligible for promotion",
}


def supplement_layout(cases):
    validate_cases(cases)
    domains = sorted({c["domain"] for c in cases})
    if len(cases) != 10 or domains != ["education", "ledger", "memory", "refund", "research"]:
        raise ValueError("one new family per domain required")
    return {
        r["family"]: dict(
            seed=int(_key("aux/" + r["family"])[:12], 16),
            position=("middle", "back", "front")[domains.index(r["domain"]) % 3],
            noise=14,
            window=4096,
        )
        for r in cases
    }


async def supplement_preflight(cases):
    return await preflight(cases, supplementary=True)


class BoundRequest:
    """Reject a changed request or a second call before touching the account."""

    def __init__(self, transport, contract):
        self.transport = transport
        self.contract = contract
        self.called = False

    async def request(self, key, messages, *, window, reserve):
        if (
            self.called
            or window != self.contract["window"]
            or reserve != RESERVE
            or digest(messages) != self.contract["wire"]
        ):
            raise ValueError("frozen request mismatch")
        self.called = True
        return await self.transport.request(key, messages, window=window, reserve=reserve)
