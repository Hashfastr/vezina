"""Lookups in a built ServerSpec that only tests need (layout.reconcile walks it itself)."""

from vezina.layout.spec import Overwrites, ServerSpec, overwrites


def home_category(spec: ServerSpec, channel_name: str) -> str | None:
    """Name of the category a spec channel belongs in, or None if not in the spec."""
    for category in spec.categories:
        if any(ch.name == channel_name for ch in category.channels):
            return category.name
    return None


def channel_overwrites(spec: ServerSpec, channel_name: str) -> Overwrites | None:
    """The overwrites a spec channel should carry, or None if not in the spec."""
    for category in spec.categories:
        for channel in category.channels:
            if channel.name == channel_name:
                return overwrites(category.channel_access(channel), spec.role_names)
    return None
