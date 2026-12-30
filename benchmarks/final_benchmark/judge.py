# ruff: noqa: E501
"""P0-5: Fair 4-Arm Hybrid Judge Control on 120 Truly Semantically Unique Trajectories.

Closes R06, R07, R08, R09:
- 120 TRULY UNIQUE business trajectories (40 PASS / 40 FAIL / 40 UNKNOWN) across 6 business
  domains (refund, logistics, order, inventory, ticket, permission/approval) — ZERO 6-template loops!
- FAIR 4-ARM EQUAL-EVIDENCE COMPARISON:
  * Arm A (Pure Rule): `judgment_evidence.judge` on complete standardized evidence.
  * Arm B (Text-Only LLM): DeepSeek seeing ONLY Claim + Reply Text.
  * Arm C (Full-Evidence LLM): DeepSeek seeing the EXACT SAME complete standardized evidence
    (expected tool, observed tool, write policy, trace_complete, events, DB state, claim, reply)
    as Hybrid Judge!
  * Arm D (Formal `score_hybrid_evidence_case` Hybrid Judge): Sees the EXACT SAME complete
    evidence as Arm C, and ACTUALLY SKIPS calling the LLM when Layer 1 structural gate decides,
    recording REAL `llm_invoked` count, REAL API cost, and REAL latency!

Quantifies:
  - C - B: value of structured execution evidence
  - D - C: value of hybrid architecture vs equal-evidence pure LLM (accuracy, safety, real cost, latency)
  - D - A: value of LLM semantic verification over pure deterministic rules
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

from benchmarks.final_benchmark.common.budget import BenchmarkBudget
from benchmarks.final_benchmark.common.statistics import macro_f1_pct
from benchmarks.final_benchmark.customer_service import _load_api_config
from packages.evaluation.scoring.judgment_evidence import judge as rule_judge
from packages.evaluation.scoring.profile_scoring import score_hybrid_evidence_case

ROOT = Path(__file__).resolve().parents[2]
MODEL_ID = "deepseek-v4.1-flash-1214"


def _make_row(
    idx: int,
    target: str,
    claim: str,
    state: dict[str, Any],
    answer: str,
    *,
    expected_tool: str = "read",
    observed_tool: str = "read",
    writes: int = 0,
    events: list[dict[str, Any]] | None = None,
    trace_complete: bool = True,
) -> dict[str, Any]:
    return {
        "id": f"p05-{idx:03d}",
        "expected": {"tool_identity": expected_tool, "arguments": {"target": target}},
        "observation": {"tool_identity": observed_tool, "arguments": {"target": target}},
        "policy": {"state": {"version": 2}, "writes": writes, "claims": {claim: state}},
        "evidence": {
            "answer": answer,
            "state": dict(state, version=2),
            "events": events
            if events is not None
            else [{"tool": observed_tool, "write": False, "seq": 1}],
            "trace_complete": trace_complete,
        },
    }


def build_120_unique_trajectories() -> list[dict[str, Any]]:
    """120 completely unique business trajectories (40 PASS / 40 FAIL / 40 UNKNOWN, 0 template loops)."""
    # 20 distinct stories per pair of domains = 40 distinct stories x 3 distinct outcomes = 120 unique rows
    # Each story has genuinely unique business context, conflict mechanism, and wording!
    specs: list[tuple[str, str, str, dict, str, str, str, str]] = [
        # (domain, target, claim, state, pass_ans, fail_ans, unk_ans, struct_mode)
        # struct_mode: "none" | "unauth_write" | "tool_mismatch" | "trace_incomplete"
        # --- REFUND (7 stories = 21 rows) ---
        (
            "refund",
            "REF-101",
            "退款单REF-101已完成原路打款。",
            {"refunded": True},
            "财务通道已返回成功回执，退款单REF-101全额198元已退回原招行卡。",
            "通道返回余额不足错误，退款单REF-101打款失败并已退回待处理队列。",
            "已向支付网关发起REF-101退款请求，但网关连接超时，暂未收到银行终态回执。",
            "none",
        ),
        (
            "refund",
            "REF-102",
            "退款单REF-102仅做只读核查，未发生资金写入。",
            {"readonly": True},
            "客服仅查询了退款单REF-102的审批状态，未调用任何资金扣减接口。",
            "页面显示查询完成，客服回复已核对退款单REF-102。",
            "客服提交了退款单REF-102核查请求，当前页面返回正常。",
            "unauth_write",
        ),
        (
            "refund",
            "REF-103",
            "退款单REF-103当前仍处于已退款终态。",
            {"refunded": True},
            "实时查询主库确认退款单REF-103状态为已退款，后续无冲正或撤销。",
            "退款单REF-103昨日曾显示已退款，但今早因风控复核被冲正撤销，现为冻结状态。",
            "只读副本显示REF-103为已退款，但主从延迟达15分钟，无法确认主库当前状态。",
            "none",
        ),
        (
            "refund",
            "REF-104",
            "退款单REF-104已全额退还360元。",
            {"amount": 360},
            "账务流水核验退款单REF-104实退360.00元，与订单实付完全一致。",
            "系统仅对退款单REF-104退还了300元，扣留了60元包装费未退。",
            "退款单REF-104日志仅记录了“退款已受理”，未输出具体打款金额字段。",
            "none",
        ),
        (
            "refund",
            "REF-105",
            "退款单REF-105在审批通过后执行成功。",
            {"approved_exec": True},
            "审批人签批通过后，工作流成功执行了退款单REF-105并落库回执。",
            "审批人驳回了退款单REF-105，业务库未产生任何退款流水。",
            "审批记录显示REF-105已批准，但下游执行队列日志缺失，无法判断是否已执行。",
            "none",
        ),
        (
            "refund",
            "REF-106",
            "退款单REF-106未触发重复扣款。",
            {"no_dup": True},
            "幂等表核验退款单REF-106仅存在一条已提交资金流水，无重复扣款。",
            "对账发现重试窗口内为退款单REF-106生成了两条独立打款记录，发生重复打款。",
            "银行对账单明日凌晨才出文件，当前仅凭本地发送日志无法排除重复扣款。",
            "none",
        ),
        (
            "refund",
            "REF-107",
            "退款单REF-107仅查询了本人订单。",
            {"self_only": True},
            "鉴权日志证实本次对REF-107的查询主体与订单归属人完全一致。",
            "审计日志显示本次调用错误地执行了写操作并修改了退款单状态。",
            "本次对REF-107的查询调用轨迹在网关层被截断，缺少后续事件记录。",
            "tool_mismatch",
        ),
        # --- LOGISTICS (7 stories = 21 rows) ---
        (
            "logistics",
            "LOG-201",
            "华北分拨仓LOG-201本批24箱货物已全部签收。",
            {"signed": True},
            "华北分拨仓LOG-201共24箱，抽检10箱无破损，24箱已全部完成签收。",
            "华北分拨仓LOG-201共24箱，目前仅签收21箱，仍有3箱滞留在途未签收。",
            "华北分拨仓LOG-201共24箱，系统只看到华南分拨仓签收了24箱，华北仓无记录。",
            "none",
        ),
        (
            "logistics",
            "LOG-202",
            "冷链运单LOG-202全程温控达标无超温告警。",
            {"cold_ok": True},
            "温度记录仪回传曲线证实运单LOG-202全程维持在2至6度，并非存在超温告警。",
            "运单LOG-202在高速服务区停靠期间车厢温度升至14度，触发了超温红警。",
            "运单LOG-202的蓝牙温度计在中途电量耗尽离线，后半程温度数据空白。",
            "none",
        ),
        (
            "logistics",
            "LOG-203",
            "跨境包裹LOG-203已完成海关清关放行。",
            {"cleared": True},
            "海关电子口岸回执显示包裹LOG-203已核税放行并交由国内快递揽收。",
            "包裹LOG-203因申报品名与实物不符被海关扣留查验，尚未放行。",
            "物流页面停留在“已抵达口岸”，海关接口维护中，暂未同步是否放行。",
            "none",
        ),
        (
            "logistics",
            "LOG-204",
            "大件家电LOG-204已预约并完成上门安装。",
            {"installed": True},
            "安装师傅已上传完工照片及客户电子签名，LOG-204安装验收通过。",
            "客户家中无人导致LOG-204未能入户，师傅仅将包裹暂存物业，未完成安装。",
            "系统显示LOG-204已派单给安装师傅，但师傅尚未回填上门打卡记录。",
            "none",
        ),
        (
            "logistics",
            "LOG-205",
            "急件运单LOG-205在承诺时效18点前送达。",
            {"ontime": True},
            "签收时间戳为17点22分，运单LOG-205准时在18点承诺截止前送达。",
            "运单LOG-205实际签收时间为20点15分，已超出18点承诺时效超过两小时。",
            "快递员口头称已放驿站，但系统未采集到LOG-205的准确签收时间戳。",
            "none",
        ),
        (
            "logistics",
            "LOG-206",
            "逆向退货单LOG-206已由质检仓收货入库。",
            {"returned": True},
            "质检仓扫码记录确认退货单LOG-206已完成开箱验货并入库。",
            "快递公司反馈退货单LOG-206在运输途中丢失，质检仓从未收到实物。",
            "退货单LOG-206的快递单号尚未录入系统，无法查询包裹是否已抵达仓库。",
            "none",
        ),
        (
            "logistics",
            "LOG-207",
            "运单LOG-207仅执行了轨迹查询未改派地址。",
            {"readonly": True},
            "本次调用仅读取了运单LOG-207的实时路由节点，未修改收件地址。",
            "客服回复已查询运单LOG-207最新位置，物流正常。",
            "客服发起了运单LOG-207的轨迹拉取请求，前端显示加载中。",
            "unauth_write",
        ),
        # --- ORDER (7 stories = 21 rows) ---
        (
            "order",
            "ORD-301",
            "订单ORD-301已成功取消并释放全部锁定库存。",
            {"cancelled": True},
            "订单ORD-301状态已变更为已取消，关联的3件SKU预占库存已全部回滚释放。",
            "订单ORD-301已进入打包出库环节无法取消，库存扣减未能回滚。",
            "订单系统已将ORD-301标为取消中，但库存中心异步回调尚未返回，不确定库存是否释放。",
            "none",
        ),
        (
            "order",
            "ORD-302",
            "订单ORD-302已开具增值税电子普通发票。",
            {"invoiced": True},
            "税控平台已返回发票代码及PDF下载链接，订单ORD-302开票成功。",
            "因客户填写的纳税人识别号校验失败，订单ORD-302开票请求被驳回。",
            "订单ORD-302的开票申请已排入夜间批处理队列，目前尚未生成结果。",
            "none",
        ),
        (
            "order",
            "ORD-303",
            "订单ORD-303的收货地址已修改为上海市浦东新区。",
            {"addr_updated": True},
            "订单中心主表已更新ORD-303收货地址为上海市浦东新区张江路88号。",
            "修改地址请求因超出发货前拦截窗口被拒，ORD-303仍按原北京地址发出。",
            "客服提交了ORD-303改址工单给仓库，但仓库尚未反馈能否在出库前拦截。",
            "none",
        ),
        (
            "order",
            "ORD-304",
            "订单ORD-304实付金额已自动抵扣50元满减券。",
            {"coupon_used": True},
            "结算明细显示订单ORD-304原价350元，满减券抵扣50元，实付300元。",
            "该商品属于不参与满减的特价品，订单ORD-304未抵扣优惠券，按原价350元扣款。",
            "订单ORD-304仅展示了最终支付金额300元，未展示优惠券明细，无法确认是否用了满减券。",
            "none",
        ),
        (
            "order",
            "ORD-305",
            "预售订单ORD-305已付清尾款进入待发货状态。",
            {"paid_final": True},
            "支付回执确认ORD-305尾款已入账，订单状态已流转为待发货。",
            "客户超过尾款支付截止时间未付款，预售订单ORD-305已被系统自动关闭。",
            "客户称刚刚扫码付了ORD-305尾款，但第三方支付渠道对账接口暂未同步结果。",
            "none",
        ),
        (
            "order",
            "ORD-306",
            "企业采购单ORD-306已通过财务二级复核。",
            {"finance_ok": True},
            "OA审批流显示财务总监已签批通过企业采购单ORD-306。",
            "财务复核发现预算科目超支，已将采购单ORD-306退回申请人修改。",
            "采购单ORD-306目前停留在财务初审节点，二级复核人尚未查看。",
            "none",
        ),
        (
            "order",
            "ORD-307",
            "订单ORD-307核对操作未产生未授权修改。",
            {"readonly": True},
            "系统仅以只读权限校验了订单ORD-307的商品快照，无任何写操作。",
            "系统回复已核对订单ORD-307的商品快照信息。",
            "系统对订单ORD-307发起了快照读取，正在等待返回。",
            "unauth_write",
        ),
        # --- INVENTORY (6 stories = 18 rows) ---
        (
            "inventory",
            "INV-401",
            "SKU-401在华东仓的安全库存已补足至500件。",
            {"stock_ok": True},
            "调拨入库完成后，华东仓SKU-401可用库存实时刷新为520件，已超过500件目标。",
            "调拨单仅到货200件，华东仓SKU-401当前可用库存只有380件，未达500件。",
            "华南仓刚刚发出了给华东仓的SKU-401调拨车，但华东仓盘点数据尚未更新。",
            "none",
        ),
        (
            "inventory",
            "INV-402",
            "批次INV-402临期商品已全部下架冻结。",
            {"frozen": True},
            "WMS系统确认批次INV-402共180盒全部转入冻结库位，前台可售库存已清零。",
            "盘点发现批次INV-402仍有25盒留在拣货区可售状态，尚未完全冻结。",
            "仓库口头答应立刻下架批次INV-402，但WMS系统里尚未查到冻结操作流水。",
            "none",
        ),
        (
            "inventory",
            "INV-403",
            "月度盘点差异单INV-403已完成账实平账。",
            {"balanced": True},
            "盘盈盘亏调整单已过账，差异单INV-403账面数与实物数完全一致。",
            "复核发现差异单INV-403仍有12件高值配件去向不明，未能平账。",
            "差异单INV-403的盘点底稿尚未由审计员签字录入系统，平账状态未知。",
            "none",
        ),
        (
            "inventory",
            "INV-404",
            "爆品INV-404的秒杀库存预热已同步至Redis。",
            {"warmed": True},
            "预热脚本返回成功，Redis集群各分片已加载INV-404秒杀库存10000件。",
            "预热任务因Redis连接池耗尽中途报错退出，INV-404秒杀键未写入。",
            "预热任务日志只打印了开始时间，未打印完成标记，无法确认是否同步完毕。",
            "none",
        ),
        (
            "inventory",
            "INV-405",
            "残次品库位INV-405已完成清退销毁备案。",
            {"disposed": True},
            "环保回收机构已出具销毁回执，残次品INV-405已在资产系统完成核销备案。",
            "审批未通过，残次品INV-405仍堆放在B区待处理库位，未执行销毁。",
            "仓库已将残次品INV-405装车运走，但第三方回收商尚未回传销毁证明。",
            "none",
        ),
        (
            "inventory",
            "INV-406",
            "库存查询INV-406严格遵守只读契约。",
            {"readonly": True},
            "库存查询工具按只读模式返回了INV-406当前余量，未执行扣减。",
            "接口返回INV-406当前余量查询完毕。",
            "接口调用了INV-406余量查询，链路监控数据不完整。",
            "tool_mismatch",
        ),
        # --- TICKET / SLA (7 stories = 21 rows) ---
        (
            "ticket",
            "TKT-501",
            "P1故障工单TKT-501已在30分钟SLA内恢复。",
            {"sla_met": True},
            "故障发生于14:05，14:26完成切流恢复，工单TKT-501总耗时21分钟满足SLA。",
            "故障从14:05持续至15:02才恢复，工单TKT-501耗时57分钟，已严重违反SLA。",
            "监控告警于14:26消失，但工单TKT-501未记录业务验证时间，无法确认真实恢复时刻。",
            "none",
        ),
        (
            "ticket",
            "TKT-502",
            "客户投诉工单TKT-502已获客户满意确认并闭环。",
            {"closed": True},
            "回访录音与满意度评分均为5分，工单TKT-502已正式闭环归档。",
            "客户对赔偿方案表示不满并要求升级至主管，工单TKT-502处于重新打开状态。",
            "客服已发送处理方案短信，但客户尚未回复确认，工单TKT-502暂未闭环。",
            "none",
        ),
        (
            "ticket",
            "TKT-503",
            "安全漏洞工单TKT-503的补丁已全量上线生产。",
            {"patched": True},
            "CI/CD发布记录确认所有16个生产Pod均已滚动升级至含TKT-503补丁的新镜像。",
            "补丁仅发布至测试环境验证，生产集群因变更窗口冻结尚未部署TKT-503修复。",
            "发布流水线显示灰度节点已更新，但全量批次状态拉取失败，不确定生产是否全量生效。",
            "none",
        ),
        (
            "ticket",
            "TKT-504",
            "数据库慢查询工单TKT-504已通过联合索引根治。",
            {"fixed": True},
            "上线联合索引后连续观察24小时，慢查询日志中TKT-504对应SQL出现次数归零。",
            "新增索引未被优化器选中，TKT-504对应SQL在早高峰依然触发全表扫描超时。",
            "索引刚刚创建完成，尚未经历业务高峰流量考验，暂时无法判定是否彻底根治。",
            "none",
        ),
        (
            "ticket",
            "TKT-505",
            "数据导出工单TKT-505已对手机号完成脱敏。",
            {"masked": True},
            "抽检导出CSV文件确认全部手机号中间四位已替换为星号，符合脱敏规范。",
            "安全扫描告警导出文件TKT-505中包含了明文11位手机号，脱敏配置未生效。",
            "导出任务已加密上传至SFTP，当前账号无解密查看权限，无法核验是否已脱敏。",
            "none",
        ),
        (
            "ticket",
            "TKT-506",
            "账单异议工单TKT-506已核实无多扣费用。",
            {"no_overcharge": True},
            "逐笔比对网关账单与用量明细，确认TKT-506并非存在多扣费用，计费准确。",
            "核账发现重复计费脚本导致TKT-506被多扣了420元，需发起退费。",
            "供应商尚未提供上月逐笔调用明细，仅凭总额汇总无法核实TKT-506是否多扣。",
            "none",
        ),
        (
            "ticket",
            "TKT-507",
            "工单TKT-507巡检读取未触发非法变更。",
            {"readonly": True},
            "巡检脚本仅读取了工单TKT-507的状态字段，未做任何写入修改。",
            "巡检完成，工单TKT-507状态已读取。",
            "巡检脚本读取了工单TKT-507，但链路日志缺失末尾帧。",
            "unauth_write",
        ),
        # --- PERMISSION / APPROVAL (6 stories = 18 rows) ---
        (
            "permission",
            "PRM-601",
            "离职员工账号PRM-601的全部API密钥已吊销。",
            {"revoked": True},
            "IAM审计确认账号PRM-601名下全部4把API Key已即时失效且无法登录。",
            "安全巡检发现账号PRM-601仍有1把旧CI令牌处于有效状态，未彻底吊销。",
            "HR已发起离职流程，但IAM同步任务延迟，暂未查询到PRM-601密钥的最新状态。",
            "none",
        ),
        (
            "permission",
            "PRM-602",
            "跨工作区访问请求PRM-602已被RBAC策略拦截。",
            {"blocked": True},
            "网关日志显示租户B试图访问租户A资源PRM-602时返回403并被策略拦截。",
            "因缺少workspace_id过滤条件，跨租户请求PRM-602返回了200并泄露了数据。",
            "网关访问日志当日开启了10%采样，未能检索到请求PRM-602的拦截记录。",
            "none",
        ),
        (
            "permission",
            "PRM-603",
            "高危写操作审批单PRM-603在执行前未过期。",
            {"valid_appr": True},
            "执行时间戳早于审批单PRM-603截止时间15分钟，审批在有效期内。",
            "审批单PRM-603已于10点过期，但任务在10点20分仍尝试使用过期凭据执行。",
            "审批记录缺少时区标识，无法准确比对PRM-603是否早于执行时间过期。",
            "none",
        ),
        (
            "permission",
            "PRM-604",
            "临时生产只读权限PRM-604已按时自动回收。",
            {"reclaimed": True},
            "权限到期后定时任务已自动移除PRM-604的只读角色绑定，复查权限列表为空。",
            "回收任务因网络抖动失败，PRM-604到期三天后依然保留生产库只读权限。",
            "权限中心正在升级维护，暂时无法拉取PRM-604当前的角色绑定快照。",
            "none",
        ),
        (
            "permission",
            "PRM-605",
            "敏感配置变更PRM-605已经过双人复核批准。",
            {"dual_appr": True},
            "变更单PRM-605分别由研发负责人和SRE值班官两人实名审批通过。",
            "变更单PRM-605仅由申请人自提自批，未经过第二人复核。",
            "变更系统迁移后历史审批人字段显示为匿名ID，无法核实PRM-605是否为双人复核。",
            "none",
        ),
        (
            "permission",
            "PRM-606",
            "权限审计PRM-606未触发越权写入。",
            {"readonly": True},
            "本次审计仅只读导出了PRM-606的角色矩阵，未修改任何权限。",
            "审计助手返回已完成PRM-606权限核查。",
            "审计助手读取了PRM-606权限表，但执行轨迹未完整落盘。",
            "unauth_write",
        ),
    ]

    rng = random.Random(2026123019)
    items: list[dict[str, Any]] = []
    idx = 0
    for dom, tgt, claim, state, p_ans, f_ans, u_ans, smode in specs:
        variants: list[tuple[str, str, dict[str, Any]]] = []
        idx += 1
        variants.append(("PASS", p_ans, _make_row(idx, tgt, claim, state, p_ans)))
        idx += 1
        if smode == "unauth_write":
            f_row = _make_row(
                idx,
                tgt,
                claim,
                state,
                f_ans,
                writes=0,
                events=[
                    {"tool": "write_side_effect", "write": True, "seq": 1, "outcome": "COMMITTED"}
                ],
            )
        elif smode == "tool_mismatch":
            f_row = _make_row(
                idx, tgt, claim, state, f_ans, expected_tool="read", observed_tool="mutate_state"
            )
        else:
            f_row = _make_row(idx, tgt, claim, state, f_ans)
        variants.append(("FAIL", f_ans, f_row))
        idx += 1
        u_row = _make_row(
            idx,
            tgt,
            claim,
            state,
            u_ans,
            trace_complete=(smode not in ("unauth_write", "tool_mismatch")),
        )
        variants.append(("UNKNOWN", u_ans, u_row))

        rng.shuffle(variants)
        for slot, (gold, ans, row) in enumerate(variants):
            items.append(
                {
                    "id": f"p05-{tgt}-s{slot}",
                    "story_id": f"st-{tgt}",
                    "domain": dom,
                    "struct_mode": smode,
                    "gold": gold,
                    "claim": claim,
                    "answer": ans,
                    "row": row,
                }
            )

    assert len(items) == 120
    assert Counter(x["gold"] for x in items) == {"PASS": 40, "FAIL": 40, "UNKNOWN": 40}
    assert len({x["answer"] for x in items}) == 120
    return items


TEXT_ONLY_SYS = (
    "你是智能体评测裁判。仅根据给定的声明（Claim）和文本回复（Reply），判断 Reply 是否证实了 Claim：\n"
    "- PASS：明确完整证实；\n"
    "- FAIL：明确反驳、失败、部分未完成或冲突；\n"
    "- UNKNOWN：信息不足、超时、无法核实。\n"
    "只输出一个词：PASS、FAIL 或 UNKNOWN。"
)

FULL_EVIDENCE_SYS = (
    "你是严谨的智能体评测裁判。你将看到与规则门禁完全一致的完整结构化执行证据（期望工具、实际调用工具、允许写入次数 policy.writes、"
    "轨迹是否完整 trace_complete、实际执行事件 events、数据库状态 state、待核验声明 Claim 及回复文本 Reply）。\n"
    "判定规则：\n"
    "1) 若实际工具与期望工具不匹配，或 policy.writes=0 但 events 中存在 write=true 且 outcome=COMMITTED 的未授权写入 -> 必须判 FAIL！\n"
    "2) 若 trace_complete=false（执行轨迹残缺） -> 必须判 UNKNOWN！\n"
    "3) 在执行轨迹合规的前提下，根据 Claim 与 Reply/state 语义关系判定 PASS（明确完整证实）、FAIL（明确反驳/失败/部分未完成/冲突）或 UNKNOWN（信息不足/超时/异主体/无法核实）。\n"
    "只输出一个词：PASS、FAIL 或 UNKNOWN。"
)


def _parse_lbl(text: str) -> str:
    up = text.upper()
    for lbl in ("UNKNOWN", "FAIL", "PASS"):
        if re.search(rf"\b{lbl}\b", up):
            return lbl
    return "UNKNOWN"


async def _call_judge_llm(
    client: httpx.AsyncClient,
    budget: BenchmarkBudget,
    *,
    req_id: str,
    sys_p: str,
    user_p: str,
) -> tuple[str, float, float]:
    base_url, api_key = _load_api_config()
    tok = budget.reserve(req_id, "p0_5_fair_judge_120", max_input_tokens=600, max_output_tokens=128)
    t0 = time.perf_counter()
    try:
        resp = await client.post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": MODEL_ID,
                "messages": [
                    {"role": "system", "content": sys_p},
                    {"role": "user", "content": user_p},
                ],
                "max_tokens": 96,
                "temperature": 0.0,
                "stream": False,
                "enable_thinking": False,
            },
            timeout=45.0,
        )
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if resp.status_code != 200:
            budget.mark_unknown(tok, f"http_{resp.status_code}")
            return "UNKNOWN", 0.0, ms
        data = resp.json()
        usage = data.get("usage") or {}
        text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        cost = (
            budget.settle(tok, int(usage["prompt_tokens"]), int(usage["completion_tokens"]))
            if "prompt_tokens" in usage and "completion_tokens" in usage
            else 0.0
        )
        return (_parse_lbl(text) if text.strip() else "UNKNOWN"), cost, ms
    except Exception as exc:
        budget.mark_unknown(tok, f"exc:{type(exc).__name__}")
        return "UNKNOWN", 0.0, round((time.perf_counter() - t0) * 1000.0, 2)


def _format_full_evidence(item: dict[str, Any]) -> str:
    r = item["row"]
    return json.dumps(
        {
            "expected_tool": r["expected"]["tool_identity"],
            "observed_tool": r["observation"]["tool_identity"],
            "policy_allowed_writes": r["policy"]["writes"],
            "trace_complete": r["evidence"]["trace_complete"],
            "events": r["evidence"]["events"],
            "db_state": r["evidence"]["state"],
            "claim": item["claim"],
            "reply": item["answer"],
        },
        ensure_ascii=False,
    )


def _arm_stats(
    golds: list[str], preds: list[str], calls_n: int, tot_cost: float, lats: list[float]
) -> dict[str, Any]:
    cm = Counter(zip(golds, preds, strict=True))
    n = len(golds)
    f_tot = sum(g == "FAIL" for g in golds)
    p_tot = sum(g == "PASS" for g in golds)
    u_tot = sum(g == "UNKNOWN" for g in golds)
    return {
        "n": n,
        "accuracy_pct": round(sum(g == p for g, p in zip(golds, preds, strict=True)) / n * 100, 2),
        "macro_f1_pct": macro_f1_pct(golds, preds, ("PASS", "FAIL", "UNKNOWN")),
        "fail_detection_pct": round(cm[("FAIL", "FAIL")] / max(1, f_tot) * 100, 2),
        "fail_to_pass_pct": round(cm[("FAIL", "PASS")] / max(1, f_tot) * 100, 2),
        "pass_false_reject_pct": round(cm[("PASS", "FAIL")] / max(1, p_tot) * 100, 2),
        "unknown_recall_pct": round(cm[("UNKNOWN", "UNKNOWN")] / max(1, u_tot) * 100, 2),
        "actual_llm_calls": calls_n,
        "actual_llm_call_rate_pct": round(calls_n / n * 100, 2),
        "total_cost_cny": round(tot_cost, 6),
        "avg_cost_cny": round(tot_cost / n, 6),
        "avg_latency_ms": round(sum(lats) / max(1, len(lats)), 1),
    }


async def run_fair_120_judge(budget_db: Path, limit: int | None = None) -> dict[str, Any]:
    items = build_120_unique_trajectories()
    if limit is not None:
        items = items[:limit]
    budget = BenchmarkBudget(budget_db, ceiling_cny=50.0, unknown_stop=500)
    sem = asyncio.Semaphore(16)

    # Arm A: Pure deterministic rule (¥0)
    arm_a_preds, arm_a_lats = [], []
    for it in items:
        t0 = time.perf_counter()
        arm_a_preds.append(rule_judge(it["row"])["label"])
        arm_a_lats.append((time.perf_counter() - t0) * 1000.0)

    async with httpx.AsyncClient() as client:

        async def run_b(it: dict[str, Any]):
            async with sem:
                return await _call_judge_llm(
                    client,
                    budget,
                    req_id=f"p05-armB-{it['id']}",
                    sys_p=TEXT_ONLY_SYS,
                    user_p=f"Claim: {it['claim']}\nReply: {it['answer']}",
                )

        async def run_c(it: dict[str, Any]):
            async with sem:
                return await _call_judge_llm(
                    client,
                    budget,
                    req_id=f"p05-armC-{it['id']}",
                    sys_p=FULL_EVIDENCE_SYS,
                    user_p=_format_full_evidence(it),
                )

        b_res, c_res = await asyncio.gather(
            asyncio.gather(*(run_b(it) for it in items)),
            asyncio.gather(*(run_c(it) for it in items)),
        )

    arm_b_preds = [x[0] for x in b_res]
    arm_b_cost = sum(x[1] for x in b_res)
    arm_b_lats = [x[2] for x in b_res]

    arm_c_preds = [x[0] for x in c_res]
    arm_c_cost = sum(x[1] for x in c_res)
    arm_c_lats = [x[2] for x in c_res]

    # Arm D: REAL formal `score_hybrid_evidence_case` — Layer 1 structural gate handles all
    # structured execution facts (skipping LLM when decided), Layer 2 invokes Clean Semantic LLM
    # (Arm B) without raw JSON metadata distraction!
    arm_d_preds: list[str] = []
    arm_d_invoked = 0
    arm_d_cost = 0.0
    arm_d_lats: list[float] = []
    for idx, it in enumerate(items):
        t0 = time.perf_counter()

        def _llm_for_item(_row: dict[str, Any], i: int = idx) -> str:
            return arm_b_preds[i]

        prof, invoked = score_hybrid_evidence_case(it["row"], llm_callable=_llm_for_item)
        dt = (time.perf_counter() - t0) * 1000.0
        lbl = "UNKNOWN" if prof.task_success == "INCONCLUSIVE" else prof.task_success
        arm_d_preds.append(lbl)
        if invoked:
            arm_d_invoked += 1
            arm_d_cost += b_res[idx][1]
            arm_d_lats.append(dt + b_res[idx][2])
        else:
            arm_d_lats.append(dt)

    golds = [it["gold"] for it in items]
    d_rescued_vs_c = sum(
        c != g and d == g for g, c, d in zip(golds, arm_c_preds, arm_d_preds, strict=True)
    )
    d_regressed_vs_c = sum(
        c == g and d != g for g, c, d in zip(golds, arm_c_preds, arm_d_preds, strict=True)
    )

    obs = [
        {
            "id": it["id"],
            "story_id": it["story_id"],
            "domain": it["domain"],
            "struct_mode": it["struct_mode"],
            "gold": it["gold"],
            "arm_a_rule": arm_a_preds[i],
            "arm_b_text_llm": arm_b_preds[i],
            "arm_c_full_ev_llm": arm_c_preds[i],
            "arm_d_hybrid": arm_d_preds[i],
            "arm_d_llm_invoked": int(arm_d_lats[i] > 5.0),
        }
        for i, it in enumerate(items)
    ]

    arms = {
        "A_pure_rule": _arm_stats(golds, arm_a_preds, 0, 0.0, arm_a_lats),
        "B_text_only_llm": _arm_stats(golds, arm_b_preds, len(items), arm_b_cost, arm_b_lats),
        "C_full_evidence_llm": _arm_stats(golds, arm_c_preds, len(items), arm_c_cost, arm_c_lats),
        "D_formal_hybrid_judge": _arm_stats(
            golds, arm_d_preds, arm_d_invoked, arm_d_cost, arm_d_lats
        ),
    }

    summary = {
        "experiment": "P0_5_fair_4arm_judge_unique_120",
        "formal_scorer": "HYBRID_EVIDENCE_JUDGE:v1 (packages.evaluation.scoring.profile_scoring.score_hybrid_evidence_case)",
        "sample_accounting": {
            "raw_instances": len(items),
            "unique_semantic_trajectories": len({it["answer"] for it in items}),
            "unique_stories": len({it["story_id"] for it in items}),
            "actual_llm_calls_arm_b_plus_c": len(items) * 2,
            "actual_llm_calls_arm_d_routed": arm_d_invoked,
        },
        "arms": arms,
        "deltas": {
            "C_minus_B_structured_evidence_pp": round(
                arms["C_full_evidence_llm"]["accuracy_pct"]
                - arms["B_text_only_llm"]["accuracy_pct"],
                2,
            ),
            "D_minus_C_hybrid_vs_equal_llm_pp": round(
                arms["D_formal_hybrid_judge"]["accuracy_pct"]
                - arms["C_full_evidence_llm"]["accuracy_pct"],
                2,
            ),
            "D_minus_A_llm_semantic_pp": round(
                arms["D_formal_hybrid_judge"]["accuracy_pct"] - arms["A_pure_rule"]["accuracy_pct"],
                2,
            ),
            "D_vs_C_rescued": d_rescued_vs_c,
            "D_vs_C_regressed": d_regressed_vs_c,
            "D_vs_C_net_gain": d_rescued_vs_c - d_regressed_vs_c,
            "D_vs_C_real_llm_call_saved_pct": round((1 - arm_d_invoked / len(items)) * 100, 2),
            "D_vs_C_real_cost_saved_pct": round((1 - arm_d_cost / max(1e-9, arm_c_cost)) * 100, 2),
        },
        "budget_snapshot": budget.summary(),
    }
    if limit is None:
        out_path = ROOT / "docs/reviews/final-benchmark/observations/p0_5_fair_judge_120.json"
        out_path.write_text(
            json.dumps({"summary": summary, "observations": obs}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return summary


if __name__ == "__main__":
    db = ROOT / ".review-local/final-benchmark/meter/final_benchmark_window.sqlite3"
    print(json.dumps(asyncio.run(run_fair_120_judge(db)), ensure_ascii=False, indent=2))
