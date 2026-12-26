"""Explicit transport for newly authorized block trials. Never enabled by discovery."""

from scripts.ctx43_gateway import ContextTransport
from scripts.ctx_block_plan import FrozenBlocks


class BlockTransport(ContextTransport):
    def __init__(self, host, key, directory, *, plan, ceiling_fen):
        if type(plan) is not FrozenBlocks:
            raise ValueError("Expected frozen families")
        required = 2 * sum(len(f.slots) for b in plan.blocks for f in b)
        if type(ceiling_fen) is not int or not required <= ceiling_fen <= 5000:
            raise ValueError("Block limit unavailable")
        super().__init__(host, key, directory, short_context=True, reservation_fen=required)
        self._ledger = plan.ledger(directory)
        self.plan = plan

    @property
    def ledger(self):
        return self._ledger

    def open_block(self, index, *, registry, publication, authorize):
        self.verify_trial(self._workspace)
        self.plan.open_native_block(
            self.ledger, index, registry=registry, publication=publication, authorize=authorize
        )

    async def ask(self, *args, **kwargs):
        raise PermissionError("Use the authenticated context request route")
