"""End-of-game card, in the pre-game image's style (pure: data in, PNG bytes out).

The game summary (cogs.live.post_summary; it takes the place of the game-ending
period's post) is this card, posted only once `missing` finds nothing the NHL
has yet to publish (nothing is posted otherwise). Layout
(LAYOUT = SIDE; STACKED puts the boxscore below the rest, in one column):

    header     away logo · the final score · home logo      } centred across
    status     "CAR WIN · Final/OT", game shots             } the full width
    ---------------------------------------------------------------------------
    stars      the three stars, photos in circles   | boxscore  every goal in
    goalies    saves/shots, SV%, GA, decision       |   order: period and time,
    leaders    away | home: top 3 by shots on goal  |   the team's logo, scorer
               and by blocked shots                 |   and strength, running
    shootout   each team's shooters (if any)        |   score; assists below
    ---------------------------------------------------------------------------
    underdog   "UNDERDOG WIN · CAR +165" in red between two red rules, when the
               closing moneyline made the winner an underdog (games.underdog)
"""

from __future__ import annotations

import io
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from vezina.games.card import (
    BOLD,
    FONT,
    INK,
    INVITE_ROOM,
    MUTED,
    NO_INVITE,
    PAD_X,
    PAD_Y,
    SEP_INSET,
    SEP_SPACE,
    TABLE_SIZE,
    WIDTH,
    Group,
    Invite,
    Part,
    Section,
    TeamLogo,
    centred_rich,
    circle_crop,
    clip,
    compose,
    draw_rich,
    font,
    heading,
    invite_block,
    largest_size,
    open_rgba,
    paint,
    png_bytes,
    rich_width,
    ruled_caption,
    rules,
    stack,
    table,
    team_columns,
)
from vezina.games.events import Goal, tracked
from vezina.games.score_image import (
    SHOTS_SIZE,
    STATUS_SIZE,
    ScoreCard,
    goals_section,
    header,
    score_card,
    shootout_section,
    shots_line,
)
from vezina.games.standings import format_pct
from vezina.nhl.models import FINAL_STATES, GoalieLine, PlayByPlay, Star

FILENAME = "final.png"
DECISIONS = {"W": "W", "L": "L", "O": "OTL"}  # a goalie's decision, as shown
SIDE, STACKED = "side", "stacked"
LAYOUT = SIDE  # STACKED puts the box score below the rest, in one column
BOX_WIDTH = 860  # the box score's column (SIDE), right of the WIDTH-wide main one
BOXSCORE = "Boxscore"
INVITE_GAP = 36  # at least this between the last goal and the invite (SIDE)
TOP = 3
PHOTO = 104
STAR_SIZE = 32
STAT_SIZE = 26
STARS = {1: "★★★", 2: "★★", 3: "★"}
UNDERDOG_RED = (240, 40, 40, 255)
UNDERDOG_EDGE = (25, 20, 20, 255)  # so the red reads on a red team's gradient too
PHOTO_BACKDROP = (236, 238, 242, 255)  # the disc behind a cut-out headshot
UNDERDOG_SIZE = 40
CATEGORIES = (("sog", "Shots on goal"), ("blockedShots", "Blocked shots"))


@dataclass(frozen=True)
class StarRow:
    star: int
    name: str
    team: str
    stat: str  # "2 G, 0 A" or ".935 SV%"
    photo: bytes | None = None  # the headshot, as fetched
    logo: Path | None = None  # shown instead when there is no photo


@dataclass(frozen=True)
class FinalCard:
    """Everything the card shows."""

    score: ScoreCard  # header, status ("Final/OT") and the shootout's columns
    winner: str | None
    stars: tuple[StarRow, ...]
    goalies: tuple[tuple[str, str, str, str, str, str], ...]  # team, name, saves, SV%, GA, dec
    leaders: tuple[Group, ...]  # title, away rows, home rows
    underdog: str = ""  # "UNDERDOG WIN · CAR +165", or ""
    invite: Invite = NO_INVITE  # the server's name and invite, at the boxscore's bottom

    @property
    def status(self) -> str:
        return f"{self.winner} WIN · {self.score.status}" if self.winner else self.score.status


