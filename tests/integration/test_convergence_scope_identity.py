"""A site can attest two distinct revisions with byte-identical excerpts."""

import hashlib
from uuid import uuid4

from packages.core.project_material import PROJECT_REQUEST
from tests.integration.test_coach_code import _absent, _open
from tests.integration.test_coach_learning import _signed
from tests.integration.test_coach_presentation import _post, _script
from tests.integration.test_coach_project_materials import (
    classroom,
    db_factory,
    migrated_database,
    pytestmark,
)

__all__ = ["db_factory", "migrated_database", "pytestmark"]


async def test_scope_change_and_unsigned_downgrade_never_attach(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    material = "【S3】团队：样本，负责消费端的消息去重。"
    scopes = [hashlib.sha256(v.encode()).hexdigest() for v in ("same/a", "other/a", "same/b")]
    token = uuid4().hex
    _script(monkeypatch, model, ("A", ""))
    async with client:
        path, _ = await _open(client, owner)
        endpoint = path + "/turns/stream"

        def body(**kwargs):
            project = {"material": material, **kwargs}
            grant = _signed(owner, path, token, facts={"project": project})
            return dict(input_text=PROJECT_REQUEST, client_token=token, learning_context=grant)

        for value in (None, "not-a-scope", "A" * 64):
            rejection = await client.post(endpoint, headers=owner, json=body(scope_digest=value))
            assert rejection.status_code == 422
            _absent((material,), rejection.text)
        forged = body(scope_digest=scopes[0])
        forged["learning_context"]["facts"]["project"]["scope_digest"] = scopes[1]
        assert (await client.post(endpoint, headers=owner, json=forged)).status_code == 403
        assert not model.requests

        run, turn, live = await _post(client, path, owner, body(scope_digest=scopes[0]))
        run2, turn2, replay = await _post(client, path, owner, body(scope_digest=scopes[0]))
        assert (run, turn) == (run2, turn2)
        assert live[-1]["payload"]["output"] == replay[-1]["payload"]["output"]
        for conflict in [body(), *(body(scope_digest=s) for s in scopes[1:])]:
            response = await client.post(endpoint, headers=owner, json=conflict)
            assert response.status_code == 409
            _absent((*scopes, material), response.text)
        assert len(model.requests) == 1
        _absent(scopes, (model.requests[0].messages, live, replay))
        assert (await client.delete(path, headers=owner)).status_code == 204
