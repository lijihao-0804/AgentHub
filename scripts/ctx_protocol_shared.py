"""Shared adapters for the guarded CTX45–50 trials and paired CTX49–50 expansion."""


async def execute_guarded(executor, policies, row, layout, *, arm, scope, path, transport):
    """Keep the protocol's live policy table and its original execution boundary."""
    return await executor(
        row,
        layout,
        arm=arm,
        scope=scope,
        path=path,
        transport=transport,
        policies=policies,
        guard=True,
    )


def check_expansion(contracts):
    for before, after in zip(contracts[::2], contracts[1::2], strict=True):
        if (
            before["prefix"] != after["prefix"]
            or before["size"] > after["size"]
            or (before["context"] == after["context"]) != (before["wire"] == after["wire"])
            or (before["wire"] == after["wire"]) != (before["size"] == after["size"])
        ):
            raise ValueError("Inconsistent context expansion")
    return contracts
