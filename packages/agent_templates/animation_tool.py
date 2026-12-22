"""Public animation choices for the Coach prompt."""

from packages.core.animation_catalog import ANIMATIONS, show_animation

__all__ = ["animation_menu", "show_animation"]


def animation_menu() -> str:
    """Return the complete public menu in ascending problem order."""
    return "|".join(f"{number}:{title}" for number, title in ANIMATIONS.items())
