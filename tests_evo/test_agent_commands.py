import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
from discord.ext import commands
import pytest
import pytest_asyncio

from activite import ActiviteCog
from players import PlayersCog
from slash_commands import SlashCommandsCog
from tests_evo.helpers import config
from utils.evo_commands import command_schemas, execute_command, prepare_command
from utils.evo_config import EvoError
from utils.evo_safety import ToolContext


NOW = datetime(2026, 12, 15, 21, 46, tzinfo=timezone.utc)
USER = 111000000000000001
BOT = 111000000000000002


def identity(uid):
    return {"id": str(uid), "username": f"U{uid}", "discriminator": "0", "avatar": None, "bot": uid == BOT}


@pytest_asyncio.fixture
async def agent(monkeypatch):
    monkeypatch.setenv("EVO_STAFF_ROLE_IDS", "201")
    monkeypatch.setenv("ACTIVITE_VALIDATED_ROLE_ID", "200")
    monkeypatch.setenv("ANNONCE_CHANNEL_ID", "301")
    monkeypatch.setenv("ORGANISATION_CHANNEL_ID", "301")
    monkeypatch.setattr(ActiviteCog, "cog_load", AsyncMock())
    async with commands.Bot(command_prefix="!", intents=discord.Intents.none(), help_command=None) as bot:
        state = bot._connection
        state.user = discord.ClientUser(state=state, data=identity(BOT))
        permissions = discord.Permissions(view_channel=True, send_messages=True, read_message_history=True)
        guild = discord.Guild(state=state, data={
            "id": "100", "name": "Evolution", "owner_id": "999", "roles": [
                {"id": "100", "name": "@everyone", "permissions": str(permissions.value)},
                {"id": "200", "name": "Membre", "permissions": "0"},
                {"id": "201", "name": "Staff", "permissions": "0"},
            ],
        })
        state._guilds[guild.id] = guild
        for uid in (USER, BOT):
            guild._members[uid] = discord.Member(state=state, guild=guild, data={
                "user": identity(uid), "flags": 0, "roles": ["200"], "joined_at": "2025-01-01T00:00:00+00:00",
            })
        for cid in (300, 301):
            guild._channels[cid] = discord.TextChannel(state=state, guild=guild, data={
                "id": str(cid), "name": f"salon-{cid}", "type": 0, "position": 0, "permission_overwrites": [],
            })
        channel = guild.get_channel(300)
        member = guild.get_member(USER)
        msg = discord.Message(state=state, channel=channel, data={
            "id": str(discord.utils.time_snowflake(discord.utils.utcnow())), "type": 0, "author": identity(BOT),
            "content": "Vérifier", "attachments": [], "embeds": [],
        })
        interaction = SimpleNamespace(
            client=bot, user=member, message=msg, guild=guild, guild_id=guild.id,
            channel=channel, channel_id=channel.id, is_expired=lambda: False,
            response=SimpleNamespace(is_done=lambda: True, type=discord.InteractionResponseType.deferred_message_update),
            followup=SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=900, edit=AsyncMock()))),
            edit_original_response=AsyncMock(),
        )
        ctx = ToolContext(bot, guild, channel, member, config(guild_id=100, channel_ids=frozenset({300})),
                          trigger_id=111, interaction=interaction, ephemeral=True)
        cog = ActiviteCog(bot)
        cog.initialized = True
        cog._source_guild_id = guild.id
        cog.now = Mock(return_value=NOW)
        cog.save_data_local = AsyncMock()
        cog.dump_data_to_console = AsyncMock()
        cog.sync_card = AsyncMock(return_value=True)
        cog._sync_legacy_roles = AsyncMock(return_value=True)
        cog._notify_members = AsyncMock()
        cog._schedule_calendar_refresh = Mock()
        await bot.add_cog(cog)
        received = []

        @bot.command(name="ping")
        @commands.cooldown(1, 60, commands.BucketType.user)
        async def ping(call):
            received.append(call.author.id)
            await call.send("Pong")

        @bot.command(name="job")
        async def job(call, *args):
            received.append(args)

        @bot.group(name="profil", invoke_without_command=True)
        async def profil(call, *, maybe_name: str = None):
            received.append((maybe_name, call.message.mentions))
            await call.reply("Fiche", mention_author=True, ephemeral=True)

        @profil.command(name="delete")
        async def delete(call, *, player_name: str = None):
            received.append(("supprimer", player_name))

        @bot.command(name="sondage")
        async def sondage(call, *, args):
            received.append(args)

        @bot.command(name="resetwarnings")
        @commands.has_role("Staff")
        async def resetwarnings(call, member: discord.Member):
            received.append(member.id)

        @bot.command(name="warnings")
        @commands.has_role("Staff")
        async def warnings(call, member: discord.Member):
            received.append(("warnings", member.id))
            await call.send(f"{member.display_name} a 2 avertissements.")

        @bot.command(name="interdit")
        async def interdit(call):
            received.append("inattendu")

        await bot.add_cog(SlashCommandsCog(bot))
        yield ctx, cog, received