def star_stat(s: Star) -> str:
    if s.position == "G":
        return f"{format_pct(s.save_pct)} SV%"
    return f"{s.goals} G, {s.assists} A"


def goalie_row(g: GoalieLine) -> tuple[str, str, str, str, str, str]:
    return (
        g.team,
        g.name,
        f"{g.saves}/{g.shots_against}",
        format_pct(g.save_pct),
        str(g.goals_against),
        DECISIONS.get(g.decision or "", ""),
    )


def _stat_value(key: str, player: dict[str, Any]) -> tuple[int, str]:
    """A boxscore count as (sort key, shown text)."""
    raw = player.get(key)
    value = raw if isinstance(raw, int) and not isinstance(raw, bool) else 0
    return value, str(value)


def skater_leaders(boxscore: Mapping[str, Any], teams: tuple[str, str]) -> tuple[Group, ...]:
    """Each team's top TOP skaters (forwards and defence) by shots on goal
    and blocked shots; a skater with none of a stat isn't listed
    for it. `teams` is (away, home)."""
    stats = boxscore.get("playerByGameStats")
    stats = stats if isinstance(stats, dict) else {}
    per_team: list[list[dict[str, Any]]] = []
    for side in ("awayTeam", "homeTeam"):
        block = stats.get(side)
        block = block if isinstance(block, dict) else {}
        players = [
            p
            for group in ("forwards", "defense")
            for p in (block.get(group) or ())
            if isinstance(p, dict)
        ]
        per_team.append(players)
    groups: list[Group] = []
    for key, title in CATEGORIES:
        columns = []
        for players in per_team:
            ranked = sorted(
                ((_stat_value(key, p), _player_name(p)) for p in players),
                key=lambda r: (-r[0][0], r[1]),
            )
            columns.append(tuple((name, text) for (value, text), name in ranked[:TOP] if value))
        groups.append((title, columns[0], columns[1]))
    del teams  # the columns are in (away, home) order already
    return tuple(groups)


def _player_name(p: Mapping[str, Any]) -> str:
    name = p.get("name")
    return str(name.get("default", "")) if isinstance(name, dict) else ""


def winner_of(pbp: PlayByPlay) -> str | None:
    if pbp.away.score == pbp.home.score:
        return None
    return pbp.away.abbrev if pbp.away.score > pbp.home.score else pbp.home.abbrev


def final_card(
    pbp: PlayByPlay,
    stars: Sequence[Star],
    goalies: Sequence[GoalieLine],
    boxscore: Mapping[str, Any],
    photos: Mapping[int, bytes] | None = None,
    underdog: str = "",
    logos: Path | None = None,
    invite: Invite = NO_INVITE,
) -> FinalCard:
    """The card for a final game. `photos` maps a star's player id to its
    headshot's bytes (a star without one shows the team logo)."""
    photos = photos or {}
    teams = (pbp.away.abbrev, pbp.home.abbrev)
    return FinalCard(
        score=score_card(pbp, logos),
        winner=winner_of(pbp),
        stars=tuple(
            StarRow(
                star=s.star,
                name=s.name,
                team=s.team,
                stat=star_stat(s),
                photo=photos.get(s.player_id) if s.player_id is not None else None,
                logo=logos / f"{s.team}.png" if logos is not None else None,
            )
            for s in stars
        ),
        goalies=tuple(goalie_row(g) for g in goalies if g.played),
        leaders=skater_leaders(boxscore, teams),
        underdog=underdog,
        invite=invite,
    )


