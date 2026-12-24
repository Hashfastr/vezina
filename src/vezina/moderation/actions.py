"""Turn detector verdicts into a moderation response. Pure: no Discord imports.

Policy: SECURITY verdicts quarantine the author (a timeout as long as Discord
allows, renewed until a moderator acts), delete the messages and ping
moderators urgently. HIGH verdicts mute the author (a Discord timeout of
`timeout_minutes`), delete the offending messages and ping moderators, who then
Unmute, Keep muted (extends the timeout to `keep_muted_hours`) or Ban from the
report. WARN verdicts delete the message, warn the member and report it
quietly. LOW verdicts only produce a quiet report: no timeout, no deletion, no ping.

Detectors refire on every message of a burst, so `IncidentThrottle` collapses
repeats into one incident: later messages are still deleted, but the author is
not re-timed-out and moderators get one report per incident.

A timeout never shortens a longer one already running (a quarantine's, a
moderator's): Discord replaces a timeout, it doesn't extend it
(`keeps_longer_timeout`).
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from vezina.moderation.detectors import Severity, Verdict

HIGH_INCIDENT_SECONDS = 300
LOW_REPEAT_SECONDS = 600
MESSAGE_INDEX_SIZE = 10_000
QUARANTINE_MINUTES = 28 * 24 * 60  # Discord's longest timeout; renewed while quarantined


@dataclass(frozen=True)
class Response:
    severity: Severity | None
    should_timeout: bool = False
    timeout_minutes: int = 0
    delete_ids: tuple[int, ...] = ()
    ping_moderators: bool = False
    should_report: bool = False
    reasons: tuple[str, ...] = ()
    detectors: tuple[str, ...] = ()
    warn: bool = False  # tell the member why their message went (WARN)
    quarantine: bool = False  # SECURITY: keep evidence, mute until a moderator acts


NO_ACTION = Response(severity=None)


def keeps_longer_timeout(
    timed_out_until: datetime | None, duration: timedelta, now: datetime
) -> bool:
    """Whether a member's timeout (`timed_out_until`) already runs past `now +
    duration`: a quarantine's or a moderator's longer one, which a timeout of
    `duration` would cut short."""
    return timed_out_until is not None and timed_out_until > now + duration


def plan_response(verdicts: Sequence[Verdict], timeout_minutes: int = 60) -> Response:
    """What to do about a message, given every verdict it produced."""
    if not verdicts:
        return NO_ACTION
    severity = max(v.severity for v in verdicts)
    muted = severity >= Severity.HIGH
    if severity is Severity.SECURITY:
        minutes = QUARANTINE_MINUTES
    else:
        minutes = timeout_minutes if muted else 0
    return Response(
        severity=severity,
        should_timeout=muted,
        timeout_minutes=minutes,
        delete_ids=tuple(
            sorted({i for v in verdicts if v.severity >= Severity.WARN for i in v.message_ids})
        ),
        ping_moderators=muted,
        should_report=True,
        reasons=tuple(v.reason for v in verdicts),
        detectors=tuple(dict.fromkeys(v.detector for v in verdicts)),
        warn=severity is Severity.WARN,  # a mute's DM already says why
        quarantine=severity is Severity.SECURITY,
    )


def _silenced(response: Response) -> Response:
    """Same deletions, but no new timeout, report or ping."""
    return replace(
        response,
        should_timeout=False,
        ping_moderators=False,
        should_report=False,
        warn=False,
        quarantine=False,
    )


class IncidentThrottle:
    """Remembers recent incidents so repeats don't spam reports or re-timeout.

    * After a HIGH or SECURITY incident, everything from that user for
      `high_seconds` is part of the same incident (only deletions still
      happen), unless it is more severe: a SECURITY verdict during a HIGH
      incident still quarantines.
    * A LOW or WARN report (and warning) for the same user and detector is
      sent at most once per `low_seconds`; WARN deletions always happen.
    """

    def __init__(
        self, high_seconds: float = HIGH_INCIDENT_SECONDS, low_seconds: float = LOW_REPEAT_SECONDS
    ):
        self._high_window = timedelta(seconds=high_seconds)
        self._low_window = timedelta(seconds=low_seconds)
        self._high_until: dict[int, tuple[datetime, Severity]] = {}
        self._low_until: dict[tuple[int, str], datetime] = {}

    def admit(self, user_id: int, response: Response, now: datetime) -> Response:
        """Return `response`, downgraded if it repeats a recent incident."""
        if response.severity is None:
            return response
        until, level = self._high_until.get(user_id, (now, Severity.LOW))
        if until > now and response.severity <= level:
            return _silenced(response)
        if response.severity >= Severity.HIGH:
            self._high_until[user_id] = (now + self._high_window, response.severity)
            return response
        if until > now:
            return _silenced(response)
        fresh = [d for d in response.detectors if self._low_until.get((user_id, d), now) <= now]
        for detector in fresh:
            self._low_until[(user_id, detector)] = now + self._low_window
        return response if fresh else _silenced(response)

    def clear(self, user_id: int) -> None:
        """Forget a user's incidents, e.g. after a moderator unmutes them."""
        self._high_until.pop(user_id, None)
        for key in [k for k in self._low_until if k[0] == user_id]:
            del self._low_until[key]

    def prune(self, now: datetime) -> None:
        """Drop expired entries; call periodically to free memory."""
        self._high_until = {k: v for k, v in self._high_until.items() if v[0] > now}
        self._low_until = {k: t for k, t in self._low_until.items() if t > now}


class MessageIndex:
    """Bounded message_id -> channel_id map of recently seen messages, used to
    delete messages that a verdict names from other channels."""

    def __init__(self, max_size: int = MESSAGE_INDEX_SIZE):
        self._max_size = max_size
        self._channels: OrderedDict[int, int] = OrderedDict()

    def add(self, message_id: int, channel_id: int) -> None:
        self._channels[message_id] = channel_id
        self._channels.move_to_end(message_id)
        while len(self._channels) > self._max_size:
            self._channels.popitem(last=False)

    def channel_of(self, message_id: int) -> int | None:
        return self._channels.get(message_id)

    def __len__(self) -> int:
        return len(self._channels)