async def sortie(ctx, action, **changes):
    args = dict(action=action, activite=None, titre=None, date=None, lieu=None,
                description=None, capacite=None, duree=None)
    args.update(changes)
    preview, plan = await prepare_command(ctx, "commande_sortie", args)
    assert preview == plan["apercu"]
    return json.loads(json.dumps(plan))


async def command(ctx, name, *options):
    _, plan = await prepare_command(ctx, "commande_discord", {"commande": name, "options": list(options)})
    return json.loads(json.dumps(plan))


async def published(ctx, cog):
    plan = await sortie(ctx, "creer", titre="Blop", date="demain à 21h", capacite=6, duree=90)
    assert "16/12/2026 21:00" in plan["apercu"]
    assert cog.activities_data["events"] == {}
    cog.now.return_value = NOW + timedelta(hours=3)
    result = await execute_command(ctx, "commande_sortie", plan)
    assert result["action_effectuee"]
    row = cog.activities_data["events"]["1"]
    row.update(channel_id=301, message_id=3000)
    ctx.trigger_id += 1
    return row


@pytest.mark.asyncio
async def test_outing_lifecycle_freezes_paris_date_and_runs_real_handlers(agent):
    ctx, cog, _ = agent
    row = await published(ctx, cog)
    assert row["date_str"] == "2026-12-16 21:00:00"
    assert row["creator_id"] == USER and row["participants"] == [USER]
    assert row["capacity"] == 6 and row["duration_minutes"] == 90
    cog.sync_card.assert_awaited_once_with("1", ctx.guild, publish=True)
    edited = await sortie(ctx, "modifier", activite="Blop", capacite=8, lieu="Entrée")
    await execute_command(ctx, "commande_sortie", edited)
    row = cog.activities_data["events"]["1"]
    assert row["capacity"] == 8 and row["lieu"] == "Entrée" and row["revision"] == 1
    assert row["date_str"] == "2026-12-16 21:00:00"
    ctx.trigger_id += 1
    cancel = await sortie(ctx, "annuler", activite="1")
    await execute_command(ctx, "commande_sortie", cancel)
    assert cog.activities_data["events"]["1"]["cancelled"]
    assert cog.dump_data_to_console.await_count == 3
    assert cog._notify_members.await_count == 2
    assert ctx.interaction.followup.send.await_count == 3
    assert all(call.kwargs["ephemeral"] for call in ctx.interaction.followup.send.await_args_list)
    ctx.interaction.edit_original_response.assert_not_awaited()


@pytest.mark.asyncio
async def test_roster_actions_only_affect_clicking_user(agent):
    ctx, cog, _ = agent
    await published(ctx, cog)
    for action, expected in (("quitter", []), ("rejoindre", [USER])):
        plan = await sortie(ctx, action, activite="1")
        await execute_command(ctx, "commande_sortie", plan)
        assert cog.activities_data["events"]["1"]["participants"] == expected
        ctx.trigger_id += 1


@pytest.mark.asyncio
async def test_no_cancellation_of_someone_elses_outing_or_after_revocation(agent):
    ctx, cog, _ = agent
    row = await published(ctx, cog)
    row["creator_id"] = 999
    with pytest.raises(EvoError):
        await sortie(ctx, "annuler", activite="1")
    ctx.member._roles.append(201)
    plan = await sortie(ctx, "annuler", activite="1")
    ctx.member._roles.remove(201)
    with pytest.raises(EvoError):
        await execute_command(ctx, "commande_sortie", plan)
    assert not row["cancelled"]


@pytest.mark.asyncio
async def test_recheck_revision_after_waiting_for_activity_lock(agent):
    ctx, cog, _ = agent
    row = await published(ctx, cog)
    plan = await sortie(ctx, "annuler", activite="1")
    async with cog._mutation_lock:
        running = asyncio.create_task(execute_command(ctx, "commande_sortie", plan))
        for _ in range(4):
            await asyncio.sleep(0)
        assert not running.done()
        row["revision"] += 1
    with pytest.raises(EvoError):
        await running
    assert not row["cancelled"] and cog.dump_data_to_console.await_count == 1