def missing(
    pbp: PlayByPlay,
    stars: Sequence[Star],
    goalies: Sequence[GoalieLine],
    boxscore: Mapping[str, Any],
    photos: Mapping[int, bytes],
) -> tuple[str, ...]:
    """What the NHL hasn't published yet for a complete card (empty: post
    it): the final state, the three stars and their photos, every goal's
    scorer, the goalies' decisions, and boxscore goals adding up to the score
    (a shootout's deciding goal isn't a player's)."""
    gaps: list[str] = []
    if pbp.state not in FINAL_STATES:
        gaps.append("final state")
    if len(stars) < len(STARS):
        gaps.append("three stars")
    elif any(s.player_id is None or s.player_id not in photos for s in stars):
        gaps.append("star photos")
    goals = [g for g in tracked(pbp) if isinstance(g, Goal)]
    if len(goals) != _regulation_goals(pbp, pbp.away.abbrev) + _regulation_goals(
        pbp, pbp.home.abbrev
    ) or any(not g.scorer for g in goals):
        gaps.append("goal scorers")
    decisions = {g.decision for g in goalies if g.played}
    if winner_of(pbp) is not None and not ({"W"} <= decisions and decisions & {"L", "O"}):
        gaps.append("goalie decisions")
    for side, abbrev in (("awayTeam", pbp.away.abbrev), ("homeTeam", pbp.home.abbrev)):
        if _boxscore_goals(boxscore, side) != _regulation_goals(pbp, abbrev):
            gaps.append("boxscore goals")
            break
    return tuple(gaps)


def _regulation_goals(pbp: PlayByPlay, abbrev: str) -> int:
    """A team's goals by its players: its score, less a shootout win's goal."""
    score = pbp.away.score if abbrev == pbp.away.abbrev else pbp.home.score
    shootout = any(p.period_type == "SO" for p in pbp.plays)
    return score - (1 if shootout and winner_of(pbp) == abbrev else 0)


def _boxscore_goals(boxscore: Mapping[str, Any], side: str) -> int:
    stats = boxscore.get("playerByGameStats")
    block = stats.get(side) if isinstance(stats, dict) else None
    if not isinstance(block, dict):
        return -1
    total = 0
    for group in ("forwards", "defense"):
        for p in block.get(group) or ():
            goals = p.get("goals") if isinstance(p, dict) else None
            total += goals if isinstance(goals, int) and not isinstance(goals, bool) else 0
    return total


def alt_text(card: FinalCard) -> str:
    parts = [f"{card.status}: {card.score.scoreline}"]
    if card.stars:
        parts.append("three stars " + ", ".join(f"{s.name} ({s.team})" for s in card.stars))
    if card.underdog:
        parts.append(card.underdog)
    return "; ".join(parts)[:1024]


# ---- drawing ----------------------------------------------------------------------


def _team(card: FinalCard, abbrev: str) -> TeamLogo:
    """A team of the game by its logo (its abbreviation if it has none)."""
    return TeamLogo(abbrev, _logos(card).get(abbrev))


def _status(
    draw: ImageDraw.ImageDraw,
    layer: Image.Image,
    card: FinalCard,
    y: float,
    width: int = WIDTH,
) -> float:
    """'[CAR] WIN · Final' (the winner by its logo), then the shots line."""
    room = width - 2 * PAD_X
    title: list[Part] = [card.score.status]
    if card.winner:
        title = [_team(card, card.winner), f"  WIN · {card.score.status}"]
    y += centred_rich(draw, layer, width / 2, y, title, room, STATUS_SIZE, BOLD) * 1.5
    shots = shots_line(card.score.away, card.score.home)
    return y + centred_rich(draw, layer, width / 2, y, shots, room, SHOTS_SIZE, fill=MUTED) * 1.45


def _photo(star: StarRow) -> Image.Image | None:
    if star.photo:
        try:
            with Image.open(io.BytesIO(star.photo)) as source:
                return circle_crop(source, PHOTO, PHOTO_BACKDROP)
        except OSError:  # not an image after all: the logo instead
            return open_rgba(star.logo, PHOTO)
    return open_rgba(star.logo, PHOTO)


