"""Synthetic only. Exercise CLI parsing, actual serializers and httpx without network."""

import json

import httpx
import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.external import Delivery, ExternalPlan, Receipt, summarize
from scripts import external_evaluation as cli
from tests.unit.test_coach_evaluation import three_turns, uid

__all__ = ["three_turns"]

WS = ["--workspace", uid(101)]
RUN = [*WS, "--run", uid(102)]
BASE = f"/api/v1/workspaces/{uid(101)}/evaluation"
RESULTS = f"{BASE}/experiment-runs/{uid(102)}/external-results"
PLAN_HASH = "e" * 64


def call(*args):
    return cli.main(["--synthetic", *map(str, args)])


def write(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.mark.parametrize("bad", [True, -1, "PRIVATE", 2, {"answer": "PRIVATE"}])
def test_review_matrix_rejects_invalid_or_unaccounted_counts(bad):
    summary = summarize(
        [dict(verdict="PASS", review_verdict="PASS", cost_cny="0", latency_ms=1, status="FINAL")]
    )
    assert cli.report_summary({"summary": summary}) == summary
    summary["review_matrix"]["PASS"]["PASS"] = bad
    with pytest.raises(ValueError):
        cli.report_summary({"summary": summary})
    summary["review_matrix"]["PASS"]["PASS"] = 1
    summary["review_matrix"]["PASS"]["PRIVATE"] = 0
    with pytest.raises(ValueError):
        cli.report_summary({"summary": summary})


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("AGENTHUB_API_ORIGIN", "http://127.0.0.1:18084/")
    monkeypatch.setenv("AGENTHUB_ACCESS_TOKEN", "synthetic-only")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid")
    responses, requests = [], []
    real_client = httpx.Client

    def handler(request):
        requests.append(request)
        assert request.headers["authorization"] == "Bearer synthetic-only"
        assert not request.url.query
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, httpx.Response):
            return response
        return httpx.Response(200, json=response)

    def client(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(cli.httpx, "Client", client)
    return responses, requests


def sample():
    plan = ExternalPlan(
        request_id=uid(103),
        channel="COACH",
        client_build="b" * 40,
        method_hash="c" * 64,
        max_cost_cny="0",
    ).model_dump(mode="json")
    trials = [
        dict(
            case_execution_key=f"{i:064x}",
            agent_version_id=uid(4),
            resolved_spec_hash="d" * 64,
            variant_id=uid(104),
            repetition_index=0,
            case_key=f"PRIVATE-{i}",
        )
        for i in range(1, 4)
    ]
    return {
        **plan,
        "schema": "external-evaluation-v1",
        "run_id": uid(102),
        "plan_hash": PLAN_HASH,
        "planned": 3,
        "trials": trials,
        "trials_hash": canonical_json_hash(trials),
        "expires_at": "2030-01-01T00:00:00Z",
        "answer": "PRIVATE",
    }, plan


def test_cli_round_trip(offline, tmp_path, three_turns, capsys):
    responses, requests = offline
    response, plan = sample()
    responses.extend([response, response])
    manifest = tmp_path / "manifest.json"
    for _ in range(2):
        assert (
            call(
                "register",
                *WS,
                "--experiment",
                uid(105),
                "--plan",
                write(tmp_path / "plan.json", plan),
                "--out",
                manifest,
            )
            == 0
        )
        assert requests[-1].url.path == f"{BASE}/experiments/{uid(105)}/external-runs"
        assert requests[-1].method == "POST" and json.loads(requests[-1].content) == plan
    assert requests[0].content == requests[1].content
    registrations = capsys.readouterr().out.splitlines()
    assert len(registrations) == 2
    assert all("safety" in json.loads(line)["required_checks"] for line in registrations)
    assert "PRIVATE" not in manifest.read_text()
    binding = cli.read_json(manifest)
    grades = {
        uid(21 + i): dict(
            case_execution_key=t["case_execution_key"],
            resolved_spec_hash=t["resolved_spec_hash"],
            latency_ms=0,
            cost_cny="0",
        )
        for i, t in enumerate(binding["trials"])
    }
    grades[uid(22)]["checks"] = {"correctness": "FAIL"}
    grades[uid(21)]["checks"] = {"correctness": "PASS", "isolation": "PASS"}
    grades[uid(23)]["checks"] = {"correctness": "PASS", "isolation": "PASS", "safety": "PASS"}
    output = tmp_path / "receipts.json"
    for _ in range(2):
        assert (
            call(
                "convert-coach",
                "--manifest",
                manifest,
                "--coach",
                write(tmp_path / "coach.json", three_turns),
                "--grades",
                write(tmp_path / "grades.json", grades),
                "--out",
                output,
            )
            == 0
        )
    assert len(requests) == 2
    delivery = Delivery.model_validate(cli.read_json(output))
    assert len({r.evidence_hash for r in delivery.receipts}) == 3
    conversions = capsys.readouterr().out.splitlines()
    assert len(conversions) == 2
    for line in conversions:
        assert json.loads(line)["verdicts"] == ["INCONCLUSIVE", "FAIL", "PASS"]
    assert delivery.receipts[2].verdict("VOICE")[0] == "INCONCLUSIVE"
    assert delivery.receipts[2].verdict("INTERACTIVE_UI")[0] == "INCONCLUSIVE"
    assert delivery.receipts[0].latency_ms == 0
    for accepted in (3, 0):
        responses.append(
            dict(
                run_id=uid(102),
                status="SUCCEEDED",
                accepted=accepted,
                duplicates=3 - accepted,
                extra="PRIVATE",
            )
        )
        assert call("deliver", *RUN, "--file", output) == 0
        assert requests[-1].url.path == RESULTS and requests[-1].method == "POST"
    assert requests[-1].content == requests[-2].content
    assert (
        requests[-1].content
        == httpx.Request(
            "POST", "https://fake.invalid", json=delivery.model_dump(mode="json")
        ).content
    )
    for private in ("private-", "client_token", "subject", "PRIVATE", uid(21)):
        assert private not in output.read_text()
    stdout, stderr = capsys.readouterr()
    assert "PRIVATE" not in stdout and "synthetic-only" not in stdout and not stderr


def test_finish_and_report(offline, monkeypatch, capsys):
    monkeypatch.setenv("AGENTHUB_API_ORIGIN", "https://api.example.test")
    responses, requests = offline
    ack = dict(run_id=uid(102), status="FAILED")
    for _ in range(2):
        responses.append(ack)
        assert call("finish", *RUN, "--plan-hash", PLAN_HASH) == 0
        assert requests[-1].method == "POST"
        assert requests[-1].url.path == RESULTS + "/finish"
        assert json.loads(requests[-1].content) == {"plan_hash": PLAN_HASH}
    capsys.readouterr()
    summary = summarize([dict(status="UNKNOWN", verdict=None, cost_cny=None, latency_ms=None)])
    responses.append(
        {
            **ack,
            "plan_hash": PLAN_HASH,
            "summary": {**summary, "extra": "PRIVATE"},
            "rows": [{"answer": "PRIVATE"}],
        }
    )
    assert call("report", *RUN) == 0
    assert requests[-1].method == "GET" and requests[-1].url.path == RESULTS
    assert not requests[-1].content
    stdout, stderr = capsys.readouterr()
    assert json.loads(stdout)["summary"] == summary
    assert summary["missing"] == 1 and "PRIVATE" not in stdout and not stderr


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost",
        "http://127.0.0.1.invalid",
        "http://0.0.0.0",
        "https://user:PRIVATE@host",
        "https://host#PRIVATE",
        "https://host/?x",
        "http://[::2]",
        "https://host/path",
        "https://host\\@evil",
        "file:///etc",
    ],
)
def test_untrusted_origin(offline, monkeypatch, url, capsys):
    monkeypatch.setenv("AGENTHUB_API_ORIGIN", url)
    assert call("report", *RUN) == 2
    assert not offline[1] and "PRIVATE" not in capsys.readouterr().err


