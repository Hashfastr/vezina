"""/linkban: moderators list, add and remove banned links
(vezina.moderation.linkbans). A removed link is allowed: VirusTotal doesn't
ban it again until `/linkban add`; `/linkban list allowed:True` lists them.

The bot's one `LinkBans` is `Vezina.link_bans`, opened and loaded before any
cog (so no cog depends on this one loading first); other cogs reach it
through `link_bans(bot)`. At cog_load the links `link_scans` holds as
malicious are banned too (`ban_flagged_scans`). Replies are ephemeral, links are
defanged in code spans, and every change goes to #mod-log.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from vezina.moderation.linkbans import (
    Allow,
    Ban,
    LinkBans,
    ban_flagged_scans,
    normalise_target,
    site_url,
)
from vezina.modlog import record
from vezina.permissions import MODERATOR, moderator_only
from vezina.services.defang import defang_url
from vezina.services.text import MESSAGE_MAX, clip

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
COG_NAME = "LinkBans"
PAGE_SIZE = 20
SHOWN_LINK_MAX = 300  # characters of a link shown in a reply (one holds 2000)
TITLE_MAX = 100  # characters kept for a /linkban list page's title


def code(target: str) -> str:
    """`target` defanged in a code span (nothing clickable), cut to fit a reply."""
    return "`" + clip(defang_url(target).replace("`", "%60"), SHOWN_LINK_MAX) + "`"


def ban_line(ban: Ban) -> str:
    where = " (whole site)" if ban.host_wide else ""
    by = f" by <@{ban.banned_by}>" if ban.banned_by else ""
    return f"{code(ban.target)}{where} · {ban.origin}{by} · {ban.banned_at[:10]}"


def allow_line(allow: Allow) -> str:
    where = " (whole site)" if allow.host_wide else ""
    by = f" by <@{allow.allowed_by}>" if allow.allowed_by else ""
    return f"{code(allow.target)}{where} · unbanned{by} · {allow.allowed_at[:10]}"


def pages(lines: list[str], limit: int = MESSAGE_MAX - TITLE_MAX) -> list[list[str]]:
    """`lines` in pages of at most PAGE_SIZE lines and `limit` characters
    (joined by newlines), so every line is on a page."""
    paged: list[list[str]] = [[]]
    size = -1  # no newline before a page's first line
    for line in lines:
        line = clip(line, limit)
        if paged[-1] and (len(paged[-1]) >= PAGE_SIZE or size + 1 + len(line) > limit):
            paged.append([])
            size = -1
        paged[-1].append(line)
        size += 1 + len(line)
    return paged


def link_bans(bot: Any) -> LinkBans | None:
    """The bot's banned links (`Vezina.link_bans`); None on a bot without them."""
    return getattr(bot, "link_bans", None)


class LinkBansCog(commands.Cog, name=COG_NAME):
    group = app_commands.Group(
        name="linkban",
        description="Links auto-moderation quarantines on sight",
        guild_only=True,
        default_permissions=MODERATOR,
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        # Vezina.setup_hook opened and loaded them; a bot built without
        # setup_hook (a test's) gets them here, loaded at cog_load
        self.loads_bans = link_bans(bot) is None
        if self.loads_bans:
            bot.link_bans = LinkBans(skip_domains=bot.config.virustotal.skip_domains)
        self.bans = bot.link_bans

    async def cog_load(self) -> None:
        if self.loads_bans:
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

    @group.command(name="list", description="Banned links (or unbanned ones), newest first")
    @app_commands.describe(
        page=f"Page (up to {PAGE_SIZE} links each)",
        allowed="List the links unbanned with /linkban remove instead",
    )
    @moderator_only()
    async def list_bans(
        self,
        interaction: discord.Interaction,
        page: app_commands.Range[int, 1] = 1,
        allowed: bool = False,
    ) -> None:
        lines = (
            list(map(allow_line, self.bans.list_allowed()))
            if allowed
            else list(map(ban_line, self.bans.list()))
        )
        what = "Unbanned links" if allowed else "Banned links"
        if not lines:
            await interaction.response.send_message(f"No {what.lower()}.", ephemeral=True)
            return
        paged = pages(lines)
        page = min(page, len(paged))
        title = f"**{what} ({len(lines)})** · page {page}/{len(paged)}"
        await interaction.response.send_message(
            "\n".join([title, *paged[page - 1]]), ephemeral=True
        )

    @group.command(name="add", description="Ban a link (and its whole site, unless shared)")
    @app_commands.describe(
        url="The link, or a site (evil.com) to ban all of it",
        whole_site="Ban every link on its site too (never on shared hosting)",
    )
    @moderator_only()
    async def add(
        self, interaction: discord.Interaction, url: str, whole_site: bool = True
    ) -> None:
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
            self.bot.db,
            link or site_url(host),
            source="moderator",
            by=interaction.user.id,
            host_wide=whole_site,
        )
        if ban is None:
            await interaction.response.send_message(
                f"{code(link or host)} is already banned.", ephemeral=True
            )
            return
        if ban.host_wide:
            where = " and its whole site"
        elif self.bans.is_shared(ban.host):
            where = " (shared hosting: this link only)"
        else:
            where = " (this link only)"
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

    @group.command(name="remove", description="Unban a link, or every ban on a site, for good")
    @app_commands.describe(target="The banned link exactly, or a site (evil.com)")
    @moderator_only()
    async def remove(self, interaction: discord.Interaction, target: str) -> None:
        link, host = normalise_target(target)
        if host is None:
            await interaction.response.send_message("That isn't a link.", ephemeral=True)
            return
        removed = await self.bans.remove(self.bot.db, target, by=interaction.user.id)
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
        if link is None and self.bans.is_shared(host):
            allowed = (
                "VirusTotal won't ban those links again, but other links on this shared "
                "hosting are still checked"
            )
        else:
            allowed = "VirusTotal won't check or ban it again"
        await interaction.response.send_message(
            f"Unbanned {removed} link(s) on {code(what)}: {allowed} "
            "(`/linkban add` bans it again).",
            ephemeral=True,
        )


async def setup(bot: Vezina) -> None:
    await bot.add_cog(LinkBansCog(bot))