def _stars(draw: ImageDraw.ImageDraw, layer: Image.Image, card: FinalCard, y: float) -> float:
    y = heading(draw, y, "Three stars")
    if not card.stars:
        draw.text((PAD_X, y), "Not announced", font=font(FONT, STAT_SIZE), fill=MUTED)
        return y + STAT_SIZE * 1.3
    text_x = PAD_X + PHOTO + 28
    width = WIDTH - PAD_X - text_x
    marks = max(font(BOLD, STAR_SIZE).getlength(STARS[n]) for n in STARS) + 18
    names: list[list[Part]] = [[s.name, "   ", TeamLogo(s.team, s.logo)] for s in card.stars]
    size = largest_size(
        STAR_SIZE, lambda s: all(rich_width(n, BOLD, s) <= width - marks for n in names)
    )
    for star, name in zip(card.stars, names, strict=True):
        photo = _photo(star)
        if photo is not None:
            layer.alpha_composite(photo, (PAD_X, int(y)))
        top = y + (PHOTO - size * 1.25 - STAT_SIZE) / 2
        draw.text((text_x, top), STARS.get(star.star, "★"), font=font(BOLD, size), fill=INK)
        draw_rich(draw, layer, (text_x + marks, top), name, size, BOLD)  # name, team logo
        stat = clip(star.stat, FONT, STAT_SIZE, width - marks)
        draw.text((text_x + marks, top + size * 1.25), stat, font=font(FONT, STAT_SIZE), fill=MUTED)
        y += PHOTO + 18
    return y


def _goalies(draw: ImageDraw.ImageDraw, layer: Image.Image, card: FinalCard, y: float) -> float:
    """Each goalie's row led by his team's logo."""
    y = heading(draw, y, "Goalies")
    if not card.goalies:
        draw.text((PAD_X, y), "Unavailable", font=font(FONT, STAT_SIZE), fill=MUTED)
        return y + STAT_SIZE * 1.3
    rows = [("Goalie", "Saves", "SV%", "GA", ""), *(g[1:] for g in card.goalies)]
    logos = [_logos(card).get(g[0]) for g in card.goalies]
    width = WIDTH - 2 * PAD_X
    return table(draw, PAD_X, y, width, rows, TABLE_SIZE, layer=layer, row_logos=logos)


def _leaders(draw: ImageDraw.ImageDraw, layer: Image.Image, card: FinalCard, y: float) -> float:
    y = heading(draw, y, "Leaders")
    away, home = card.score.away, card.score.home
    return team_columns(
        draw, y, (away.abbrev, home.abbrev), card.leaders, layer=layer, logos=(away.logo, home.logo)
    )


def _logos(card: FinalCard) -> dict[str, Path | None]:
    away, home = card.score.away, card.score.home
    return {away.abbrev: away.logo, home.abbrev: home.logo}


def _boxscore(
    draw: ImageDraw.ImageDraw,
    layer: Image.Image,
    card: FinalCard,
    y: float,
    width: int = WIDTH,
) -> float:
    """Every goal, scorer and assists, each team shown by its logo."""
    return goals_section(
        draw,
        card.score.goals,
        y,
        BOXSCORE,
        "No goals",
        width=width - 2 * PAD_X,
        layer=layer,
        logos=_logos(card),
    )


def _main(card: FinalCard) -> list[Section]:
    """The content beside (or above) the box score."""
    sections: list[Section] = [
        lambda draw, layer, y: _stars(draw, layer, card, y),
        lambda draw, layer, y: _goalies(draw, layer, card, y),
        lambda draw, layer, y: _leaders(draw, layer, card, y),
    ]
    if card.score.shootout:
        shootout = card.score.shootout
        sections.append(lambda draw, layer, y: shootout_section(draw, layer, shootout, y))
    return sections


def _underdog_parts(card: FinalCard) -> list[Part]:
    """'UNDERDOG WIN · [CAR] +165': the winner by its logo."""
    text, winner = card.underdog, card.winner
    if not winner or f" {winner} " not in text:
        return [text]
    before, after = text.split(f" {winner} ", 1)
    return [f"{before} ", _team(card, winner), f" {after}"]


def _banner(card: FinalCard, width: int) -> Section:
    def banner(draw: ImageDraw.ImageDraw, layer: Image.Image, y: float) -> float:
        return ruled_caption(
            draw,
            y,
            _underdog_parts(card),
            UNDERDOG_SIZE,
            UNDERDOG_RED,
            outline=UNDERDOG_EDGE,
            image_width=width,
            layer=layer,
        )

    return banner