@pytest.mark.asyncio
async def test_command_dispatch_respects_checks_cooldowns_and_actor(agent):
    ctx, _, received = agent
    plan = await command(ctx, "ping")
    result = await execute_command(ctx, "commande_discord", plan)
    assert result["commande_executee"] and received == [USER]
    with pytest.raises(EvoError):
        await execute_command(ctx, "commande_discord", plan)
    assert received == [USER]
    ctx.interaction.user = ctx.guild.me
    with pytest.raises(EvoError):
        await execute_command(ctx, "commande_discord", plan)
    assert received == [USER]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["membre ajouter-mule", "membre retirer-mule"])
async def test_mule_tool_forwards_the_confirmed_actor_and_reports_console_failure(agent, monkeypatch, route):
    ctx, _, _ = agent
    await ctx.bot.remove_cog("SlashCommandsCog")
    monkeypatch.setattr(PlayersCog, "cog_load", AsyncMock())
    players = PlayersCog(ctx.bot)
    players.initialized = True
    before = ["MaMule"] if route.endswith("retirer-mule") else []
    players.persos_data[str(USER)] = {"discord_name": "Membre", "main": "Main", "mules": before.copy()}
    players._resolve_console_channel = AsyncMock(return_value=None)
    await ctx.bot.add_cog(players)
    await ctx.bot.add_cog(SlashCommandsCog(ctx.bot))

    plan = await command(ctx, route, "MaMule")
    with pytest.raises(EvoError, match="pas confirmé"):
        await execute_command(ctx, "commande_discord", plan)
    assert players.persos_data[str(USER)]["mules"] == before
    assert "#console" in str(ctx.interaction.followup.send.await_args)


@pytest.mark.asyncio
async def test_command_dispatch_runs_bot_checks_and_does_not_retry(agent):
    ctx, _, received = agent
    ctx.bot.add_check(lambda call: False, call_once=True)
    with pytest.raises(EvoError):
        await execute_command(ctx, "commande_discord", await command(ctx, "ping"))
    assert not received


@pytest.mark.asyncio
async def test_command_filters_staff_routes_again_at_click(agent):
    ctx, _, received = agent
    with pytest.raises(EvoError):
        await command(ctx, "resetwarnings", str(USER))
    ctx.member._roles.append(201)
    plan = await command(ctx, "resetwarnings", str(USER))
    ctx.ephemeral = False
    with pytest.raises(EvoError, match="/evo prive:true"):
        await command(ctx, "resetwarnings", str(USER))
    ctx.ephemeral = True
    ctx.member._roles.remove(201)
    with pytest.raises(EvoError):
        await execute_command(ctx, "commande_discord", plan)
    assert not received


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["component", "message"])
async def test_sensitive_command_requires_explicit_private_context_before_any_send(agent, monkeypatch, mode):
    ctx, _, received = agent
    ctx.member._roles.append(201)
    direct, public = AsyncMock(), AsyncMock()
    monkeypatch.setattr(discord.Member, "send", direct)
    monkeypatch.setattr(discord.Message, "reply", public)
    interaction = ctx.interaction
    if mode == "message":
        confirmation(ctx)
    ctx.ephemeral = False
    with pytest.raises(EvoError, match="/evo prive:true"):
        await command(ctx, "warnings", str(USER))
    ctx.ephemeral = True
    plan = await command(ctx, "warnings", str(USER))
    ctx.ephemeral = False
    with pytest.raises(EvoError, match="/evo prive:true"):
        await execute_command(ctx, "commande_discord", plan)
    assert not received
    direct.assert_not_awaited()
    public.assert_not_awaited()
    interaction.followup.send.assert_not_awaited()
    ctx.ephemeral = True
    result = await execute_command(ctx, "commande_discord", plan)
    assert result["commande_executee"] and received == [("warnings", USER)]
    if mode == "message":
        direct.assert_awaited_once()
        interaction.followup.send.assert_not_awaited()
    else:
        direct.assert_not_awaited()
        interaction.followup.send.assert_awaited_once()
        assert interaction.followup.send.await_args.kwargs["ephemeral"]
    public.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["component", "message"])
async def test_ordinary_command_keeps_public_delivery(agent, monkeypatch, mode):
    ctx, _, received = agent
    ctx.ephemeral = False
    direct, public = AsyncMock(), AsyncMock()
    monkeypatch.setattr(discord.Member, "send", direct)
    monkeypatch.setattr(discord.Message, "reply", public)
    interaction = ctx.interaction
    if mode == "message":
        confirmation(ctx)
    result = await execute_command(ctx, "commande_discord", await command(ctx, "ping"))
    assert result["commande_executee"] and received == [USER]
    assert "dans cette conversation" in result["message"]
    direct.assert_not_awaited()
    if mode == "message":
        public.assert_awaited_once()
        interaction.followup.send.assert_not_awaited()
    else:
        public.assert_not_awaited()
        interaction.followup.send.assert_awaited_once()
        assert not interaction.followup.send.await_args.kwargs["ephemeral"]


