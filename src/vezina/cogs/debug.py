"""/debug: testing aids for moderators, registered only with `[bot] debug = true`
(setup adds no cog otherwise, so the commands don't exist at all).

/debug wipe-user deletes everything the database holds about one user
(vezina.privacy.wipe_user) and, if they're in the server, sends them back to
the start of onboarding, so a moderator can go through it as a new member
(e.g. with an alt account). Discord-side state backed by those rows is undone
first, best-effort, with failures listed in the reply: team moderator seats
(Team Moderator role and team-category overwrites, teammods.seats.revoke_exiled),
team and /skrum mute overwrites, and a quarantine's timeout (cleared once its
row is gone, so it isn't taken for a moderator's by-hand removal). Then every
role the bot manages comes off and Unverified goes on (as on join). The
in-memory copies of those rows follow: their queued VirusTotal checks are
dropped first (`Moderation.drop_link_checks`, so none is written back after),
the exile list's cache and the link bans' are refreshed after. Logged to
#mod-log; the moderation journal file gets a new line and is never rewritten.

/debug give-points adds points to a member's cash (a negative amount takes
them away, never below 0: vezina.stocks.store adjust_cash), to test betting
and the stocks game; logged to #mod-log.

/debug settle-example (vezina-vx5, vezina-8jl) settles the open legs on the
example games betting has with debug on (vezina.parlays.example: never graded
from the NHL): all of them (`game`'s default) or the one picked, each with the
final score given and its player bets all won, all lost or each at random
(`props`), graded by vezina.parlays.settlement as any game's; the bets then
settle as usual (cogs.parlays grade_legs: payouts, public slips, DMs). It
needs [parlays] enabled (else it says betting is off) and is logged to
#mod-log.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

import discord
from discord import app_commands
from discord.ext import commands

from vezina.cogs.moderation import COG_NAME as MODERATION_COG
from vezina.cogs.skrum import set_channel_muted
from vezina.cogs.team_actions import set_muted
from vezina.config import RolesConfig
from vezina.exile import store as exile_store
from vezina.exile.locks import exile_lock
from vezina.moderation import quarantine
from vezina.modlog import record
from vezina.nhl.teams import BY_ABBREV, TEAMS
from vezina.onboarding import store as profiles
from vezina.onboarding.flow import gender_role_names
from vezina.onboarding.gate import send_to_onboarding
from vezina.parlays import example, settlement
from vezina.parlays import store as parlays_store
from vezina.parlays.rules import GRADES
from vezina.parlays.settlement import Verdict
from vezina.parlays.store import PlacedLeg
from vezina.permissions import MODERATOR, moderator_only
from vezina.privacy import wipe_user
from vezina.services.cogs import loaded_cog
from vezina.skrum import store as skrum_store
from vezina.stocks import store as stocks
from vezina.teammods import store as teammods_store
from vezina.teammods.channels import overwrite_target
from vezina.teammods.seats import revoke_exiled

if TYPE_CHECKING:
    from vezina.bot import Vezina
    from vezina.cogs.moderation import Moderation
    from vezina.cogs.parlays import Parlays

REASON = "Vezina /debug wipe-user"
MAX_POINTS = 1_000_000_000  # /debug give-points' amount, either way
MAX_SCORE = 20  # /debug settle-example's scores
# /debug settle-example's `props`: its player bets all won, all lost, or each at random
PropsHit = Literal["all", "none", "random"]
BETTING_OFF = "Betting is off ([parlays] enabled = false): there are no example games."
NOTHING_OPEN = "No open legs on the example games: place a bet on one with `/bet` first."
ALL_GAMES = "all"  # /debug settle-example's `game`: every example game
GAME_CHOICES = [
    app_commands.Choice(name="All example games", value=ALL_GAMES),
    *(app_commands.Choice(name=g.title, value=str(g.game_id)) for g in example.EXAMPLE_GAMES),
]


def managed_roles(roles: RolesConfig) -> set[str]:
    """The roles the bot or the moderators hand out (Unverified aside; gender
    and Women in Hockey by hand): a wiped member loses them all, as a new
    member holds none."""
    return {
        roles.minor,
        *gender_role_names(roles),
        roles.women_in_hockey,
        roles.news,
        roles.swear_jar,
        roles.team_moderator,
        roles.exiled,
        *(t.name for t in TEAMS),
    }


def failed(what: str, exc: discord.HTTPException) -> str:
    return f"{what}: {exc.text or exc}"


async def undo_discord_state(bot: Any, guild: Any, user_id: int) -> list[str]:
    """Lift what the user's team moderator seats and mutes hold in Discord,
    before their rows go. Returns what failed."""
    failures: list[str] = []
    if any(m.user_id == user_id for m in await teammods_store.all_team_mods(bot.db)):
        try:  # logs failures per team itself
            await revoke_exiled(bot, guild, user_id)
        except discord.HTTPException as exc:
            failures.append(failed("team moderator role", exc))
    team_mutes = [m for m in await teammods_store.all_mutes(bot.db) if m.user_id == user_id]
    channel_mutes = [c for c, u, _ in await skrum_store.all_mutes(bot.db) if u == user_id]
    if not team_mutes and not channel_mutes:
        return failures
    target = await overwrite_target(bot, guild, user_id)
    if target is None:
        return failures
    for mute in team_mutes:
        if (team := BY_ABBREV.get(mute.team)) is not None:
            try:
                await set_muted(guild, team, target, muted=False)
            except discord.HTTPException as exc:
                failures.append(failed(f"{team.name} mute", exc))
    for channel_id in channel_mutes:
        if (channel := guild.get_channel(channel_id)) is not None:
            try:
                await set_channel_muted(channel, target, muted=False)
            except discord.HTTPException as exc:
                failures.append(failed(f"/skrum mute in <#{channel_id}>", exc))
    return failures


async def reset_to_onboarding(bot: Any, member: discord.Member, quarantined: bool) -> list[str]:
    """Put a wiped member back at the start of onboarding: their timeout ends
    if they were quarantined, every managed role comes off and Unverified goes
    on. Returns what failed."""
    failures: list[str] = []
    if quarantined and member.is_timed_out():
        try:
            await member.timeout(None, reason=REASON)
        except discord.HTTPException as exc:
            failures.append(failed("quarantine timeout", exc))
    await profiles.ensure_profile(bot.db, member.id)  # as on join (onboarding.gate.admit)
    managed = managed_roles(bot.config.roles)
    strip = [r for r in member.roles if r.name in managed]
    if not await send_to_onboarding(bot, member, also_remove=strip):
        failures.append("roles: couldn't be changed (see the bot's log)")
    return failures


def wiped_lines(changed: dict[str, int]) -> list[str]:
    if not changed:
        return ["The database held nothing about them."]
    return ["Rows deleted or cleared:", *(f"- {t}: {n}" for t, n in sorted(changed.items()))]


def prop_hit(props: PropsHit, rng: random.Random) -> bool:
    """Whether one player bet wins, as /debug settle-example's `props` says."""
    if props == "random":
        return rng.random() < 0.5
    return props == "all"


