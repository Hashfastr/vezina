"""/linkban: moderators list, add and remove banned links
(vezina.moderation.linkbans).

The cog owns the bot's one `LinkBans` (`bans`), loaded at cog_load, when
the links `link_scans` holds as malicious are banned too (`ban_flagged_scans`);
other cogs reach it through `link_bans(bot)`. Replies are ephemeral, links are
defanged in code spans, and every change goes to #mod-log.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from vezina.moderation.linkbans import Ban, LinkBans, ban_flagged_scans, normalise_target
from vezina.modlog import record
from vezina.permissions import MODERATOR, moderator_only
from vezina.services.defang import defang_url
from vezina.services.text import join_lines

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
COG_NAME = "LinkBans"
PAGE_SIZE = 20


def code(target: str) -> str:
    """`target` defanged in a code span (nothing clickable)."""
    return "`" + defang_url(target).replace("`", "%60") + "`"


def ban_line(ban: Ban) -> str:
    where = " (whole site)" if ban.host_wide else ""
    by = f" by <@{ban.banned_by}>" if ban.banned_by else ""
    return f"{code(ban.target)}{where} · {ban.origin}{by} · {ban.banned_at[:10]}"


def link_bans(bot: Any) -> LinkBans | None:
    """The bot's banned links (None without the LinkBans cog)."""
    cog = bot.get_cog(COG_NAME)
    return cog.bans if isinstance(cog, LinkBansCog) else None


class LinkBansCog(commands.Cog, name=COG_NAME):
    group = app_commands.Group(
        name="linkban",
        description="Links auto-moderation quarantines on sight",
        guild_only=True,
        default_permissions=MODERATOR,
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.bans = LinkBans(skip_domains=bot.config.virustotal.skip_domains)

    async def cog_load(self) -> None:
        await self.bans.load(self.bot.db)
        virustotal = self.bot.config.virustotal
        try:
            await ban_flagged_scans(
                self.bot.db,
                self.bans,
                threshold=virustotal.threshold,
                min_malicious=virustotal.min_malicious,
            )
        except Exception:
            log.exception("banning the links VirusTotal flagged before failed")

    @group.command(name="list", description="Banned links, newest first")
    @app_commands.describe(page=f"Page ({PAGE_SIZE} links each)")
    @moderator_only()
    async def list_bans(
        self, interaction: discord.Interaction, page: app_commands.Range[int, 1] = 1
    ) -> None:
        bans = self.bans.list()
        if not bans:
            await interaction.response.send_message("No banned links.", ephemeral=True)
            return
        pages = -(-len(bans) // PAGE_SIZE)
        page = min(page, pages)
        shown = bans[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
        title = f"**Banned links ({len(bans)})** · page {page}/{pages}"
        await interaction.response.send_message(
            join_lines([title, *map(ban_line, shown)]), ephemeral=True
        )

    @group.command(name="add", description="Ban a link (and its whole site, unless shared)")
    @app_commands.describe(url="The link, or a site (evil.com) to ban all of it")
    @moderator_only()
    async def add(self, interaction: discord.Interaction, url: str) -> None:
        link, host = normalise_target(url)
        if host is None:
            await interaction.response.send_message("That isn't a link.", ephemeral=True)
            return
        if link is None and self.bans.is_shared(host):
            await interaction.response.send_message(
                f"{code(host)} is shared hosting, where anyone can publish: ban a full link "
                "on it instead.",
                ephemeral=True,
            )
            return
        ban = await self.bans.add(
            self.bot.db, link or f"https://{host}/", source="moderator", by=interaction.user.id
        )
        if ban is None:
            await interaction.response.send_message(
                f"{code(link or host)} is already banned.", ephemeral=True
            )
            return
        where = " and its whole site" if ban.host_wide else " (shared hosting: this link only)"
        record(
            self.bot,
            "linkban",
            f"⛔ {interaction.user.mention} banned the link {code(ban.url)}{where} (/linkban)",
            action="add",
            url=ban.url,
            host=ban.host,
            host_wide=ban.host_wide,
            by=interaction.user.id,
        )
        await interaction.response.send_message(f"Banned {code(ban.url)}{where}.", ephemeral=True)

    @group.command(name="remove", description="Unban a link, or every ban on a site")
    @app_commands.describe(target="The banned link exactly, or a site (evil.com)")
    @moderator_only()
    async def remove(self, interaction: discord.Interaction, target: str) -> None:
        link, host = normalise_target(target)
        if host is None:
            await interaction.response.send_message("That isn't a link.", ephemeral=True)
            return
        removed = await self.bans.remove(self.bot.db, target)
        what = link or host
        if not removed:
            note = ""
            if (ban := self.bans.find([link] if link else [], [host])) is not None:
                note = f" It falls under the ban on {code(ban.target)}: remove that instead."
            await interaction.response.send_message(
                f"{code(what)} isn't banned.{note}", ephemeral=True
            )
            return
        record(
            self.bot,
            "linkban",
            f"✅ {interaction.user.mention} unbanned {removed} link(s) on {code(what)} (/linkban)",
            action="remove",
            target=what,
            removed=removed,
            by=interaction.user.id,
        )
        await interaction.response.send_message(
            f"Unbanned {removed} link(s) on {code(what)}; VirusTotal will check it afresh.",
            ephemeral=True,
        )


async def setup(bot: Vezina) -> None:
    await bot.add_cog(LinkBansCog(bot))