@pytest.mark.asyncio
async def test_job_and_poll_use_slash_parsing_and_escaping(agent):
    ctx, _, received = agent
    plan = await command(ctx, "job ajouter", "Forgeur de pelles", "100")
    await execute_command(ctx, "commande_discord", plan)
    assert received == [("add", "Forgeur de pelles", "100")]
    plan = await command(ctx, "sondage", "Une sortie ?", "Oui|Non", "00:01:30")
    await execute_command(ctx, "commande_discord", plan)
    assert received[-1] == "Une sortie ? ; Oui ; Non ; temps=00:01:30"


@pytest.mark.asyncio
@pytest.mark.parametrize("name,fields", [
    ("interdit", []), ("evo", []), ("clear console", ["CONFIRMER"]),
    ("job rechercher", ["prune"]), ("job rechercher", ["del Mineur"]), ("job rechercher", ["Mineur 99"]),
    ("profil supprimer", ["Autrui"]), ("job ajouter", ["Mineur", "101"]),
    ("job ajouter", ["@everyone", "10"]), ("sondage", ["Titre", "a|a"]),
    ("sondage", ["Titre", "a|b", "00:99:99"]), ("activite annuler", ["1"]),
])
async def test_reject_arbitrary_retired_or_unsafe_arguments(agent, name, fields):
    ctx, _, received = agent
    with pytest.raises(EvoError):
        await command(ctx, name, *fields)
    assert not received


@pytest.mark.asyncio
async def test_removed_command_and_changed_target_are_rejected(agent):
    ctx, _, received = agent
    plan = await command(ctx, "ping")
    plan["cible"] = "interdit"
    with pytest.raises(EvoError):
        await execute_command(ctx, "commande_discord", plan)
    plan["cible"] = "ping"
    ctx.bot.remove_command("ping")
    with pytest.raises(EvoError):
        await execute_command(ctx, "commande_discord", plan)
    assert not received
    schemas = {item["name"]: item["parameters"]["properties"] for item in command_schemas(ctx)}
    assert "ping" not in schemas["commande_discord"]["commande"]["enum"]


@pytest.mark.asyncio
async def test_named_profile_deletion_needs_staff_at_confirmation(agent):
    ctx, _, received = agent
    ctx.member._roles.append(201)
    plan = await command(ctx, "profil supprimer", "Autrui")
    ctx.member._roles.remove(201)
    with pytest.raises(EvoError):
        await execute_command(ctx, "commande_discord", plan)
    assert not received
    plan = await command(ctx, "profil supprimer")
    assert "ton propre profil" in plan["apercu"]
    await execute_command(ctx, "commande_discord", plan)
    assert received == [("supprimer", None)]


@pytest.mark.asyncio
async def test_profile_search_does_not_invent_an_author_mention(agent):
    ctx, _, received = agent
    plan = await command(ctx, "profil voir", "Autrui")
    await execute_command(ctx, "commande_discord", plan)
    assert received == [("Autrui", [])]


def confirmation(ctx, *, uid=USER, seconds=0, channel=None, **data):
    source = discord.Message(
        state=ctx.bot._connection, channel=channel or ctx.channel, data={
            "id": str(discord.utils.time_snowflake(discord.utils.utcnow() - timedelta(seconds=seconds))),
            "type": 0, "author": identity(uid), "content": "Je confirme", "attachments": [], "embeds": [], **data,
        },
    )
    ctx.interaction = None
    ctx.confirmation_message = source
    return source


@pytest.mark.asyncio
async def test_text_confirmation_runs_with_real_author_preserves_original_and_keeps_results_private(agent, monkeypatch):
    ctx, _, received = agent
    plan = await command(ctx, "ping")
    source = confirmation(ctx)
    dm, public = AsyncMock(), AsyncMock()
    monkeypatch.setattr(discord.Member, "send", dm)
    monkeypatch.setattr(discord.TextChannel, "send", public)
    checked = []

    def verify(call):
        checked.append((call.interaction, call.author.id, call.guild.id, call.channel.id, call.message.id))
        return True

    ctx.bot.add_check(verify, call_once=True)
    result = await execute_command(ctx, "commande_discord", plan)
    assert received == [USER] and result["commande_executee"]
    assert checked == [(None, USER, ctx.guild.id, ctx.channel.id, source.id)]
    assert source.content == "Je confirme" and source.author.id == USER
    dm.assert_awaited_once()
    assert dm.await_args.args == ("Pong",)
    assert dm.await_args.kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    with pytest.raises(EvoError):
        await execute_command(ctx, "commande_discord", plan)
    assert len(received) == 1 and dm.await_count == 2
    public.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["bot", "stranger", "webhook", "expired", "channel", "edited", "before", "both"])
