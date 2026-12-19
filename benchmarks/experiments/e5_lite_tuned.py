"""Measure process-local admission and paced arrivals in the isolated E5-Lite app."""

import argparse
import asyncio
import gzip
import json
import socket
from functools import partial
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import asyncpg
import httpx
import redis.asyncio as redis
import uvicorn
from fastapi.responses import JSONResponse

from benchmarks.experiments import e5_lite as base

TUNED_QUEUE = 16
TUNED_DEADLINE_S = 0.70
MAX_OPEN_IN_FLIGHT = 384
PREVIOUS = Path("docs/reviews/evidence/exp-e5/concurrency_summary.json")


class TunedBenchmark(base.Benchmark):
    def __init__(self, broker, pool, workspace_id):
        super().__init__(broker, pool, workspace_id)
        self.pending = set()
        self.max_pending = 0
        self.local_rejections = 0

    async def run(self):
        if self.stage.policy != "P2-tuned":
            return await super().run()
        run_id = uuid4().hex
        # No await between check and reservation. Both handlers and consumers run on
        # this single event loop; this is not a cross-replica admission contract.
        if len(self.pending) >= TUNED_QUEUE:
            self.local_rejections += 1
            return JSONResponse(status_code=429, content={"id": run_id})
        self.pending.add(run_id)
        self.max_pending = max(self.max_pending, len(self.pending))
        accepted = perf_counter()
        deadline = accepted + TUNED_DEADLINE_S
        future = asyncio.get_running_loop().create_future()
        self.waiters[run_id] = future
        item = json.dumps({"id": run_id, "accepted": accepted, "deadline": deadline})
        try:
            # Keep the waiting slot through client cancellation or ambiguous push.
            # Only the consumer can release it after claiming the queued item.
            await self.broker.rpush(self.phase, item)
            try:
                async with asyncio.timeout_at(deadline):
                    result = await asyncio.shield(future)
            except TimeoutError:
                result = "timeout"
            return JSONResponse(status_code=200 if result == "ok" else 504,
                                content={"id": run_id})
        finally:
            self.waiters.pop(run_id, None)

    async def consume(self):
        if self.stage.policy != "P2-tuned":
            await super().consume()
            return
        while True:
            record = await self.broker.blpop(self.phase, timeout=1)
            if record is None:
                continue
            item = json.loads(record[1])
            self.pending.remove(item["id"])
            task = asyncio.create_task(self.execute(item))
            self.active.add(task)
            await task


async def one_arrival(client, due, rows):
    started = perf_counter()
    run_id = None
    try:
        response = await client.post("/api/v1/runs")
        status = response.status_code
        run_id = response.json().get("id")
    except httpx.TimeoutException:
        status = "timeout"
    except httpx.HTTPError:
        status = "transport_error"
    rows.append({"status": status, "id": run_id, "scheduled": due,
                 "started": started, "finished": perf_counter()})


async def open_arrivals(rate, seconds, client, begin, deadline, stop, rows):
    active = set()
    try:
        for index in range(int(rate * seconds)):
            due = begin + index / rate
            delay = due - perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
            if (
                stop.is_set() or perf_counter() >= deadline + 0.10
                or len(active) >= MAX_OPEN_IN_FLIGHT
            ):
                stop.set()
                break
            task = asyncio.create_task(one_arrival(client, due, rows))
            active.add(task)
            task.add_done_callback(active.discard)
    finally:
        await asyncio.gather(*active)


def summarize(stage):
    result = base.summary_for(stage)
    audits = {row["id"] for row in stage["worker_rows"]}
    rejected_ids = {row["id"] for row in stage["request_rows"] if row["status"] == 429}
    assert audits.isdisjoint(rejected_ids)
    result.update({field: stage[field] for field in ("mode", "arrival_rate", "max_pending",
                                                     "local_rejections")})
    if result["policy"] == "P2-tuned":
        assert result["local_rejections"] == len(rejected_ids)
        assert result["max_pending"] <= TUNED_QUEUE
    if stage["mode"] == "open":
        gaps = [row["started"] - row["scheduled"] for row in stage["request_rows"]]
        result["arrival_scheduler"] = {
            "scheduled": int(stage["arrival_rate"] * stage["stage_seconds"]),
            "started": len(gaps), "lag": base.percentiles(gaps, (0.50, 0.95, 0.99)),
        }
    return result


