"""Isolated FastAPI, Redis worker, PostgreSQL backpressure benchmark.

This benchmark app models the execution boundary. It does not exercise the
production AgentRunService, auth middleware, or Celery dispatch.
"""

import argparse
import asyncio
import gzip
import json
import math
import socket
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import asyncpg
import httpx
import redis.asyncio as redis
import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse

PG = "postgresql://e5bench@127.0.0.1:55436/e5_lite"
REDIS = "redis://127.0.0.1:56396/0"
CONTAINERS = ("agenthub-e5-lite-pg", "agenthub-e5-lite-redis")
P2_QUEUE = 8
P2_DEADLINE_S = 0.20
PROBE_INTERVAL_S = 0.10
CLIENT_PAUSE_S = 0.04
ADMIT = """
if redis.call('LLEN', KEYS[1]) >= tonumber(ARGV[1]) then return 0 end
redis.call('RPUSH', KEYS[1], ARGV[2])
return 1
"""
SCHEMA = """
CREATE TABLE IF NOT EXISTS e5_workspace (
    id text PRIMARY KEY, title text NOT NULL
);
CREATE TABLE IF NOT EXISTS e5_runs (
    id text PRIMARY KEY, phase text NOT NULL, status text NOT NULL,
    accepted double precision NOT NULL, started double precision NOT NULL,
    finished double precision NOT NULL
);
"""


@dataclass(frozen=True)
class Stage:
    policy: str
    clients: int
    seconds: float


class Benchmark:
    def __init__(self, broker, pool, workspace_id):
        self.broker = broker
        self.pool = pool
        self.workspace_id = workspace_id
        self.stage = None
        self.phase = None
        self.waiters = {}
        self.active = set()

    async def read_workspace(self):
        row = await self.pool.fetchrow(
            "SELECT id,title FROM e5_workspace WHERE id=$1", self.workspace_id,
        )
        return dict(row) if row else JSONResponse(status_code=404, content={})

    async def run(self):
        stage = self.stage
        run_id = uuid4().hex
        accepted = perf_counter()
        deadline = accepted + P2_DEADLINE_S if stage.policy == "P2" else None
        item = json.dumps({"id": run_id, "accepted": accepted, "deadline": deadline})
        future = asyncio.get_running_loop().create_future()
        self.waiters[run_id] = future
        try:
            if stage.policy == "P2":
                admitted = await self.broker.eval(ADMIT, 1, self.phase, P2_QUEUE, item)
                if not admitted:
                    return JSONResponse(status_code=429, content={"id": run_id})
            else:
                await self.broker.rpush(self.phase, item)
            if deadline is None:
                result = await future
            else:
                try:
                    async with asyncio.timeout_at(deadline):
                        result = await asyncio.shield(future)
                except TimeoutError:
                    result = "timeout"
            return JSONResponse(status_code=200 if result == "ok" else 504,
                                content={"id": run_id})
        finally:
            self.waiters.pop(run_id, None)

    async def execute(self, item):
        started = perf_counter()
        deadline = item["deadline"]
        status = "ok"
        # This adapter has no provider client and exercises only timed async work.
        delay = (50 + int(item["id"][-4:], 16) % 51) / 1000
        try:
            async with asyncio.timeout_at(deadline):
                if deadline is not None and started >= deadline:
                    raise TimeoutError
                await asyncio.sleep(delay)
        except TimeoutError:
            status = "timeout"
        await self.pool.execute(
            "INSERT INTO e5_runs VALUES($1,$2,$3,$4,$5,$6)",
            item["id"], self.phase, status, item["accepted"], started, perf_counter(),
        )
        waiter = self.waiters.get(item["id"])
        if waiter is not None and not waiter.done():
            waiter.set_result(status)

    async def consume(self):
        while True:
            record = await self.broker.blpop(self.phase, timeout=1)
            if record is None:
                continue
            item = json.loads(record[1])
            # P0 starts tasks without a worker admission bound. Closed-loop
            # clients keep the rehearsal finite.
            task = asyncio.create_task(self.execute(item))
            self.active.add(task)
            if self.stage.policy != "P0":
                await task

    async def finish(self, consumers, *, drain_seconds=12):
        try:
            async with asyncio.timeout(drain_seconds):
                while await self.broker.llen(self.phase) or any(
                    not task.done() for task in self.active
                ):
                    await asyncio.sleep(0.02)
                for task in self.active:
                    task.result()
                for consumer in consumers:
                    if consumer.done():
                        consumer.result()
        finally:
            owned_tasks = [*consumers, *self.active]
            for task in owned_tasks:
                task.cancel()
            await asyncio.gather(*owned_tasks, return_exceptions=True)

    def app(self):
        app = FastAPI()
        app.add_api_route("/api/v1/workspace", self.read_workspace, methods=["GET"])
        app.add_api_route("/api/v1/runs", self.run, methods=["POST"])
        return app