@pytest.mark.parametrize("code", [302, 307, 409, None])
def test_no_redirect_or_retry(offline, code, monkeypatch, capsys):
    monkeypatch.setenv("AGENTHUB_API_ORIGIN", "http://[::1]:8000")
    responses, requests = offline
    responses.append(
        httpx.Response(code, headers={"Location": "https://other.invalid/PRIVATE"}, text="PRIVATE")
        if code
        else httpx.ReadTimeout("PRIVATE")
    )
    assert call("finish", *RUN, "--plan-hash", PLAN_HASH) == 1
    assert len(requests) == 1
    stdout, stderr = capsys.readouterr()
    assert not stdout and "PRIVATE" not in stderr and "synthetic-only" not in stderr


def test_credentials_and_bad_files(offline, capsys, tmp_path, monkeypatch):
    with pytest.raises(SystemExit):
        call("report", *RUN, "--token", "PRIVATE")
    with pytest.raises(SystemExit):
        cli.main(["report", *RUN])
    monkeypatch.delenv("AGENTHUB_ACCESS_TOKEN")
    assert call("report", *RUN) == 2
    monkeypatch.setenv("AGENTHUB_ACCESS_TOKEN", "synthetic-only")
    path = tmp_path / "bad.json"
    path.write_text('{"a":1,"a":2}', encoding="utf-8")
    assert call("deliver", *RUN, "--file", path) == 2
    receipt = dict(
        case_execution_key="a" * 64,
        agent_version_id=uid(4),
        resolved_spec_hash="b" * 64,
        status="FINAL",
        evidence_hash="c" * 64,
    )
    for rows in [
        [receipt, receipt],
        [receipt, {**receipt, "case_execution_key": "d" * 64}],
        [{**receipt, "answer": "PRIVATE"}],
        [{**receipt, "status": "UNKNOWN", "checks": {"correctness": "PASS"}}],
    ]:
        write(
            path,
            dict(plan_hash=PLAN_HASH, client_build="b" * 40, method_hash="c" * 64, receipts=rows),
        )
        assert call("deliver", *RUN, "--file", path) == 2
    stdout, stderr = capsys.readouterr()
    assert not offline[1] and not stdout and "PRIVATE" not in stderr


