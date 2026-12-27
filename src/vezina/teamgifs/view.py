"""The #mod-approvals embeds of team GIF proposals, and /gifs' lines. Pure."""

from __future__ import annotations

from typing import Any

import discord

from vezina.games.events import DEFAULT_GIFS
from vezina.nhl.teams import Team
from vezina.services import gifs
from vezina.teamgifs import rules
from vezina.teamgifs.store import Proposal

OUTCOMES = {  # status -> (embed field label, colour)
    rules.APPROVED: ("Approved by", discord.Colour.green()),
    rules.DENIED: ("Denied by", discord.Colour.red()),
    rules.SUPERSEDED: ("Superseded by", discord.Colour.light_grey()),
}


def proposal_embed(team: Team, proposal: Proposal, current: str, filename: str) -> discord.Embed:
    """The approval embed; the downloaded file `filename` is attached to the
    same message and shown in the embed."""
    event = rules.event_label(proposal.event)
    embed = discord.Embed(title=f"GIF proposal: {team.name} · {event}", colour=team.color)
    embed.add_field(name="Proposed by", value=f"<@{proposal.proposer_id}>")
    embed.add_field(name="Current", value=gifs.label(current), inline=False)
    embed.add_field(name="Proposed", value=proposal.url, inline=False)
    embed.add_field(
        name="Moderators",
        value=f"Review the attached file `{filename}`: approving stores exactly that file, "
        "not whatever the link shows later. "
        f"React {rules.APPROVE_EMOJI} to approve or {rules.DENY_EMOJI} to deny.",
        inline=False,
    )
    embed.set_image(url=f"attachment://{filename}")  # always a GIF or PNG (convert)
    return embed.set_footer(text=f"Proposal #{proposal.id}")


def reset_embed(team: Team, proposal: Proposal, current: str) -> discord.Embed:
    """The approval embed of a team moderator's request to reset a GIF."""
    event = rules.event_label(proposal.event)
    embed = discord.Embed(title=f"GIF reset: {team.name} · {event}", colour=team.color)
    embed.add_field(name="Requested by", value=f"<@{proposal.proposer_id}>")
    embed.add_field(name="Current", value=gifs.label(current), inline=False)
    embed.add_field(
        name="Moderators",
        value=f"React {rules.APPROVE_EMOJI} to put the default GIF back or "
        f"{rules.DENY_EMOJI} to keep the current one.",
        inline=False,
    )
    return embed.set_footer(text=f"Proposal #{proposal.id}")


def outcome_embed(message: Any, status: str, by: str) -> discord.Embed:
    """The original proposal embed, recoloured and stamped with the outcome."""
    label, colour = OUTCOMES[status]
    embeds = getattr(message, "embeds", None) or []
    embed = embeds[0].copy() if embeds else discord.Embed(title="GIF proposal")
    embed.colour = colour
    return embed.add_field(name=label, value=by, inline=False)


def gif_status(approved: dict[str, str], key: str) -> str:
    """What /gifs prints for one event (stored copies by name, never their path)."""
    if key in approved:
        return gifs.label(approved[key])
    return f"(default: {gifs.label(DEFAULT_GIFS[key])})"
