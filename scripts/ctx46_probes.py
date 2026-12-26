"""Public synthetic DEV trajectories. No file, model, or scoring dependencies."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass

from scripts.ctx44_session_context import prepare


@dataclass
class Probe:
    """One accumulated prefix, with delivered prepare() projections in visible."""

    records: list[dict]
    visible: list[dict]
    object_id: str
    turn: int
    routes: list[list[str]]

    def run(self, describe: Callable[..., str]) -> str:
        return describe(
            self.records,
            self.visible,
            object_id=self.object_id,
            turn=self.turn,
            routes=self.routes,
        )


def pairs(*, candidate: bool = True) -> Iterator[tuple[str, list[Probe], list[Probe]]]:
    """Yield (intervention, left, right). Only round three changes one input.

    Round four adds a superseding event on both sides. The intervention name
    stays outside describe. Set candidate=False to expose authorized history.
    """
    target, other = "匣甲", "匣乙"
    shared, first, second = "接点", "刻度", "标片"

    def event(key, slot, version, effective, value, *, obj=target, state="issued"):
        return {
            "workspace": "dev",
            "actor": "observer",
            "object_id": obj,
            "id": key,
            "slot": slot,
            "version": version,
            "effective": effective,
            "state": state,
            "value": value,
            "text": f"{slot}记录为{value}。",
        }

    def trajectory(change, *, deny=(), drop=(), extra=None):
        prefix = [
            event("a", shared, 1, 1, "北"),
            event("b", first, 1, 1, "七"),
            event("c", first, 2, 2, "九"),
            event("d", second, 1, 2, "圆", obj=other),
            change,
            *([extra] if extra else []),
            event("f", first, 4, 4, "六"),
        ]
        result = []
        for turn in range(1, 5):
            rows = [r.copy() for r in prefix if r["effective"] <= turn]
            routes = [[shared, first], [shared, second]]
            items = prepare(
                rows,
                workspace="dev",
                actor="observer",
                object_id=target,
                turn=turn,
                routes=routes,
                candidate=candidate,
                revoked_ids=deny if turn == 3 else (),
            )
            visible = [r for r in items if turn != 3 or r["id"] not in drop]
            result.append(Probe(rows, visible, target, turn, routes))
        return result

    rival = event("e", first, 2, 3, "五")
    conflict = trajectory(rival)
    yield "same_value", conflict, trajectory(event("e", first, 2, 3, "九"))
    yield "older_version", trajectory(rival), trajectory(dict(rival, version=1))
    yield "withdrawal", trajectory(rival), trajectory(dict(rival, state="revoked"))
    yield "other_object", trajectory(rival), trajectory(dict(rival, object_id=other))
    for key in ("c", "e"):
        yield "deny_" + key, trajectory(rival), trajectory(rival, deny=(key,))
        yield "drop_" + key, trajectory(rival), trajectory(rival, drop=(key,))

    # Keep the conflict on both sides. Only the alternative route changes.
    for label, delta in (
        ("alternate", {"state": "draft"}),
        ("split_objects", {"object_id": other}),
    ):
        row = event("g", second, 2, 3, "菱")
        yield (
            label,
            trajectory(rival, extra=row),
            trajectory(rival, extra=dict(row, **delta)),
        )
