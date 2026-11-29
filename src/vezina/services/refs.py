"""Message references stored in kv as "channel_id:message_id"."""

from __future__ import annotations


def format_ref(channel_id: int, message_id: int) -> str:
    return f"{channel_id}:{message_id}"


def parse_ref(value: str | None) -> tuple[int, int] | None:
    """Parse a kv 'channel_id:message_id' value; None if absent or malformed."""
    try:
        channel_id, message_id = (int(x) for x in (value or "").split(":"))
    except ValueError:
        return None
    return channel_id, message_id


def message_in(value: str | None, channel_id: int) -> int | None:
    """The referenced message's id if it is in `channel_id`; None if it is
    elsewhere, absent or malformed."""
    ref = parse_ref(value)
    return ref[1] if ref is not None and ref[0] == channel_id else None