async def test_text_confirmation_invalid_sources_rejected(agent, kind):
    ctx, _, received = agent
    plan = await command(ctx, "ping")
    original = ctx.interaction
    fields = {
        "bot": {"uid": BOT}, "stranger": {"uid": USER + 20}, "webhook": {"webhook_id": "456"},
        "expired": {"seconds": 121}, "channel": {"channel": ctx.guild.get_channel(301)},
        "edited": {"edited_timestamp": discord.utils.utcnow().isoformat()}, "before": {"id": "103"}, "both": {},
    }
    confirmation(ctx, **fields[kind])
    if kind == "both":
        ctx.interaction = original
    with pytest.raises(EvoError):
        await execute_command(ctx, "commande_discord", plan)
    assert not received


@pytest.mark.asyncio
async def test_text_confirmation_dm_closed_never_exposes_command_or_replays_it(agent, monkeypatch):
    ctx, _, received = agent
    plan = await command(ctx, "ping")
    confirmation(ctx)
    dm = AsyncMock(side_effect=discord.Forbidden(SimpleNamespace(status=403, reason="Closed"), "Closed"))
    public = AsyncMock()
    monkeypatch.setattr(discord.Member, "send", dm)
    monkeypatch.setattr(discord.TextChannel, "send", public)
    with pytest.raises(EvoError, match="MP"):
        await execute_command(ctx, "commande_discord", plan)
    assert received == [USER]
    public.assert_not_awaited()
    dm.assert_awaited_once()


@pytest.mark.asyncio
async def test_text_confirmation_dm_timeout_does_not_stop_registration_or_publication(agent, monkeypatch):
    ctx, cog, _ = agent
    plan = await sortie(ctx, "creer", titre="Blop", date="demain 21h")
    confirmation(ctx)
    dm = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr(discord.Member, "send", dm)
    result = await execute_command(ctx, "commande_sortie", plan)
    assert result["action_effectuee"] and "MP impossible" in result["message"]
    dm.assert_awaited_once()
    cog.dump_data_to_console.assert_awaited_once()
    cog.sync_card.assert_awaited_once_with("1", ctx.guild, publish=True)


@pytest.mark.asyncio
async def test_slash_confirmation_does_not_overwrite_the_initial_approval(agent):
    ctx, _, received = agent
    ctx.interaction.response.type = discord.InteractionResponseType.deferred_channel_message
    await execute_command(ctx, "commande_discord", await command(ctx, "ping"))
    assert received == [USER]
    ctx.interaction.edit_original_response.assert_not_awaited()
    ctx.interaction.followup.send.assert_awaited_once()
    assert ctx.interaction.followup.send.await_args.kwargs["ephemeral"]


@pytest.mark.asyncio
async def test_private_text_reply_does_not_reference_guild_message(agent, monkeypatch):
    ctx, _, received = agent
    plan = await command(ctx, "profil voir", "Autrui")
    confirmation(ctx)
    dm = AsyncMock()
    monkeypatch.setattr(discord.Member, "send", dm)
    await execute_command(ctx, "commande_discord", plan)
    assert received == [("Autrui", [])]
    assert dm.await_args.args == ("Fiche",)
    assert set(dm.await_args.kwargs) == {"allowed_mentions"}


@pytest.mark.asyncio
async def test_private_confirmation_preserves_original_guild_identity_after_long_generation(agent, monkeypatch):
    ctx, _, received = agent
    source = confirmation(ctx, seconds=180)
    ctx.trigger_id = source.id
    plan = await command(ctx, "ping")
    dm = AsyncMock()
    monkeypatch.setattr(discord.Member, "send", dm)
    with pytest.raises(EvoError):
        await execute_command(ctx, "commande_discord", plan)
    ctx.origin_message = source
    ctx.ephemeral = False
    with pytest.raises(EvoError):
        await execute_command(ctx, "commande_discord", plan)
    ctx.ephemeral = True
    result = await execute_command(ctx, "commande_discord", plan)
    assert result["commande_executee"] and received == [USER]
    dm.assert_awaited_once()
