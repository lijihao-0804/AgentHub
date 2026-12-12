import type { PointerEvent } from "react";

const pending = new WeakMap<HTMLElement, { x: number; y: number }>();
let motion: MediaQueryList | undefined;

export function moveGlassHighlight(event: PointerEvent<HTMLElement>) {
  if (event.pointerType !== "mouse") return;
  motion ??= window.matchMedia("(prefers-reduced-motion: no-preference)");
  if (!motion.matches) return;

  const surface = event.currentTarget;
  const scheduled = pending.get(surface);
  if (scheduled) {
    scheduled.x = event.clientX;
    scheduled.y = event.clientY;
    return;
  }

  const point = { x: event.clientX, y: event.clientY };
  pending.set(surface, point);
  window.requestAnimationFrame(() => {
    pending.delete(surface);
    if (!surface.isConnected || !motion?.matches) return;
    const bounds = surface.getBoundingClientRect();
    surface.style.setProperty("--glass-pointer-x", `${point.x - bounds.left}px`);
    surface.style.setProperty("--glass-pointer-y", `${point.y - bounds.top}px`);
  });
}