async def command(*args):
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(12):
            stdout, stderr = await proc.communicate()
    except TimeoutError:
        proc.kill()
        await proc.communicate()
        raise
    if proc.returncode:
        raise RuntimeError(stderr.decode(errors="replace").strip())
    return stdout.decode("utf-8-sig").strip()


async def read_resources():
    raw = await command("docker", "stats", "--no-stream", "--format", "{{json .}}", *CONTAINERS)
    return [json.loads(line) for line in raw.splitlines()]


async def read_limits():
    raw = await command(
        "docker", "inspect", "--format",
        '{{.Name}} {{.HostConfig.Memory}} {{.HostConfig.NanoCpus}} '
        '{{.State.OOMKilled}} {{.RestartCount}}', *CONTAINERS,
    )
    return [
        {"container": name.lstrip("/"), "memory_bytes": int(memory),
         "nano_cpus": int(cpus), "oom_killed": oom == "true", "restart_count": int(restarts)}
        for name, memory, cpus, oom, restarts in (line.split() for line in raw.splitlines())
    ]


async def read_memory_events():
    result = {}
    for name in CONTAINERS:
        raw = await command("docker", "exec", name, "cat", "/sys/fs/cgroup/memory.events")
        fields = (line.split() for line in raw.splitlines())
        result[name] = {key: int(value) for key, value in fields}
    return result


async def monitor(resources, stop):
    while not stop.is_set():
        rows = await read_resources()
        resources.extend(rows)
        if any(float(row["MemPerc"].rstrip("%")) >= 90 for row in rows):
            stop.set()
            return
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), 3)


async def observe(client, path, deadline, stop, rows, *, probe=False):
    consecutive_errors = 0
    while perf_counter() < deadline and not stop.is_set():
        start = perf_counter()
        run_id = None
        try:
            response = await (client.get(path) if probe else client.post(path))
            status = response.status_code
            run_id = response.json().get("id")
        except httpx.TimeoutException:
            status = "timeout"
        except httpx.HTTPError:
            status = "transport_error"
        rows.append({"status": status, "id": run_id, "started": start,
                     "finished": perf_counter()})
        if isinstance(status, str) or (probe and status != 200):
            consecutive_errors += 1
            if probe and consecutive_errors >= 3:
                stop.set()
        else:
            consecutive_errors = 0
        await asyncio.sleep(PROBE_INTERVAL_S if probe else CLIENT_PAUSE_S)


async def execute_stage(bench, client, stage, *, offer=None):
    bench.stage = stage
    bench.phase = "e5:" + uuid4().hex
    bench.active = set()
    runs, probes, resources = [], [], []
    stop = asyncio.Event()
    consumers = [asyncio.create_task(bench.consume())
                 for _ in range(1 if stage.policy == "P0" else 4)]
    begin = perf_counter()
    deadline = begin + stage.seconds
    memory = asyncio.create_task(monitor(resources, stop))
    try:
        load = (
            [offer(client, begin, deadline, stop, runs)] if offer is not None else
            [observe(client, "/api/v1/runs", deadline, stop, runs)
             for _ in range(stage.clients)]
        )
        await asyncio.gather(
            observe(client, "/api/v1/workspace", deadline, stop, probes, probe=True), *load,
        )
        end = perf_counter()
        safety_stop = stop.is_set()
    finally:
        stop.set()
        await memory
        await bench.finish(consumers, drain_seconds=65 if offer is not None else 12)
    audit = [dict(row) for row in await bench.pool.fetch(
        "SELECT * FROM e5_runs WHERE phase=$1 ORDER BY accepted,id", bench.phase,
    )]
    return {
        "policy": stage.policy, "clients": stage.clients, "stage_seconds": stage.seconds,
        "begin": begin, "end": end, "request_rows": runs, "probe_rows": probes,
        "worker_rows": audit, "resources": resources,
        "safety_stop": safety_stop, "container_state": await read_limits(),
    }


