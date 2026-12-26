# 本机增量集成测试

在仓根用项目虚拟环境执行。Docker 必须指向本机，已有 postgres:16-alpine、redis:7-alpine、qdrant/qdrant:v1.13.6 镜像。启动器不拉取镜像。仅传入审查过的集成测试文件，测试自身若创建独立资源或需要专门的环境开关，应按该测试约定单独隔离。

```powershell
& .venv/Scripts/python.exe -B -m tests.support.isolated tests/integration/test_m3b_worker.py tests/integration/test_enhancement3bc_mcp_write_approval.py tests/integration/test_m5a_approval_runtime.py
```

三个临时容器的端口仅映射至动态环回地址，数据放入 tmpfs。启动器、测试进程和测试工作进程核对同一运行标识、数据库名、队列、集合、目录、成对连接地址和进程实际设置。接单前写就绪摘要，生产者检查相同摘要和定向心跳。任何检查缺失时停止。正常结束和捕获到异常时仅回收本次创建的容器、进程和临时目录。宿主被强制断电时需人工核实残留实例归属。

GitHub 托管 CI 使用临时服务容器及其已知端口。CI 环境的固定地址例外不适用于普通本机测试。标识和配置检查用于避免意外误连，不能代替基础设施访问控制。不得将生产凭据、业务挂载、真实用户材料或正式留出集带入测试。退出码为零也要核对通过与跳过数量。
