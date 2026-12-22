"""Exercise Coach GET with the existing ASGI client and in-memory SQL fixture."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.coach_auth import CoachAccess, coach_access
from apps.api.routes import coach_runs
from packages.agent_runtime.models import AgentRun
from packages.core.presentation import CODE_CATEGORIES, MAX_CODE_LINES
from packages.threads.coach_models import CoachBinding
from packages.threads.coach_requests import CoachRequest
from tests.unit.test_coach_presentation_read import site, store

__all__ = ["site", "store"]


@pytest.mark.asyncio
async def test_openapi_advertises_only_the_public_location_on_status(site):
    models = site.app.openapi()["components"]["schemas"]
    status = models["CoachRunStatusResponse"]
    assert "code_annotation" in status["properties"]
    assert "code_annotation" not in status["required"]
    assert "code_annotation" not in models["CoachRunResponse"]["properties"]
    annotation = models["CodeAnnotation"]
    assert annotation["additionalProperties"] is False
    fields = annotation["properties"]
    assert set(fields) == set(annotation["required"]) == {"v", "line", "category"}
    assert tuple(fields["category"]["enum"]) == CODE_CATEGORIES
    assert fields["line"]["maximum"] == MAX_CODE_LINES


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("category", "line"),
    [("boundary", 3), ("logic", 1), ("implementation", 200), ("complexity", 99), ("syntax", 10)],
)
async def test_only_last_scoped_model_projects_a_location(site, category, line):
    site.step(1, "tree")
    label = f"{category}_{line}"
    site.step(
        3,
        safe_metadata={
            "presentation_v1": label,
            "tool_count": 0,
            "practice_snapshot": "private-source",
            "patch": "private-fix",
        },
    )
    site.step(2, "logic_5")
    site.step(4, "dp", workspace_id=uuid4())
    site.step(5, "syntax_1", agent_run_id=uuid4())
    site.step(6, "array", kind="AUXILIARY_MODEL")
    response = await site.client.get(site.path)
    assert response.status_code == 200
    assert len(site.queries) == 2
    body = response.json()
    assert body["code_annotation"] == {"v": 1, "line": line, "category": category}
    assert body["final_output"] == "answer"
    for marker in ("teaching_view", "presentation_v1", label, "private-", "practice_snapshot"):
        assert marker not in response.text
    assert (await site.client.get(site.path)).json() == body
    assert "code_annotation" not in (await site.client.post(site.path + "/cancel")).json()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "choice",
    [
        None,
        "none",
        "logic_0",
        "logic_201",
        "logic_03",
        "logic_３",
        "Logic_3",
        "boundary_3\n",
        "boundary_3" + "x" * 1000,
        "other_3",
        "[[view:logic_3]]",
        {"category": "logic", "line": 3},
        ["logic_3"],
        True,
    ],
)
async def test_bad_final_label_never_revives_previous_annotation(site, choice):
    site.step(1, "boundary_3")
    site.step(2, choice)
    response = await site.client.get(site.path)
    assert response.status_code == 200 and response.json()["final_output"] == "answer"
    assert "code_annotation" not in response.json() and "teaching_view" not in response.json()
    assert "hidden-marker" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "visible"),
    [
        ("静态分析\n定位=第3行\n原因=未检查唯一候选，第11行才返回。", True),
        ("定位=第11行", False),
        ("**根因行：** 第 11 行", False),
        ("定位=第3行\n定位=第11行", False),
        ("结论=正确\n依据=闭区间包含端点。", False),
    ],
)
async def test_reply_can_veto_but_never_redirect_the_annotation(site, body, visible):
    site.step(1, "boundary_3")
    with site.store.engine.begin() as db:
        db.execute(site.store.tables[AgentRun].update().values(final_output=body))
    response = await site.client.get(site.path)
    data = response.json()
    assert data["final_output"] == body
    if visible:
        assert data["code_annotation"]["line"] == 3
    else:
        assert "code_annotation" not in data


@pytest.mark.asyncio
async def test_long_label_is_dropped_before_api_parsing(site, monkeypatch):
    site.step(1, "syntax_1" + "private" * 50)
    parsed = []
    monkeypatch.setattr(coach_runs, "parse_code_label", parsed.append)
    response = await site.client.get(site.path)
    assert response.status_code == 200
    assert "private" not in response.text and "code_annotation" not in response.json()
    assert parsed == [None]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"status": "FAILED"},
        {"status": "CANCELLED"},
        {"status": "CANCEL_REQUESTED"},
        {"status": "RUNNING"},
        {"tool_call_count": 1},
        {"final_output": " \n"},
    ],
)
async def test_unsuitable_run_has_no_annotation(site, change):
    site.step(1, "boundary_3")
    with site.store.engine.begin() as db:
        db.execute(site.store.tables[AgentRun].update().values(**change))
    response = await site.client.get(site.path)
    assert response.status_code == 200
    assert "code_annotation" not in response.json()


@pytest.mark.asyncio
async def test_body_failed_step_and_tool_proposal_cannot_supply_annotation(site):
    text = "[[view:boundary_3]]\nanswer"
    with site.store.engine.begin() as db:
        db.execute(site.store.tables[AgentRun].update().values(final_output=text))
    for sequence, change in enumerate(
        [
            None,
            {"status": "FAILED"},
            {"status": "CANCELLED"},
            {"safe_metadata": {"presentation_v1": "logic_3", "tool_count": 1}},
        ]
    ):
        if change:
            site.step(sequence, "boundary_3", **change)
        response = await site.client.get(site.path)
        assert response.status_code == 200 and response.json()["final_output"] == text
        assert "code_annotation" not in response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["foreign", "revoked", "unreserved"])
async def test_denied_request_discloses_neither_answer_nor_annotation(site, fault):
    site.step(1, "boundary_3")
    if fault == "foreign":
        other = CoachAccess(site.access.context, uuid4(), site.access.agent_id)
        site.app.dependency_overrides[coach_access] = lambda: other
    else:
        with site.store.engine.begin() as db:
            if fault == "revoked":
                db.execute(
                    site.store.tables[CoachBinding].update().values(revoked_at=datetime.now(UTC))
                )
            else:
                db.execute(site.store.tables[CoachRequest].delete())
    response = await site.client.get(site.path)
    assert response.status_code == 404
    for marker in ("answer", "code_annotation", "boundary", "hidden-marker"):
        assert marker not in response.text


@pytest.mark.parametrize(
    "change",
    [
        {"v": True},
        {"v": 2},
        {"line": False},
        {"line": "3"},
        {"line": 0},
        {"line": 201},
        {"category": "unknown"},
        {"source": "private"},
        {"executed": True},
        {"patch": "private"},
    ],
)
def test_annotation_schema_forbids_coercion_and_payloads(change):
    with pytest.raises(ValidationError):
        coach_runs.CodeAnnotation.model_validate(
            {"v": 1, "line": 3, "category": "boundary"} | change
        )
