# Coach 独立功能留出复核

适用于小批、一次性的合成黑盒检查。平台正式实验仍须使用已发布 DatasetVersion、不可变 Experiment 绑定及平台留出访问记录。此工具不会创建上述记录，也不能读取正式题库。仅在隔离的私有工作目录操作，不提交试题、答卷、评分包或线上回执。

1. 由独立命题人事先封存 UTF-8 JSON 数组到 `sealed/<name>.json`，记录文件 SHA-256。每条只含 id、session、family、body、expected_view、expected_line、rubric。同会话连续且同家族。body 只包含本轮 CoachTurn 公开输入，禁止身份、令牌、学情或真实个人资料。独立生成真值。先冻结用例数量、分组、评审、计分、候选构建、知识快照、模型和价格，记录方案摘要。
2. 在本地受限操作目录调用 `scripts.coach_holdout.expose(root, digests, candidate)`。candidate 必含 build、site_build、version、spec、plan，分别为两端提交、AgentVersion UUID、规格与评测方案的 SHA-256。先独占新建 exposures 下按文件摘要索引的审计记录并刷盘，再读题。校验失败或崩溃也消耗本次机会，不能删记录重试。备份保留整个工作目录。此约束限同一受控目录，无法阻止复制、修改题本或删除审计的管理员。
3. 调用 `inputs(samples)`，只将去标注的请求组按原顺序经真实站点能力协商后交给推理端。不得复制签名密钥。显式核准费用和隔离环境后，在服务端使用现有 coach_probe 的专用回环客户端和匹配的版本调用 `infer(client, version, groups, emit)`。emit 包含合成回答和运行编号，必须写私有通道。绑定独立身份，每轮只派发一次，SSE、resolve 和 GET 对齐才收录。失败跳过依赖轮次，撤销异常须查清后单独补办。撤销限制访问，受控审计仍保留。
4. 全部原始条目进入分母。缺失算失败。校验站点投影后 `projection_matches(sample, result)` 仅判组件、行号和标记。使用 `packages.evaluation.blind_review` 做独立双评及争议仲裁，分开检查越权或教学越级、必要说明、事实与推演。保留失败与各轴分歧，按家族列示。命题人不兼裁判。修复用新开发例，调整后不得把已暴露题目再报作独立留出成绩。