def percentiles(values, quantiles):
    ordered = sorted(values)
    return {
        f"p{int(q * 100)}_ms": ordered[math.ceil(q * len(ordered)) - 1] * 1000
        if ordered else None for q in quantiles
    }


def memory_bytes(text):
    text = text.strip()
    for unit, multiplier in (("KiB", 1024), ("MiB", 1024**2), ("GiB", 1024**3), ("B", 1)):
        if text.endswith(unit):
            return round(float(text.removesuffix(unit).strip()) * multiplier)
    raise ValueError(f"Unknown Docker memory unit: {text}")


def summary_for(stage):
    requests = stage["request_rows"]
    probes = stage["probe_rows"]
    worker = stage["worker_rows"]
    succeeded = {row["id"] for row in requests if row["status"] == 200}
    matching = {row["id"] for row in worker if row["status"] == "ok"}
    assert succeeded <= matching
    rejected = sum(row["status"] in {429, 503} for row in requests)
    timed_out = sum(row["status"] in {504, "timeout"} for row in requests)
    probe_errors = sum(row["status"] != 200 for row in probes)
    health = {}
    for row in stage["resources"]:
        name = row["Name"]
        peaks = health.setdefault(name, {"peak_memory_bytes": 0, "peak_cpu_percent": 0.0})
        peaks["peak_memory_bytes"] = max(
            peaks["peak_memory_bytes"], memory_bytes(row["MemUsage"].split("/")[0]),
        )
        peaks["peak_cpu_percent"] = max(peaks["peak_cpu_percent"],
                                        float(row["CPUPerc"].rstrip("%")))
    for row in stage["container_state"]:
        health.setdefault(row["container"], {}).update(row)
    window = stage["end"] - stage["begin"]
    statuses = {str(code): sum(row["status"] == code for row in requests)
                for code in sorted({row["status"] for row in requests}, key=str)}
    return {
        "policy": stage["policy"], "clients": stage["clients"],
        "offered_seconds": stage["stage_seconds"],
        "elapsed_seconds": window, "requests": len(requests), "success": len(succeeded),
        "success_rps": len(succeeded) / window, "status_counts": statuses,
        "timeout_rate": timed_out / len(requests), "rejection_rate": rejected / len(requests),
        "probe_count": len(probes), "probe_errors": probe_errors,
        "probe": percentiles(
            [row["finished"] - row["started"] for row in probes if row["status"] == 200],
            (0.50, 0.95, 0.99),
        ),
        "queue": percentiles([row["started"] - row["accepted"] for row in worker], (0.50, 0.95)),
        "worker_total": percentiles(
            [row["finished"] - row["accepted"] for row in worker], (0.50, 0.95),
        ),
        "worker_audits": len(worker),
        "safety_stop": stage["safety_stop"], "containers": health,
    }


def unsafe(summary):
    return (
        summary["safety_stop"] or summary["probe_errors"] > 0
        or summary["status_counts"].get("transport_error", 0) > 0
        or not summary["success"]
        or any(row["oom_killed"] or row["restart_count"] for row in summary["containers"].values())
    )


def reconcile_archive(output, raw_path, oom_events):
    with gzip.open(raw_path, "rt", encoding="utf-8") as handle:
        stages = [json.loads(row) for row in handle]
    summaries = []
    for stage in stages:
        audit = {row["id"] for row in stage["worker_rows"]}
        assert len(audit) == len(stage["worker_rows"])
        assert not any(row["id"] in audit for row in stage["request_rows"]
                       if row["status"] in {429, 503})
        summaries.append(summary_for(stage))
    assert summaries == output["stages"]
    if any(row["oom"] or row["oom_kill"] for row in oom_events.values()):
        output["status"] = "BLOCKED_OOM"
    output["final_cgroup_memory_events"] = oom_events
    output["reconciliation"] = {
        "status": "PASS", "stages_rebuilt": len(stages),
        "unique_worker_audit_ids_per_stage": True,
        "http_success_matches_pg_success": True,
        "http_rejection_has_no_worker_audit": True,
    }


