"""What /cutover does to an existing server's channels. Pure: no Discord.

- adopted: an old channel mapped (/cutover map) onto a spec channel is renamed
  to it (and taken out of Archive/Legacy if it was there); /setup then moves it
  home and sets its permissions. Its history stays: old #chat becomes #general.
- renamed: an unmapped old channel whose name a spec channel uses becomes
  old-<name>, in place, permissions untouched. /setup finds channels by name,
  so it would otherwise take the old channel over as the new one.
- left alone: every other channel stays where it is, as it is. The server's
  owner manages old channels by hand (2026-12-14: nothing is hidden).
Non-Vezina categories emptied by adoption are deleted (a category holds no
messages).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

from vezina import names
from vezina.layout.spec import ServerSpec

Kind = Literal["text", "voice", "other"]
LEGACY_PREFIX = "old-"


@dataclass(frozen=True)
class Chan:
    id: int
    name: str
    kind: Kind
    category: str | None


@dataclass(frozen=True)
class Adopt:
    id: int
    name: str
    target: str
    parked: bool  # in Archive or Legacy: taken out first


@dataclass(frozen=True)
class Rename:
    id: int
    name: str
    new_name: str


@dataclass(frozen=True)
class Plan:
    adopt: tuple[Adopt, ...] = ()
    renamed: tuple[Rename, ...] = ()
    left_alone: int = 0
    empty_categories: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()


def is_parked(category: str | None) -> bool:
    return names.is_parked_category(category)


def spec_channels(spec: ServerSpec) -> dict[str, str]:
    """{spec channel name: kind}."""
    return {ch.name: ch.kind for cat in spec.categories for ch in cat.channels}


def mapping_problem(chan: Chan, target: str, kinds: Mapping[str, str]) -> str | None:
    if target not in kinds:
        return f"#{chan.name} → #{target}: not a Vezina channel"
    if chan.kind != kinds[target]:
        return f"#{chan.name} → #{target}: a {chan.kind} channel can't become a {kinds[target]} one"
    return None


def plan(
    channels: Iterable[Chan],
    categories: Iterable[str],
    spec: ServerSpec,
    mapping: Mapping[int, str],
) -> Plan:
    channels = list(channels)
    kinds = spec_channels(spec)
    spec_categories = {c.name for c in spec.categories}
    present = {c.id for c in channels}
    problems = [f"mapped channel {cid} is gone" for cid in mapping if cid not in present]

    adopt: list[Adopt] = []
    for chan in channels:
        target = mapping.get(chan.id)
        if target is None:
            continue
        if problem := mapping_problem(chan, target, kinds):
            problems.append(problem)
        else:
            adopt.append(Adopt(chan.id, chan.name, target, is_parked(chan.category)))
    adopted = {a.id for a in adopt}
    taken = {a.target for a in adopt}

    renamed: list[Rename] = []
    left_alone = 0
    for chan in channels:
        if chan.id in adopted or is_parked(chan.category):
            continue
        # a spec name outside the spec's categories (or the target of a mapping)
        # would be found by /setup's name lookup: an old #general must not become
        # the new one. In a spec category it is the spec channel itself (a rerun).
        clash = chan.name in taken or (chan.name in kinds and chan.category not in spec_categories)
        if clash:
            renamed.append(Rename(chan.id, chan.name, f"{LEGACY_PREFIX}{chan.name}"))
        else:
            left_alone += 1

    staying = {c.category for c in channels if c.id not in adopted}
    empty = tuple(
        cat
        for cat in categories
        if cat not in spec_categories and not is_parked(cat) and cat not in staying
    )
    return Plan(tuple(adopt), tuple(renamed), left_alone, empty, tuple(problems))


def describe(p: Plan, limit: int = 1500) -> list[str]:
    """The plan as short lines (a phone screen)."""

    def listing(items: list[str]) -> str:
        text = ", ".join(items)
        return text if len(text) <= limit else text[: limit - 1] + "…"

    lines = ["**Cutover plan**"]
    if p.adopt:
        lines.append("Keep, with history:")
        lines += [f"• #{a.name} → #{a.target}" for a in p.adopt]
    else:
        lines.append("Keep, with history: none (`/cutover map` to choose)")
    if p.renamed:
        moved = [f"#{m.name}→#{m.new_name}" for m in p.renamed]
        lines.append(f"Rename in place (name clash, {len(moved)}): {listing(moved)}")
    if p.left_alone:
        lines.append(f"Left as they are (yours to manage): {p.left_alone}")
    if p.empty_categories:
        lines.append(f"Delete empty categories: {listing(list(p.empty_categories))}")
    lines += [f"⚠️ {problem}" for problem in p.problems]
    lines.append("Then /setup builds the rest.")
    return lines
