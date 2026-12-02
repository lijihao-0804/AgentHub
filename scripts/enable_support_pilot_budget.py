"""Bind the isolated support pilot to an operator-reviewed billing proof."""

from __future__ import annotations

import argparse
import asyncio
import re
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from packages.core.config.settings import get_settings
from packages.core.database import create_database
from packages.evaluation.case_budget_config import load_case_budget_registry
from packages.model_gateway.pilot_budget_models import SupportPilotBudget


def is_bailian_beijing_chat_endpoint(value: str) -> bool:
    parts = urlsplit(value)
    host = parts.hostname or ""
    return (
        parts.scheme == "https"
        and parts.port in {None, 443}
        and parts.username is None
        and parts.password is None
        and parts.path.rstrip("/") == "/compatible-mode/v1"
        and not parts.query
        and not parts.fragment
        and (
            host == "dashscope.aliyuncs.com"
            or re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}\.cn-beijing\.maas\.aliyuncs\.com", host)
            is not None
        )
    )


async def enable(workspace_id: UUID, attestation_id: str, *, meter_usage: bool = False) -> None:
    settings = get_settings()
    if workspace_id not in settings.evaluation_sandbox_workspace_ids:
        raise ValueError("The workspace is not in the configured evaluation sandbox.")
    registry = load_case_budget_registry(settings.evaluation_case_budget_attestations_path)
    proof = registry.get(attestation_id)
    if (
        proof is None
        or proof.workspace_id != workspace_id
        or proof.currency != "CNY"
        or proof.route.provider != "openai-compatible"
        or not proof.route.model.startswith("deepseek-")
        or not is_bailian_beijing_chat_endpoint(proof.route.effective_endpoint)
        or not proof.request_evidence.supports_local_function_tools
    ):
        raise ValueError("Supply a valid China-mainland Bailian DeepSeek support-tool proof.")
    engine, factory = create_database(settings.database_url)
    try:
        async with factory() as session, session.begin():
            await session.execute(
                insert(SupportPilotBudget)
                .values(
                    workspace_id=workspace_id,
                    attestation_id=attestation_id,
                )
                .on_conflict_do_nothing()
            )
            current = await session.scalar(
                select(SupportPilotBudget)
                .where(SupportPilotBudget.workspace_id == workspace_id)
                .with_for_update()
            )
            if current is None or current.attestation_id != attestation_id:
                raise ValueError("A different workspace or billing proof already owns the pilot.")
            if meter_usage:
                input_rate = max(
                    proof.input_price_per_1m,
                    proof.cached_input_price_per_1m or proof.input_price_per_1m,
                )
                if current.metered_basis is None:
                    current.metered_basis = proof.basis_identity
                    current.metered_input_rate = input_rate
                    current.metered_output_rate = proof.output_price_per_1m
                elif (
                    current.metered_basis != proof.basis_identity
                    or current.metered_input_rate != input_rate
                    or current.metered_output_rate != proof.output_price_per_1m
                ):
                    raise ValueError("The pilot already has a different frozen metering basis.")
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace_id", type=UUID)
    parser.add_argument("attestation_id")
    parser.add_argument(
        "--meter-usage",
        action="store_true",
        help="Count confirmed usage at the frozen proof rates for the pilot caps.",
    )
    args = parser.parse_args()
    try:
        asyncio.run(enable(args.workspace_id, args.attestation_id, meter_usage=args.meter_usage))
    except ValueError as error:
        parser.exit(2, f"{error}\n")
    print("Support pilot budget enabled for the isolated workspace.")


if __name__ == "__main__":
    main()