def stage_plans(smoke):
    if smoke:
        return [(base.Stage("P2-tuned", 2, 2), None), (base.Stage("P2-tuned", 0, 2), 12)]
    return [
        (base.Stage("P2", 50, 30), None), (base.Stage("P2-tuned", 50, 30), None),
        *((base.Stage(policy, 0, 30), rate) for rate in (30, 60, 100)
          for policy in ("P0", "P1", "P2-tuned")),
    ]


def render(summary):
    lines = [
        "# E5-Lite 背压精修复验",
        "",
        "使用同一 FastAPI 和异步 worker、独立限额 Redis/PG、"
        "回环 TCP 和 50–100 ms 模型替身。外部模型调用 0 次，费用 ¥0。",
        "",
        "旧 P2 每次尝试均访问 Redis 判水位。新 P2-tuned 以同一进程事件循环内"
        "的待领取槽位集合做 O(1) 检查与预占。拒绝不访问 Redis/PG，"
        "接受后仍由 Redis 分发、PG 持久化。4 个 worker、16 个等待槽、700 ms 截止。"
        "进程内计数不提供跨副本限制，接纳异常时保守保留槽位直至该档停止。",
        "",
        "闭环保持 50 个并发客户端，每次响应后等待 40 ms。开放环按指定速率调度，"
        "不因前一请求拒绝而提前下一次到达。每档 30 秒，单档数据用于观察效应和取舍。",
        "发压结束后停止派发，最多等待 65 秒排空已接纳任务。客户端统一 3 秒超时，"
        "已超时的请求仍可能产生后台审计，不计入 HTTP 成功吞吐。",
        "",
        "| 模式 | 策略 | 负载 | 成功 / 请求 | runs/s | 只读 P95 / P99 ms | "
        "排队 P95 ms | 超时 | 主动拒绝 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in [*summary["historical_closed_50"], *summary["stages"]]:
        load = row["arrival_rate"] or row["clients"]
        lines.append(
            f"| {row['mode']} | {row['policy']} | {load} | {row['success']}/{row['requests']} | "
            f"{row['success_rps']:.2f} | {row['probe']['p95_ms']:.2f} / "
            f"{row['probe']['p99_ms']:.2f} | {row['queue']['p95_ms']:.2f} | "
            f"{row['timeout_rate']:.2%} | {row['rejection_rate']:.2%} |"
        )
    closed = {row["policy"]: row for row in summary["stages"] if row["mode"] == "closed"}
    if {"P2", "P2-tuned"} <= closed.keys():
        old, tuned = closed["P2"], closed["P2-tuned"]
        lines.extend([
            "",
            "同轮闭环 P2→P2-tuned，"
            f"成功吞吐 {old['success_rps']:.2f}→{tuned['success_rps']:.2f} runs/s，"
            f"只读 P95 {old['probe']['p95_ms']:.2f}→{tuned['probe']['p95_ms']:.2f} ms，"
            f"P99 {old['probe']['p99_ms']:.2f}→{tuned['probe']['p99_ms']:.2f} ms。"
            f"主动拒绝率 {old['rejection_rate']:.2%}→{tuned['rejection_rate']:.2%}，"
            "闭环仍会产生大量拒绝。等待槽放宽后，已接纳任务可能排队更久。"
            "本轮同时改变了接纳路径、等待深度和截止时间，单档差异不提供因果消融或显著性推断。",
        ])
    lines.extend([
        "",
        "| 限额容器 | CPU / MiB 上限 | 实测 CPU / MiB 峰值 | cgroup OOM / OOM kill |",
        "| --- | ---: | ---: | ---: |",
    ])
    for config in summary["initial_container_state"]:
        name = config["container"]
        peaks = [stage["containers"][name] for stage in summary["stages"]]
        peak_cpu = max(row.get("peak_cpu_percent", 0) for row in peaks)
        peak_memory = max(row.get("peak_memory_bytes", 0) for row in peaks) / 1024**2
        memory_events = summary["final_cgroup_memory_events"][name]
        lines.append(
            f"| {name} | {config['nano_cpus'] / 1e9:g} / "
            f"{config['memory_bytes'] / 1024**2:g} | {peak_cpu:.2f}% / "
            f"{peak_memory:.2f} | {memory_events['oom']} / {memory_events['oom_kill']} |"
        )
    lines.extend([
        "",
        f"状态 **{summary['status']}**。计费、逐条 HTTP 结果、PG 审计、探针、"
        "资源时间点与开放环调度误差均随证据发布。"
        "这是单进程本地压测，端到端业务运行时和生产 SLA 另行验证。",
        "",
        "[复验汇总](evidence/exp-e5/concurrency_tuned_summary.json) · "
        "[逐条记录](evidence/exp-e5/concurrency_tuned_rows.jsonl.gz) · "
        "[历史三组汇总](evidence/exp-e5/concurrency_summary.json)",
    ])
    return "\n".join(lines) + "\n"


async def run(args):
    args.output.mkdir(parents=True, exist_ok=True)
    previous = json.loads(PREVIOUS.read_text(encoding="utf-8"))
    broker = redis.from_url(base.REDIS)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    pool = await asyncpg.create_pool(base.PG, min_size=2, max_size=12, timeout=3)
    try:
        await broker.ping()
        await pool.execute(base.SCHEMA)
        fixture_id = uuid4().hex
        await pool.execute("INSERT INTO e5_workspace VALUES($1,$2)", fixture_id, "E5 fixture")
        bench = TunedBenchmark(broker, pool, fixture_id)
        server = uvicorn.Server(uvicorn.Config(bench.app(), access_log=False,
                                              log_level="warning", lifespan="off"))
        server_task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(0.05)
            output = {
                "schema": "agenthub-e5-lite-tuned-v1", "status": "BLOCKED_UNSTABLE",
                "hardware": json.loads(args.hardware.read_text(encoding="utf-8-sig")),
                "initial_container_state": await base.read_limits(), "stages": [],
                "external_model_calls": 0, "model_cost_cny": 0,
                "historical_closed_50": [
                    {**row, "mode": "历史闭环", "arrival_rate": None} for row in previous["stages"]
                    if row["clients"] == 50
                ],
            }
            raw_path = args.output / "concurrency_tuned_rows.jsonl.gz"
            with (
                raw_path.open("xb") as handle,
                gzip.GzipFile(fileobj=handle, mode="wb", mtime=0) as raw,
            ):
                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{sock.getsockname()[1]}", timeout=3,
                    trust_env=False, limits=httpx.Limits(max_connections=388),
                ) as client:
                    for stage, rate in stage_plans(args.smoke):
                        assert not bench.pending
                        bench.max_pending = bench.local_rejections = 0
                        offer = partial(open_arrivals, rate, stage.seconds) if rate else None
                        measured = await base.execute_stage(bench, client, stage, offer=offer)
                        measured.update({
                            "mode": "open" if rate else "closed", "arrival_rate": rate,
                            "max_pending": bench.max_pending,
                            "local_rejections": bench.local_rejections,
                        })
                        item = summarize(measured)
                        raw.write((json.dumps(measured) + "\n").encode())
                        raw.flush()
                        output["stages"].append(item)
                        print(item["mode"], item["policy"], rate, item["status_counts"],
                              flush=True)
                        if base.unsafe(item) or bench.pending:
                            break
                    else:
                        output["status"] = "SMOKE" if args.smoke else "COMPLETE"
            output["final_cgroup_memory_events"] = await base.read_memory_events()
            if any(row["oom"] or row["oom_kill"]
                   for row in output["final_cgroup_memory_events"].values()):
                output["status"] = "BLOCKED_OOM"
            with gzip.open(raw_path, "rt", encoding="utf-8") as handle:
                assert [summarize(json.loads(row)) for row in handle] == output["stages"]
            (args.output / "concurrency_tuned_summary.json").write_text(
                json.dumps(output, indent=2) + "\n", encoding="utf-8",
            )
            (args.output / "exp-e5-backend-concurrency-tuned.md").write_text(
                render(output), encoding="utf-8",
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
    raise SystemExit(asyncio.run(run(parser.parse_args())))