def _canvas(card: FinalCard) -> int:
    """A height the content can't exceed (cropped afterwards)."""
    shooters = max((len(c.shots) for c in card.score.shootout), default=0)
    return 2600 + 120 * len(card.score.goals) + 60 * shooters


def render(card: FinalCard, layout: str | None = None) -> bytes:
    """The card as PNG bytes, in `layout` (default LAYOUT): SIDE puts the box
    score in a column right of the stars, goalies and leaders, under the score
    and status centred across both; STACKED puts it below them."""
    if (layout or LAYOUT) == STACKED:
        return _render_stacked(card)
    return _render_side(card)


def _render_stacked(card: FinalCard) -> bytes:
    sections: list[Section] = [
        lambda draw, layer, y: header(draw, layer, card.score, y),
        lambda draw, layer, y: _status(draw, layer, card, y),
        *_main(card),
        lambda draw, layer, y: _boxscore(draw, layer, card, y),
    ]
    return compose(
        sections,
        card.score.home.color,
        card.score.away.color,
        _canvas(card),
        footer=_banner(card, WIDTH) if card.underdog else None,
        invite=card.invite,
    )


def _render_side(card: FinalCard) -> bytes:
    """Three blocks: the header and status across the full width; below a
    separator, the main column (WIDTH) and the box score (BOX_WIDTH) side by
    side, a rule between them; the underdog line across the bottom."""
    full = WIDTH + BOX_WIDTH
    canvas = _canvas(card)
    top, top_y, top_rules = stack(
        [
            lambda draw, layer, y: header(draw, layer, card.score, y, full),
            lambda draw, layer, y: _status(draw, layer, card, y, full),
        ],
        full,
        600,
    )
    body_y = top_y + 2 * SEP_SPACE  # under a full-width separator
    main, main_y, main_rules = stack(_main(card), WIDTH, canvas, 0)
    box, box_y, _ = stack(
        [lambda draw, layer, y: _boxscore(draw, layer, card, y, BOX_WIDTH)], BOX_WIDTH, canvas, 0
    )
    body_h = max(main_y, box_y)
    invite: tuple[Image.Image, float] | None = None
    if card.invite:  # at the foot of the boxscore's column, level with the body's bottom
        block, block_h, _ = stack(
            [lambda draw, _layer, y: invite_block(draw, card.invite, y, BOX_WIDTH)],
            BOX_WIDTH,
            INVITE_ROOM,
            0,
        )
        body_h = max(main_y, box_y + INVITE_GAP + block_h)
        invite = (block.crop((0, 0, BOX_WIDTH, int(block_h) + 1)), body_h - block_h)
    bottom = body_y + body_h
    banner: tuple[Image.Image, float, float] | None = None
    if card.underdog:
        layer, banner_h, _ = stack([_banner(card, full)], full, 200, 0)
        banner = (layer, bottom + 2 * SEP_SPACE, banner_h)
        bottom = banner[1] + banner_h
    height = int(bottom) + PAD_Y
    image = paint((full, height), card.score.home.color, card.score.away.color)
    image.alpha_composite(top.crop((0, 0, full, int(top_y) + 1)))
    image.alpha_composite(main.crop((0, 0, WIDTH, int(main_y) + 1)), (0, int(body_y)))
    image.alpha_composite(box.crop((0, 0, BOX_WIDTH, int(box_y) + 1)), (WIDTH, int(body_y)))
    if invite is not None:
        image.alpha_composite(invite[0], (WIDTH, int(body_y + invite[1])))
    if banner is not None:
        layer, at, banner_h = banner
        image.alpha_composite(layer.crop((0, 0, full, int(banner_h) + 1)), (0, int(at)))
    split = top_y + SEP_SPACE
    lines = [(SEP_INSET, y, full - SEP_INSET, y) for y in [*top_rules, split]]
    lines += [(SEP_INSET, body_y + y, WIDTH - SEP_INSET, body_y + y) for y in main_rules]
    lines.append((WIDTH, body_y, WIDTH, body_y + body_h))  # between the columns
    rules(image, lines)
    return png_bytes(image)
