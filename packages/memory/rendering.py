"""Render each governed note inside one atomic context-budget candidate."""

from html import escape

from packages.agent_runtime.memory_governance import (
    ScopedMemoryRecord,
    format_enhanced_memory_notes,
)
from packages.memory.contracts import MemoryProjection, SelectedMemory


def memory_entry(item: SelectedMemory) -> dict[str, str]:
    content = item.content
    if item.condition or item.scope_tags or item.shared_constraint:
        note = ScopedMemoryRecord(
            memory_id=str(item.id),
            kind=item.kind,
            content=escape(content, quote=False),
            condition=escape(item.condition or ", ".join(item.scope_tags), quote=False) or None,
            scope_tags=item.scope_tags,
            valid_until=item.expires_at,
            source_ref="workspace constraint" if item.shared_constraint else None,
        )
        content = format_enhanced_memory_notes((note,))
    return MemoryProjection(str(item.id), item.kind, content).as_payload()
