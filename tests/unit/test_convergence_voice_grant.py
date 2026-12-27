"""Synthetic site signer and admitted voice scope. Never use a deployed secret."""

import hashlib
import hmac
import json
from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from apps.api import coach_grant, coach_privacy, voice_grant
from apps.api.coach_auth import CoachAccess
from apps.api.coach_learning import LearningGrant, ProjectMaterial
from apps.api.voice_access import VoiceGrant
from apps.api.voice_grant import accepted_brief, verify_voice_grant
from packages.core.errors.exceptions import AgentHubError
from packages.voice.brief import validate_brief
from packages.voice.contracts import VoiceError

NOW = 1_800_000_000
TOKEN = "synthetic-voice-test-" * 3
LEARNING_KEY = "synthetic-learning-test-" * 3
FRAME = dict(
    type="interview",
    consent=True,
    style="project",
    role="开发",
    material="【S99】团队：合成通知去重。\n【S2】待确认：测试范围。",
)


@pytest.fixture
def grant(monkeypatch):
    env = {"AGENTHUB_VOICE_SOURCE_KEY": TOKEN, "AGENTHUB_COACH_LEARNING_KEY": LEARNING_KEY}
    for module in (coach_grant, voice_grant):
        monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: NOW))
        monkeypatch.setattr(module, "os", SimpleNamespace(environ=env))
    monkeypatch.setattr(coach_privacy, "os", SimpleNamespace(getenv=env.get))
    return VoiceGrant(
        CoachAccess(SimpleNamespace(), uuid4(), uuid4()), uuid4(), uuid4(), uuid4().hex, uuid4()
    )


def _sign(prefix, payload):
    encoded = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode()
    key = LEARNING_KEY if prefix == b"coach-learning-v1" else TOKEN
    return hmac.new(key.encode(), prefix + b"\n" + encoded, hashlib.sha256).hexdigest()


def _proof(
    grant, frame=FRAME, *, issued=NOW, expires=NOW + 60, domain=b"coach-voice-material-v1", **extra
):
    fields = dict(issued_at=issued, expires_at=expires, **extra)
    payload = dict(
        **fields,
        subject_id=str(grant.access.subject_id),
        conversation_id=str(grant.conversation_id),
        request_key=grant.request_key,
        frame=frame,
    )
    return dict(**fields, signature=_sign(domain, payload))


@pytest.mark.parametrize("required", [False, True])
@pytest.mark.parametrize("extra", [{}, {"scope_digest": "ab" * 32}])
def test_signed_frame_preserves_old_protocol_and_strips_proof(grant, required, extra):
    proof = _proof(grant, **extra)
    frame = FRAME | {"proof": proof}
    assert accepted_brief(frame, grant, required=required) == validate_brief(FRAME)
    assert frame == FRAME | {"proof": proof}


@pytest.mark.parametrize(
    "digest", [None, "", False, 0, [], "A" * 64, "g" * 64, "a" * 63, "a" * 65, "a" * 64 + "\n"]
)
def test_signed_malformed_scope_is_rejected(grant, digest):
    with pytest.raises(VoiceError, match="^protocol$"):
        verify_voice_grant(_proof(grant, scope_digest=digest), grant=grant, frame=FRAME)


def test_optional_mode_never_ignores_proof_or_scope_changes(grant):
    scoped = _proof(grant, scope_digest="a" * 64)
    for proof in (
        None,
        {},
        scoped | {"scope_digest": "b" * 64},
        {key: value for key, value in scoped.items() if key != "scope_digest"},
        _proof(grant) | {"scope_digest": "a" * 64},
        _proof(grant, scope_digest="a" * 64, extra=True),
        _proof(grant, scope="a" * 64),
    ):
        with pytest.raises(VoiceError, match="^protocol$"):
            accepted_brief(FRAME | {"proof": proof}, grant, required=False)


def test_only_unsigned_numbered_frames_depend_on_required(grant):
    assert accepted_brief(FRAME, grant, required=False).sources
    with pytest.raises(VoiceError, match="^protocol$"):
        accepted_brief(FRAME, grant, required=True)


@pytest.mark.parametrize("required", [False, True])
def test_plain_frame_preserves_validation_and_privacy_errors(grant, required):
    frame = FRAME | {"material": "普通练习"}
    assert accepted_brief(frame, grant, required=required) == validate_brief(frame)
    with pytest.raises(VoiceError, match="^protocol$"):
        accepted_brief(frame | {"consent": False}, grant, required=required)
    with pytest.raises(VoiceError, match="^protocol$"):
        accepted_brief(frame | {"proof": _proof(grant, frame)}, grant, required=required)
    with pytest.raises(AgentHubError) as denied:
        accepted_brief(frame | {"material": TOKEN}, grant, required=required)
    assert denied.value.code == "COACH_PRIVATE_INPUT" and denied.value.status_code == 422


@pytest.mark.parametrize("length", [80, 800, 801, 3200])
def test_short_and_long_sources_preserve_exact_ownership(grant, length):
    frame = FRAME | {"material": FRAME["material"].ljust(length, "甲")}
    brief = verify_voice_grant(_proof(grant, frame), grant=grant, frame=frame)
    assert [(s.label, s.ownership) for s in brief.sources] == [("S99", "团队"), ("S2", "待确认")]
    assert brief.material == frame["material"]
    assert "合成" not in repr(brief)