def example_verdicts(
    game: example.ExampleGame,
    legs: list[PlacedLeg],
    away_goals: int,
    home_goals: int,
    props: PropsHit,
    now: datetime,
    void_after: timedelta,
    rng: random.Random,
) -> list[tuple[PlacedLeg, Verdict]]:
    """Each leg's verdict (settlement.leg_verdict) on the example game's
    final result with this score; a player bet's on stats making it win or
    lose (`props`, example.prop_stats)."""
    result = example.final_result(game, away_goals, home_goals)
    verdicts = []
    for placed in legs:
        selection = placed.leg.selection
        stats = example.prop_stats(selection, prop_hit(props, rng)) if selection.is_prop else None
        verdict = settlement.leg_verdict(placed.leg, result, now, void_after, stats)
        if verdict is not None:
            verdicts.append((placed, verdict))
    return verdicts


def grade_counts(verdicts: list[tuple[PlacedLeg, Verdict]]) -> str:
    """ "2 won, 1 lost": how many legs got each grade."""
    counts = [(g, sum(1 for _, (grade, _) in verdicts if grade == g)) for g in GRADES]
    return ", ".join(f"{n} {g}" for g, n in counts if n)


class Debug(commands.Cog):
    group = app_commands.Group(
        name="debug",
        description="Testing aids (debug mode only)",
        guild_only=True,
        default_permissions=MODERATOR,
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    @group.command(
        name="wipe-user",
        description="Delete all the bot stores about a user and send them back to onboarding",
    )
    @app_commands.describe(user="Member, or paste a user ID")
    @moderator_only()
    async def wipe_user(self, interaction: discord.Interaction, user: discord.User) -> None:
        guild = interaction.guild
        assert guild is not None
        if user.bot:
            await interaction.response.send_message("Bots have no data to wipe.", ephemeral=True)
            return
        # role and overwrite edits can outlast Discord's 3 s deadline
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with exile_lock(user.id):  # no exile or release in between
            failures = await undo_discord_state(self.bot, guild, user.id)
            quarantined = await quarantine.is_quarantined(self.bot.db, user.id)
            moderation: Moderation | None = loaded_cog(self.bot, MODERATION_COG)
            if moderation is not None:
                # their posts stay up unchecked, as the wipe drops their deferred ones
                await moderation.drop_link_checks(user.id)
            changed = await wipe_user(self.bot.db, user.id)
            await exile_store.remove(self.bot.db, user.id)  # its cache (the row is gone)
            await self.bot.link_bans.load(self.bot.db)  # banned_by/allowed_by cleared
            member = guild.get_member(user.id)
            if member is not None:
                failures += await reset_to_onboarding(self.bot, member, quarantined)
        where = "sent back to onboarding" if member is not None else "not in the server"
        record(
            self.bot,
            "debug_wipe",
            f"🧹 {interaction.user.mention} wiped {user.mention} `{user}` from the "
            f"database ({where}) with /debug wipe-user",
            user_id=user.id,
            by=interaction.user.id,
            tables=changed,
        )
        lines = [f"Wiped {user.mention}: {where}.", *wiped_lines(changed)]
        if failures:
            lines += ["Couldn't undo in Discord:", *(f"- {f}" for f in failures)]
        await interaction.followup.send("\n".join(lines), ephemeral=True)

    @group.command(
        name="give-points",
        description="Add points to a member's cash (negative takes away, never below 0)",
    )
    @app_commands.describe(member="Who gets them", amount="Points to add; negative takes away")
    @moderator_only()
    async def give_points(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        amount: app_commands.Range[int, -MAX_POINTS, MAX_POINTS],
    ) -> None:
        if member.bot:
            await interaction.response.send_message("Bots have no cash.", ephemeral=True)
            return
        change, cash = await stocks.adjust_cash(self.bot.db, member.id, amount)
        record(
            self.bot,
            "debug_give_points",
            f"💰 {interaction.user.mention} changed {member.mention} `{member}`'s cash by "
            f"{change:+} points (now {cash}) with /debug give-points",
            user_id=member.id,
            by=interaction.user.id,
            amount=amount,
            change=change,
            cash=cash,
        )
        await interaction.response.send_message(
            f"{member.mention}'s cash: {change:+} points, now {cash}.", ephemeral=True
        )

    @group.command(
        name="settle-example",
        description="Settle the open bets on the example games with this score",
    )
    @app_commands.describe(
        away_score="The away team's goals",
        home_score="The home team's goals",
        props="Player bets: all win, none win, or each at random (default)",
        game="The example game to settle (default: all of them, each with this score)",
    )
    @app_commands.choices(game=GAME_CHOICES)
    @moderator_only()
    async def settle_example(
        self,
        interaction: discord.Interaction,
        away_score: app_commands.Range[int, 0, MAX_SCORE],
        home_score: app_commands.Range[int, 0, MAX_SCORE],
        props: PropsHit = "random",
        game: str = ALL_GAMES,
    ) -> None:
        betting: Parlays | None = loaded_cog(self.bot, "Parlays")
        if betting is None:
            await interaction.response.send_message(BETTING_OFF, ephemeral=True)
            return
        games = example.EXAMPLE_GAMES if game == ALL_GAMES else (example.example_game(int(game)),)
        # slips are edited, outcomes posted and DMs sent as the bets settle
        await interaction.response.defer(ephemeral=True, thinking=True)
        now = datetime.now(UTC)
        verdicts: list[tuple[PlacedLeg, Verdict]] = []
        bets: list[int] = []
        scores: list[str] = []
        async with betting.settle_lock:  # not beside a settlement pass or /bet-void
            for settled in games:
                legs = await parlays_store.pending_legs(self.bot.db, settled.game_id)
                found = example_verdicts(
                    settled,
                    legs,
                    away_score,
                    home_score,
                    props,
                    now,
                    betting.void_after(),
                    random.Random(),
                )
                bets += await betting.grade_legs(settled.game_id, found, now)
                if found:
                    verdicts += found
                    scores.append(f"{settled.away} {away_score} @ {settled.home} {home_score}")
        if not verdicts:
            await interaction.followup.send(NOTHING_OPEN, ephemeral=True)
            return
        bets = list(dict.fromkeys(bets))  # a parlay across example games once
        score = ", ".join(scores)
        grades = grade_counts(verdicts)
        record(
            self.bot,
            "debug_settle_example",
            f"🧪 {interaction.user.mention} settled the example games ({score}, player "
            f"bets: {props}) with /debug settle-example: {grades}",
            by=interaction.user.id,
            away_score=away_score,
            home_score=home_score,
            props=props,
            game_ids=[g.game_id for g in games],
            legs=len(verdicts),
            parlay_ids=bets,
        )
        ids = ", ".join(f"#{n}" for n in bets)
        await interaction.followup.send(
            f"Final: {score}. {len(verdicts)} legs graded ({grades}) on bets {ids}.",
            ephemeral=True,
        )


async def setup(bot: Vezina) -> None:
    if bot.config.bot.debug:
        await bot.add_cog(Debug(bot))
