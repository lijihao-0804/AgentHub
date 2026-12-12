import type { PointerEvent } from "react";

export function moveGlassHighlight(event: PointerEvent<HTMLElement>) {
  if (event.pointerType !== "mouse" || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  const surface = event.currentTarget;
  const bounds = surface.getBoundingClientRect();
  surface.style.setProperty("--glass-pointer-x", `${event.clientX - bounds.left}px`);
  surface.style.setProperty("--glass-pointer-y", `${event.clientY - bounds.top}px`);
}
