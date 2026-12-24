# InterviewForge 生产链路评测 V3

本流程供受信操作员在两个项目都已核验的环境中运行。受测对象是指定发布版和新建的合成会话。普通聊天、语音和站内历史都不加入评测。站点无需平台管理权限，Coach 的网络边界保持不变。

| 渠道 | 必需的链路证据 | 延迟起止点 |
| --- | --- | --- |
| COACH | 正式消息、同会话终稿、跨号拒读、一次结算及同一平台 Run | 发送到可见非空正文，另计到终稿 |
| INTERACTIVE_UI | 同一 Run 上的组件、浏览器实际可见、选择或步进前后状态及判分 | 发送到正文、第一张可见组件，另计到正文和组件均已呈现 |
| VOICE | 一次性票、独立面板、唯一 VoiceTurn、语音账本及浏览器播放录音 | 提交到首个有效音频块、提交到 WS 完成。均不代表物理扬声器延迟 |

## 一次派发，分开核验

项目面试可以使用固定的现成合成开场，同时更换独立密封的岗位与项目材料。此时输入摘要由 `voice_input_hash(pcm_sha256, brief_sha256)` 计算，后一个摘要取自按键排序、紧凑编码的 UTF-8 JSON，包含 role、material、style。必须另外验证每轮显式同意和实际提交的材料摘要。固定开场只用于控制声学差异，不能据此评估不同说话者或语音问法的泛化。

1. 先用隔离库和开发样本测试两端。执行正式批次前核对服务的构建、工作区、AgentVersion、规格摘要、语音 profile、定价与剩余额度。评测 V3 需要迁移 `0106_external_evaluation`。发布前备份项目库，隔离恢复核对，保留上一版受管代码。运行回退保留曝光记录，已有外部实验时禁止降级清表。
2. 命题、执行与判定分开。冻结每个渠道的试题和标准文件摘要。每题分配一个操作员 UUID4、一个视口以及输入原文 UTF-8 摘要，语音改用原始单声道 16 kHz PCM16LE 字节摘要。用 `scripts.interviewforge_v3.Schedule` 固定顺序。方法摘要同时覆盖两端版本、音频配置、评判准则和采样方法。站点输入仅有问题或音频，浏览器看不到评测标识、平台身份或判准。
3. 在受控服务端通过 `scripts.interviewforge_v3_plan.freeze_plan` 和新的 PostgreSQL 会话发布单次 HOLDOUT_VALIDATION。每个渠道一个独立 request_id。传入由 TenantService 授权的 context、已有发布版本与计价快照 ID 和核准摘要。纸卷按规范化保管流程固定文件，禁止重新打包绕过曝光限制。相同请求只恢复登记记录，不恢复派发资格。
4. 在站点的受限工作目录运行 `tools/if_eval_v3`。派发前核对签收清单 SHA-256、账号归属、请求上限和预算。写入一次性激活标记后再登录。每题使用新会话，记录同源浏览器、绑定、对照账号和实际呈现证据。文字绑定保留到平台复核，语音每题关闭。遇到连接错误不重发。
5. 只把本批次合成绑定交给 `python -B -m scripts.interviewforge_v3_proof`。逐条以标准输入传 JSON，含 synthetic=true、actor_id、workspace_id、agent_version_id、subject_id、conversation_id，以及文字 run_id 或语音 voice_singleton=true。只有已确认的合成站点账号可用。可附同主体另一有效会话 other_conversation_id 及另一有效合成主体 other_subject_id。若未提供，数据库核对仅使用随机负对照。无论哪种，真实站点的跨号读检查仍必需。返回码 0、1、2 分别表示证明成立、不能证实、输入非法。后两种都不能推定免费或补发。
6. 受限目录按 `station/<UUID>/` 原样保存站点逐条工件。平台证明采用 `json.dumps(proof, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()` 存为 `ah/<UUID>.json`。只把可信来源、已封存的工件用于核验。正文和录音始终留在受限证据域，禁止将站点档案上传到评测接口。操作员须独立核对来源、目录权限和实际发布身份，摘要本身不能认证来源。
7. 使用以下调用顺序。三渠道共用一个 seen，串行离线验证整个批次。重启时从全部已封存工件重建，不能只检查新增行。V3 接口与鉴权见[外部评测协议](external-evaluation.md)。正式数据只通过服务或已授权的管理接口交付。不要用演示 CLI 消耗正式曝光。

```python
from scripts.interviewforge_v3 import independent_reviews, join
from scripts.interviewforge_v3_capture import read_observation

# entries 按站点 UUID 索引。proofs 由同工作区的只读核验器独立产生。
requests = schedule.bind(manifest)
observations = {
    s.request_id: read_observation(
        root, s, schedule.channel, entries[s.request_id], proofs[s.request_id],
        agent_version_id=trial["agent_version_id"],
    )
    for s, trial in zip(schedule.slots, manifest["trials"], strict=True)
    if s.request_id in proofs
}
args = schedule, manifest, observations, proofs
index = join(*args, None, evidence_root=root, seen=seen)
# 初评按冻结请求、试次与组合摘要绑定，先封票再交付。
delivery = join(*args, grades, evidence_root=root, seen=seen)
# 由原登记者 deliver 和 finish，缺席试次留在全计划分母。
# 有终稿和独立票时，另一个有权限的复核者在封账后提交。
reviews = independent_reviews(delivery, decisions) if decisions else None
```

初评每行包含 case_execution_key、request_id、channel、evidence_hash 和 checks。二审每行只含 case_execution_key、evidence_hash、review_hash 和 verdict。两名评审看相同合成结果的独立乱序副本，互不可见票。错误扩写、关键条件遗漏或缺必需展示均不算通过。录音与文字须另行核对，自动转写本身也可能出错。

## 结果解释与收尾

- 全计划分母包含缺失、错误和超时。缺答按失败，证据不充分保留未知，禁止用旧回执补齐。只有双评均通过才计入确认通过。外部结果不能充当原生发布门禁。
- `scripts.interviewforge_v3_stats.summarize(rows, plan=plan)` 用完整计划左连接。计划列为 id、split（core 或 transfer）、modality（text、ui 或 voice）。结果为 id、verdict（pass、fail、unknown 或 error），可附 business_success 和有效观测值。按渠道和迁移类型分别统计。区间是 Wilson 描述性区间，少量定向样本不能代表线上人群。
- 首字、组件及首声均单独给出有效样本数和最近秩分位数。样本不足 20 时 P95 等同该组最大观测值。历史端到端分位数仍按平台原有线性插值。缺测不填零。
- 成本由价格快照与可核对用量估算。计费规则变更时核对 `packages.voice.profile.PRICES` 和模型版本后再执行。执行器负责限额，报告不等于供应商账单。
- 实测后撤销本次绑定，停用合成身份，清空临时登录并复核。禁止把访问凭据、音频、题面、账号映射或现场原始收据放入 Git。