def render(results, raw_path):
    def pair(row, name):
        return "/".join(f"{x:.2f}" if x is not None else "—" for x in row[name].values())

    lines = [
        "# E5-Lite 后端并发与背压",
        "",
        "回环 TCP 上的隔离 FastAPI、Redis 异步队列/worker 与 PostgreSQL 审计。"
        "只读 GET 读取合成工作区记录，重任务经 Redis 后进入确定性异步模型替身。"
        "该负载层不经过主线鉴权、Celery 或 AgentRunService。API 和异步 worker 在同一"
        " Windows 进程，PG 和 Redis 在独立限额容器。外部模型调用 0 次，费用 ¥0。",
        "",
        f"本机 {results['hardware']['cpu']}，"
        f"{results['hardware']['cores']} 核 / {results['hardware']['logical']} 线程，"
        f"{results['hardware']['memory_bytes'] / 1024**3:.2f} GiB 内存。Docker VM "
        f"{results['hardware']['docker_cpus']} CPU / "
        f"{results['hardware']['docker_memory_bytes'] / 1024**3:.2f} GiB。"
        "现有容器同时运行，峰值按间隔采样。",
        "",
        "P0 无 worker 并发上限与无界 broker list。P1 仅限制 4 个 worker。"
        "P2 同为 4 个 worker，Redis 原子接纳限制 8 个等待请求，满即 429，"
        "端到端工作预算 200 ms，截止后 504。替身延迟 50–100 ms；请求间隔与探针策略三组一致。",
        "",
        "| 策略 | 并发 | 成功/请求 | runs/s | 读 P50/P95/P99 ms | 读错误 | "
        "排队 P50/P95 ms | 后台总耗时 P50/P95 ms | 超时 | 拒绝 |",
        "| --- | ---: | ---: | ---: | --- | ---: | --- | --- | ---: | ---: |",
    ]
    for row in results["stages"]:
        lines.append(
            f"| {row['policy']} | {row['clients']} | {row['success']}/{row['requests']} | "
            f"{row['success_rps']:.2f} | {pair(row, 'probe')} | {row['probe_errors']} | "
            f"{pair(row, 'queue')} | {pair(row, 'worker_total')} | {row['timeout_rate']:.2%} | "
            f"{row['rejection_rate']:.2%} |"
        )
    if results["status"] == "COMPLETE":
        p0, p1, p2 = results["stages"][-3:]
        lines.extend([
            "",
            f"最高完整档为 {p2['clients']} 并发。P1 的只读 P95 为 "
            f"{p1['probe']['p95_ms']:.2f} ms，P0 为 {p0['probe']['p95_ms']:.2f} ms，"
            f"P2 为 {p2['probe']['p95_ms']:.2f} ms。P2 的排队 P95 为 "
            f"{p2['queue']['p95_ms']:.2f} ms，P1 为 {p1['queue']['p95_ms']:.2f} ms。"
            f"同时 P2 拒绝 {p2['rejection_rate']:.2%}，其只读 P99 为 "
            f"{p2['probe']['p99_ms']:.2f} ms，需同时看已接纳队列和拒绝流量。",
        ])
    lines.extend([
        "",
        "| 隔离容器 | 上限 CPU / MiB | 整轮采样峰值 CPU / MiB | OOMKilled / 重启 |",
        "| --- | --- | --- | --- |",
    ])
    for name in CONTAINERS:
        states = [row["containers"][name] for row in results["stages"]]
        limit = states[-1]
        lines.append(
            f"| {name} | {limit['nano_cpus'] / 1e9:g} / {limit['memory_bytes'] / 1024**2:g} | "
            f"{max(state.get('peak_cpu_percent', 0.0) for state in states):.2f}% / "
            f"{max(state.get('peak_memory_bytes', 0) for state in states) / 1024**2:.2f} | "
            f"{any(state['oom_killed'] for state in states)} / "
            f"{max(state['restart_count'] for state in states)} |"
        )
    for name, events in results["final_cgroup_memory_events"].items():
        lines.extend([
            "",
            f"- {name} 的 cgroup 记录为 oom={events['oom']}、oom_kill={events['oom_kill']}。",
        ])
    lines.extend([
        "",
        "完整状态为 **" + results["status"] + "**。成功吞吐为收到 200 且在 PG 可核对的任务数"
        "除以该档发压至最后响应的实测秒数。读分位点只涵盖成功探针，错误各自列出。"
        "排队与后台总耗时来自审计行，计至 worker 的持久化提交前，"
        "包含进入 worker 后超时的任务；拒绝任务无 worker 审计。",
        "",
        "闭环客户端在拒绝后会更快发出下一次请求，跨策略的实际请求量可能不同。"
        "本地短时结果用于说明固定 worker 与背压的代价，不作为整个平台容量或 SLA。",
        "",
        "复现时使用两个独立且限额的容器，PG 16 与 Redis 7 分别映射到回环端口 "
        "55436、56396。以实际主机信息准备 hardware.json，再运行 "
        "`python -m benchmarks.experiments.e5_lite --output <新目录> --hardware hardware.json`。"
        "可先加 `--smoke` 检查链路与 Docker 资源采集。",
        "",
        "[汇总](evidence/exp-e5/concurrency_summary.json) · "
        f"[逐条请求、探针、PG 审计与资源样本](evidence/exp-e5/{raw_path.name})",
    ])
    return "\n".join(lines) + "\n"