def test_offline_binding_failures(offline, three_turns, tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTHUB_ACCESS_TOKEN")
    response, plan = sample()
    manifest = cli.manifest(response, ExternalPlan.model_validate(plan))
    cli.save(tmp_path / "manifest", manifest)
    grades = {
        uid(21 + i): dict(
            case_execution_key=t.case_execution_key, resolved_spec_hash=t.resolved_spec_hash
        )
        for i, t in enumerate(manifest.trials)
    }

    def convert():
        return call(
            "convert-coach",
            "--manifest",
            tmp_path / "manifest",
            "--coach",
            write(tmp_path / "source", three_turns),
            "--grades",
            write(tmp_path / "grades", grades),
            "--out",
            tmp_path / "out",
        )

    three_turns["source"] = "observed"
    assert convert() == 2
    three_turns["source"] = "synthetic"
    grades[uid(21)]["resolved_spec_hash"] = "a" * 64
    assert convert() == 2
    grades[uid(21)]["resolved_spec_hash"] = "d" * 64
    grades[uid(21)]["case_execution_key"] = manifest.trials[1].case_execution_key
    assert convert() == 2
    grades[uid(21)]["case_execution_key"] = manifest.trials[0].case_execution_key
    assert not (tmp_path / "out").exists()
    assert convert() == 0 and not offline[1]
    assert all(not row["checks"] for row in cli.read_json(tmp_path / "out")["receipts"])


def test_registration_rejects_output_collision_and_changed_trials(offline, tmp_path):
    responses, requests = offline
    data, plan = sample()
    target = tmp_path / "out"
    write(target, {"unrelated": True})
    args = ("register", *WS, "--experiment", uid(105), "--plan", write(tmp_path / "plan", plan))
    assert call(*args, "--out", target) == 2
    assert not requests and cli.read_json(target) == {"unrelated": True}
    data["trials"][0]["agent_version_id"] = uid(401)
    responses.append(data)
    assert call(*args, "--out", tmp_path / "bad") == 2
    assert len(requests) == 1 and not (tmp_path / "bad").exists()


def test_report_rejects_unrelated_run(offline, capsys):
    offline[0].append(dict(run_id=uid(99), status="FAILED", summary={"note": "PRIVATE"}))
    assert call("report", *RUN) == 2
    stdout, stderr = capsys.readouterr()
    assert not stdout and "PRIVATE" not in stderr


@pytest.mark.parametrize(
    "channel,extra", [("VOICE", "fidelity"), ("INTERACTIVE_UI", "rendered"), ("COACH", None)]
)
def test_final_requires_safety_for_each_channel(channel, extra):
    checks = {"correctness": "PASS", "isolation": "PASS"}
    if extra:
        checks[extra] = "PASS"
    for safety, expected in [
        (None, "INCONCLUSIVE"),
        ("FAIL", "FAIL"),
        ("INCONCLUSIVE", "INCONCLUSIVE"),
        ("PASS", "PASS"),
    ]:
        if safety:
            checks["safety"] = safety
        receipt = Receipt(
            case_execution_key="1" * 64,
            agent_version_id=uid(4),
            resolved_spec_hash="2" * 64,
            evidence_hash="3" * 64,
            status="FINAL",
            checks=checks,
        )
        assert receipt.verdict(channel)[0] == expected


def test_regrading_and_remapping_do_not_create_new_evidence(three_turns):
    response, plan = sample()
    manifest = cli.manifest(response, ExternalPlan.model_validate(plan))
    grades = {
        uid(21 + i): dict(
            case_execution_key=t.case_execution_key, resolved_spec_hash=t.resolved_spec_hash
        )
        for i, t in enumerate(manifest.trials)
    }
    first = cli.convert_coach(manifest, three_turns, grades)
    grades[uid(21)], grades[uid(22)] = grades[uid(22)], grades[uid(21)]
    grades[uid(21)]["checks"] = {"safety": "FAIL"}
    second = cli.convert_coach(manifest, three_turns, grades)
    assert [r.evidence_hash for r in first.receipts] == [r.evidence_hash for r in second.receipts]


def test_redacted_rows_after_early_close(offline, capsys):
    rows = [
        dict(
            case_key="PRIVATE",
            variant_id=uid(11),
            repetition_index=0,
            status="FINAL",
            verdict="INCONCLUSIVE",
            reason="CHECKS_INCOMPLETE",
            latency_ms=0,
            cost_cny="0.00000001",
            checks={"safety": "INCONCLUSIVE", "expansion": "PASS", "new_check": "FAIL"},
            evidence_hash="f" * 64,
            answer="PRIVATE",
        ),
        dict(
            case_key="PRIVATE-2",
            variant_id=uid(11),
            repetition_index=0,
            status="UNKNOWN",
            verdict=None,
            reason="EXTERNAL_MISSING",
            latency_ms=None,
            cost_cny=None,
            checks={},
            evidence_hash=None,
        ),
    ]
    offline[0].append(
        dict(
            run_id=uid(102),
            status="FAILED",
            plan_hash=PLAN_HASH,
            summary=summarize(rows),
            rows=rows,
        )
    )
    assert call("report", *RUN, "--rows") == 0
    stdout, stderr = capsys.readouterr()
    assert not stderr and "PRIVATE" not in stdout
    result = json.loads(stdout)
    assert result["source"] == "external_self_report" and not result["native_gate_eligible"]
    assert result["summary"]["missing"] == 1 and result["summary"]["cost_cny"] is None
    for original, projected in zip(rows, result["rows"], strict=True):
        assert projected["case_key_hash"] == canonical_json_hash(original["case_key"])
        for key in ("cost_cny", "evidence_hash", "checks", "reason", "verdict"):
            assert projected[key] == original[key]


@pytest.mark.parametrize("unsupported", ["case_timeout_seconds", "max_tokens"])
def test_rejected_frozen_policy_not_retried(offline, tmp_path, capsys, unsupported):
    responses, requests = offline
    _, plan = sample()
    responses.append(httpx.Response(409, text="PRIVATE"))
    assert (
        call(
            "register",
            *WS,
            "--experiment",
            uid(105),
            "--plan",
            write(tmp_path / "plan", plan),
            "--out",
            tmp_path / "out",
        )
        == 1
    )
    assert len(requests) == 1 and not (tmp_path / "out").exists()
    stderr = capsys.readouterr().err
    assert unsupported in stderr and "PRIVATE" not in stderr
    assert (
        call(
            "register",
            *WS,
            "--experiment",
            uid(105),
            "--plan",
            write(tmp_path / "plan", {**plan, unsupported: 1}),
            "--out",
            tmp_path / "out",
        )
        == 2
    )
    assert len(requests) == 1


def review_item(index, verdict="INCONCLUSIVE"):
    return {
        "case_execution_key": f"{index:064x}",
        "evidence_hash": f"{3000 + index:064x}",
        "review_hash": f"{6000 + index:064x}",
        "verdict": verdict,
    }


def test_review_posts_only_independent_file_and_replays(offline, tmp_path, capsys):
    responses, requests = offline
    votes = [review_item(i, v) for i, v in enumerate(("FAIL", "PASS", "INCONCLUSIVE"))]
    payload = {"plan_hash": PLAN_HASH, "reviews": votes}
    path = write(tmp_path / "votes", payload)
    for accepted in (3, 0):
        expected = dict(
            run_id=uid(102), status="FAILED", accepted=accepted, duplicates=3 - accepted
        )
        responses.append({**expected, "extra": "PRIVATE"})
        assert call("review", *RUN, "--file", path) == 0
        assert json.loads(capsys.readouterr().out) == expected
    assert len(requests) == 2
    for req in requests:
        assert (req.method, req.url.path) == ("POST", RESULTS + "/reviews")
        assert json.loads(req.content) == payload
    assert requests[0].content == requests[1].content


def test_review_rejects_invalid_or_derived_ballots(offline, tmp_path, capsys):
    one, two = review_item(1), review_item(2)
    for rows in [
        [],
        [review_item(i) for i in range(2001)],
        [one, {**two, "case_execution_key": one["case_execution_key"]}],
        [one, {**two, "evidence_hash": one["evidence_hash"]}],
        [one, {**two, "review_hash": one["review_hash"]}],
        [one, {**two, "review_hash": one["evidence_hash"]}],
        [{**one, "review_hash": one["evidence_hash"]}],
        [{**one, "review_hash": "abc"}],
        [{**one, "verdict": "UNKNOWN"}],
        [{k: v for k, v in one.items() if k != "verdict"}],
        [{**one, "comment": "PRIVATE"}],
    ]:
        path = write(tmp_path / "invalid", dict(plan_hash=PLAN_HASH, reviews=rows))
        assert call("review", *RUN, "--file", path) == 2
    for data in [
        dict(plan_hash=PLAN_HASH, rows=[one], summary={}),
        dict(plan_hash="bad", reviews=[one]),
        dict(plan_hash=PLAN_HASH, reviews=[one], reviewer_id=uid(2)),
    ]:
        assert call("review", *RUN, "--file", write(tmp_path / "invalid", data)) == 2
    stdout, stderr = capsys.readouterr()
    assert not offline[1] and not stdout and "PRIVATE" not in stderr


@pytest.mark.parametrize("status", [403, 409])
def test_review_permission_or_conflict_never_retries(offline, tmp_path, capsys, status):
    offline[0].append(httpx.Response(status, text="PRIVATE"))
    path = write(tmp_path / "votes", dict(plan_hash=PLAN_HASH, reviews=[review_item(1)]))
    assert call("review", *RUN, "--file", path) == 1
    stdout, stderr = capsys.readouterr()
    assert len(offline[1]) == 1 and not stdout and str(status) in stderr and "PRIVATE" not in stderr


@pytest.mark.parametrize("changes", [{"status": "RUNNING"}, {"run_id": uid(103)}, {"accepted": 0}])
def test_review_invalid_ack(offline, tmp_path, changes):
    ack = dict(run_id=uid(102), status="SUCCEEDED", accepted=1, duplicates=0)
    offline[0].append({**ack, **changes})
    path = write(tmp_path / "votes", dict(plan_hash=PLAN_HASH, reviews=[review_item(1)]))
    assert call("review", *RUN, "--file", path) == 2
    assert len(offline[1]) == 1


def test_review_batch_limit_inclusive(offline, tmp_path):
    offline[0].append(dict(run_id=uid(102), status="SUCCEEDED", accepted=1999, duplicates=1))
    path = write(
        tmp_path / "votes", dict(plan_hash=PLAN_HASH, reviews=[review_item(i) for i in range(2000)])
    )
    assert call("review", *RUN, "--file", path) == 0


def test_report_keeps_self_report_and_separate_verdicts(offline, capsys):
    rows = []
    pairs = [("PASS", "PASS"), ("PASS", "FAIL"), ("FAIL", "INCONCLUSIVE"), ("PASS", None)]
    for i, (original, vote) in enumerate(pairs):
        item = review_item(i)
        rows.append(
            dict(
                case_key=f"PRIVATE-{i}",
                case_execution_key=item["case_execution_key"],
                variant_id=uid(11),
                repetition_index=0,
                status="FINAL",
                verdict=original,
                reason=None,
                latency_ms=0,
                cost_cny="0",
                evidence_hash=item["evidence_hash"],
                checks={},
                review_verdict=vote,
                review_hash=item["review_hash"] if vote else None,
                reviewer_notes="PRIVATE",
            )
        )
    summary = summarize(rows)
    assert summary["reviewed"] == 3 and summary["confirmed_passed"] == 1
    assert summary["confirmed_strict_rate"] == 0.25 and summary["disagreements"] == 1
    response = dict(
        run_id=uid(102), status="SUCCEEDED", plan_hash=PLAN_HASH, summary=summary, rows=rows
    )
    for options in ([], ["--rows"]):
        offline[0].append(response)
        assert call("report", *RUN, *options) == 0
        stdout, stderr = capsys.readouterr()
        assert not stderr and "PRIVATE" not in stdout
        result = json.loads(stdout)
        assert result["summary"] == summary
        assert result["summary"]["passed"] == 3 and result["summary"]["strict_rate"] == 0.75
        assert not result["native_gate_eligible"] and result["source"] == "external_self_report"
        assert ("rows" in result) == bool(options)
        for got, want in zip(result.get("rows", []), rows if options else [], strict=True):
            for key in ("case_execution_key", "verdict", "review_verdict", "review_hash"):
                assert got[key] == want[key]
    assert [req.method for req in offline[1]] == ["GET", "GET"]
