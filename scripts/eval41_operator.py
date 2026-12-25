"""Scoped operator adapter for a priced, non-streaming native evaluation.

No global replacement of gateway classes. The worker supplies the bound turn
only after checking the lease and current workspace access. Logs contain no
messages, source labels, provider identifiers or credentials.
"""

import json
from decimal import Decimal
from time import perf_counter_ns

from packages.evaluation.environments.business import (
    active_release,
    consume_business_turn,
    inspect_proposal,
)
from packages.model_gateway.adapters.openai_compatible.adapter import build_request
from packages.model_gateway.registry import ProviderRegistry
from scripts.eval41_dispatch import Pilot
from scripts.eval41_release import ReviewedTrial
from scripts.eval42_decision import SCOPED_PROTOCOL, select_contract


class LocalTrialRegistry(ProviderRegistry):
    def __init__(self, pilot: Pilot, review: ReviewedTrial, rows: list[dict], *, record):
        super().__init__()
        review.verify_rows(rows)
        if len(pilot.items) != len(rows) or pilot.repetitions != review.repetitions:
            raise ValueError("Trial plan mismatch")
        self._prompts = (review.prompt_by_arm["baseline"], review.prompt_by_arm["candidate"])
        self._pilot = pilot
        self._method = review.method_hash
        self._record = record

    @property
    def scoped_variant(self):
        return self._pilot.variants[1] if self._prompts[1] == SCOPED_PROTOCOL else None

    async def complete(self, profile, credential, request):
        identity, index, projection = consume_business_turn(self)
        pilot = self._pilot
        if (
            active_release() != self._method
            or pilot.workspace_id != identity.workspace_id
            or pilot.run_id != identity.run_id
            or str(profile.workspace_id) != str(pilot.workspace_id)
            or str(credential.workspace_id) != str(pilot.workspace_id)
            or self.name_for(profile) != "native"
        ):
            raise PermissionError("Trial adapter context mismatch")
        i = pilot.items.index(identity.item_id)
        arm = pilot.variants.index(identity.variant_id)
        state = json.loads(projection)["state"]
        request, wire_prompt = select_contract(
            request, self._prompts[arm], cited="sources" in state
        )
        data = build_request(profile, credential, request, stream=False)
        if data["messages"][-1]["content"] != projection:
            raise ValueError("Trial input changed")
        attempt = pilot.reserve(
            slot=(i, arm, identity.repetition_index, index),
            endpoint=credential.base_url,
            data=data,
            prompt=wire_prompt,
            message=json.loads(projection)["message"],
        )
        row = dict(i=i, arm=("baseline", "candidate")[arm], rep=identity.repetition_index, t=index)
        self._record(
            dict(row, event="send", bytes=len(json.dumps(data, ensure_ascii=False).encode()))
        )
        start = perf_counter_ns()
        try:
            response = await super().complete(profile, credential, request)
        except BaseException:
            self._record(dict(row, event="error"))
            raise
        row.update(event="return", ms=round((perf_counter_ns() - start) / 1e6), complete=False)
        usage = response.usage
        if (
            usage is not None
            and response.finish_reason == "stop"
            and response.content
            and response.content.strip()
            and not response.tool_calls
        ):
            paid = pilot.ledger.settle(
                attempt, input_tokens=usage.input_tokens, output_tokens=usage.output_tokens
            )
            row.update(
                complete=True,
                input=usage.input_tokens,
                output=usage.output_tokens,
                micro=int(Decimal(paid) * 1000000),
            )
            row["proposal_code"] = inspect_proposal(
                response.content,
                state,
                state.get("sources"),
                scoped=arm == 1 and self.scoped_variant is not None,
            )[1]
        self._record(row)
        return response

    async def stream(self, *args, **kwargs):
        raise PermissionError("Trial stream disabled")
        yield

    async def health(self, *args, **kwargs):
        raise PermissionError("No additional trial calls")