@pytest.mark.parametrize(
    "change",
    [
        {"material": "【S1】本人：甲。【S1】团队：乙。"},
        {"material": "【S0】本人：甲。"},
        {"material": "【S100】本人：甲。"},
        {"material": "无编号的项目摘要"},
        {"material": "【S1】团队：" + "甲" * 3200},
        {"material": "【S1】本人：" + TOKEN},
        {"consent": False},
        {"style": "mixed"},
        {"repository": "synthetic"},
    ],
)
def test_even_valid_mac_cannot_bypass_brief_or_privacy_rules(grant, change):
    frame = FRAME | change
    with pytest.raises(VoiceError, match="^protocol$"):
        verify_voice_grant(_proof(grant, frame), grant=grant, frame=frame)


@pytest.mark.parametrize(
    "change",
    [
        {"role": "架构师"},
        {"role": " 开发 "},
        {"material": FRAME["material"].replace("团队", "本人")},
        {"material": FRAME["material"].replace("\n", " ")},
        {"material": FRAME["material"].replace("S99", "S98")},
    ],
)
def test_mac_covers_exact_consent_before_normalization(grant, change):
    with pytest.raises(VoiceError, match="^protocol$"):
        verify_voice_grant(_proof(grant), grant=grant, frame=FRAME | change)


def test_authenticated_scope_and_canonical_request_key(grant):
    for other in (
        replace(grant, access=replace(grant.access, subject_id=uuid4())),
        replace(grant, conversation_id=uuid4()),
        replace(grant, request_key=uuid4().hex),
    ):
        with pytest.raises(VoiceError):
            verify_voice_grant(_proof(grant), grant=other, frame=FRAME)
    for bad in (replace(grant, request_key="A" * 32), replace(grant, conversation_id=UUID(int=0))):
        with pytest.raises(VoiceError):
            verify_voice_grant(_proof(bad), grant=bad, frame=FRAME)


@pytest.mark.parametrize(("start", "end"), [(0, 91), (6, 60), (-60, 0), (0, 0), (1, -1), (0.0, 60)])
def test_time_bounds_reject_invalid_or_expired_proofs(grant, start, end):
    proof = _proof(grant, issued=NOW + start, expires=NOW + end)
    with pytest.raises(VoiceError):
        verify_voice_grant(proof, grant=grant, frame=FRAME)


def test_recheck_expires_before_panel_idle_and_requires_new_signature(grant, monkeypatch):
    proof = _proof(grant, issued=NOW + 5, expires=NOW + 95)
    verify_voice_grant(proof, grant=grant, frame=FRAME)
    monkeypatch.setattr(voice_grant.time, "time", lambda: NOW + 95)
    with pytest.raises(VoiceError):
        verify_voice_grant(proof, grant=grant, frame=FRAME)
    with pytest.raises(VoiceError):
        verify_voice_grant(proof | {"expires_at": NOW + 96}, grant=grant, frame=FRAME)
    renewed = _proof(grant, issued=NOW + 95, expires=NOW + 155)
    verify_voice_grant(renewed, grant=grant, frame=FRAME)


@pytest.mark.parametrize("length", [800, 801])
def test_plain_voice_note_is_not_a_signed_project_source(grant, length):
    material = "甲" * length
    frame = FRAME | {"material": material}
    if length == 800:
        assert validate_brief(frame).sources == ()
    else:
        with pytest.raises(VoiceError):
            validate_brief(frame)
    with pytest.raises(ValidationError):
        ProjectMaterial(material=material)
    with pytest.raises(VoiceError):
        verify_voice_grant(_proof(grant, frame), grant=grant, frame=frame)


def test_text_proof_and_local_panel_proof_cannot_authorize_voice(grant, monkeypatch):
    body = dict(
        subject_id=str(grant.access.subject_id),
        conversation_id=str(grant.conversation_id),
        client_token=grant.request_key,
        issued_at=NOW,
        expires_at=NOW + 60,
        facts={"project": {"material": FRAME["material"]}},
    )
    text = LearningGrant(**body, signature=_sign(b"coach-learning-v1", body))
    scope = dict(
        subject_id=grant.access.subject_id,
        conversation_id=grant.conversation_id,
        client_token=grant.request_key,
        problem_id=None,
    )
    assert coach_grant.verify_learning(text, **scope) == body["facts"]
    voice = _proof(grant)
    for invalid in (
        text.model_dump(),
        voice | {"signature": text.signature},
        _proof(grant, domain=b"coach-learning-v1"),
        _proof(grant, domain=b"voice-practice-v1"),
        voice | {"repository_id": 1},
        voice | {"issued_at": NOW - 1},
        None,
    ):
        with pytest.raises(VoiceError):
            verify_voice_grant(invalid, grant=grant, frame=FRAME)
    with pytest.raises(AgentHubError):
        coach_grant.verify_learning(
            text.model_copy(update={"signature": voice["signature"]}), **scope
        )
    monkeypatch.setattr(voice_grant, "os", SimpleNamespace(environ={}))
    with pytest.raises(VoiceError):
        verify_voice_grant(voice, grant=grant, frame=FRAME)