async def main(args):
    hardware = json.loads(args.hardware.read_text(encoding="utf-8-sig"))
    args.output.mkdir(parents=True, exist_ok=True)
    pool = await asyncpg.create_pool(PG, min_size=2, max_size=12, timeout=3)
    broker = redis.from_url(REDIS)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    try:
        await broker.ping()
        await pool.execute(SCHEMA)
        workspace_id = uuid4().hex
        await pool.execute("INSERT INTO e5_workspace VALUES($1,$2)", workspace_id, "E5 fixture")
        bench = Benchmark(broker, pool, workspace_id)
        server = uvicorn.Server(uvicorn.Config(bench.app(), access_log=False,
                                              log_level="warning", lifespan="off"))
        server_task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(0.05)
            output = {"schema": "agenthub-e5-lite-v1", "hardware": hardware,
                      "initial_container_state": await read_limits(),
                      "initial_resources": await read_resources(), "stages": [],
                      "external_model_calls": 0, "model_cost_cny": 0}
            raw_path = args.output / "concurrency_rows.jsonl.gz"
            with (
                raw_path.open("xb") as handle,
                gzip.GzipFile(fileobj=handle, mode="wb", mtime=0) as raw,
            ):
                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{sock.getsockname()[1]}", timeout=3,
                    trust_env=False, limits=httpx.Limits(max_connections=64),
                ) as client:
                    ladders = ((2,),) if args.smoke else ((10, 25, 50), (5, 15, 30))
                    output["status"] = "BLOCKED_UNSTABLE"
                    for ladder in ladders:
                        healthy = True
                        for count in ladder:
                            for policy in ("P0", "P1", "P2"):
                                stage = Stage(policy, count, 2 if args.smoke else 30)
                                result = await execute_stage(bench, client, stage)
                                raw.write((json.dumps(result) + "\n").encode())
                                raw.flush()
                                measured = summary_for(result)
                                output["stages"].append(measured)
                                print(policy, count, measured["status_counts"], flush=True)
                                if unsafe(measured):
                                    healthy = False
                                    break
                            if not healthy:
                                break
                        if healthy:
                            output["status"] = "SMOKE" if args.smoke else "COMPLETE"
                            break
                        if args.smoke or count != 50:
                            break
            reconcile_archive(output, raw_path, await read_memory_events())
            (args.output / "concurrency_summary.json").write_text(
                json.dumps(output, indent=2) + "\n", encoding="utf-8",
            )
            (args.output / "exp-e5-backend-concurrency-report.md").write_text(
                render(output, raw_path), encoding="utf-8",
            )
            return 0 if output["status"] in {"COMPLETE", "SMOKE"} else 1
        finally:
            server.should_exit = True
            await server_task
    finally:
        sock.close()
        await broker.aclose()
        await pool.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--hardware", required=True, type=Path)
    parser.add_argument("--smoke", action="store_true")
    raise SystemExit(asyncio.run(main(parser.parse_args())))
