from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest

from tests_evo.helpers import context
from tests_evo.test_discord_info import channel_data, member_data, native, role_data, thread_data
from utils.evo_config import EvoError
from utils.evo_discord_info import channel_info, channel_writers, guild_overview, member_info, native_reads_valid, role_members
from utils.evo_entity_resolver import resolve_entities
from utils.evo_guild_content import activities, activity_members, announcements


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["Vétérans", "Veterans", "Vetran", "🏅｜VéTéRaN", "<@&8>", "8"])
async def test_named_role_reads_current_members_once(native, role):
    native.roles.append(role_data(8, "🏅｜Vétéran"))
    native.members[0]["roles"].append("8")
    result = await role_members(native.ctx, role)
    assert result["role"]["id"] == "8"
    assert [row["id"] for row in result["membres"]] == ["2"]
    assert result["total"] == 1 and result["verification_complete"]
    native.http.get_members.assert_awaited_once()


@pytest.mark.asyncio
async def test_ambiguity_absence_and_resolved_empty_role_are_distinct(native):
    native.roles.extend([role_data(8, "Vétéran"), role_data(9, "⚡ Vétéran")])
    ambiguous = await role_members(native.ctx, "Vetran")
    absent = await role_members(native.ctx, "Alpinistes")
    assert ambiguous["statut"] == "ambigu" and {r["id"] for r in ambiguous["a_preciser"]} == {"8", "9"}
    assert absent["statut"] == "introuvable" and not absent["a_preciser"]
    native.http.get_members.assert_not_awaited()
    empty = await role_members(native.ctx, "8")
    assert empty["total"] == 0 and not empty["membres"] and empty["verification_complete"]


@pytest.mark.asyncio
async def test_member_alias_typo_and_channel_plural_are_resolved_without_game_profile(native):
    native.members[1]["nick"] = "☀️ Élisabeth"
    member = await member_info(native.ctx, "Elisabth")
    assert member["id"] == "3" and "personnage" not in member
    native.channels[2]["name"] = "⚔️-annonces"
    assert (await channel_info(native.ctx, "Annonce"))["id"] == "30"
    assert resolve_entities([NS(id=3, name="organisation")], "Organnisation", "salon").selected.id == 3
    assert resolve_entities([NS(id=3, name="abc")], "abd", "salon").selected is None


@pytest.mark.asyncio
async def test_effective_writers_honor_overwrites_timeouts_and_unknown_roles(native):
    native.channels[2]["name"] = "annonces"
    send = discord.Permissions(send_messages=True).value
    native.channels[2]["permission_overwrites"] = [{"id": "5", "type": 0, "deny": str(send), "allow": "0"}]
    native.members[0]["communication_disabled_until"] = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    result = await channel_writers(native.ctx, "annonce")
    assert [row["id"] for row in result["membres"]] == ["99"]
    assert result["total"] == 1 and result["verification_complete"]
    native.members.append(member_data(80, "Manquant", [155]))
    partial = await channel_writers(native.ctx, "annonces")
    assert partial["total"] is None and not partial["verification_complete"]
    assert partial["nombre_observe"] == 1
    native.http.get_members.side_effect = TimeoutError
    failed = await channel_writers(native.ctx, "annonces")
    assert failed["membres"] == [] and failed["total"] is None and failed["cache_utilise"]


@pytest.mark.asyncio
async def test_console_thread_is_not_an_entity_candidate(native, monkeypatch):
    native.ctx.ephemeral = True
    data = thread_data(parent=40, private=False)
    thread = discord.Thread(guild=native.ctx.guild, state=native.state, data=data)
    native.ctx.guild._threads[50] = thread
    monkeypatch.setattr(native.http, "get_channel", AsyncMock(return_value=data))
    result = await channel_info(native.ctx, "50")
    assert not result["a_preciser"] and "nom" not in result


@pytest.mark.asyncio
async def test_public_server_overview_uses_fresh_audience_and_reads_role_definitions_once(native):
    deny = discord.Permissions(view_channel=True).value
    native.channels[2]["permission_overwrites"] = [{"id": "9000", "type": 1, "allow": "0", "deny": str(deny)}]
    result = await guild_overview(native.ctx)
    assert [row["nom"] for row in result["salons_publics"]] == ["general"]
    assert result["couverture_salons"]["total"] == 1
    native.http.get_roles.assert_awaited_once()
    native.ctx.bot.fetch_guild.assert_awaited_once()


@pytest.mark.asyncio
async def test_activity_pages_and_unresolved_member_ids_are_explicit():
    ctx = context()
    starts = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()
    source = {"starts_at": starts, "participants": list(range(2, 33)), "message_id": 88, "channel_id": 30}
    records = {str(i): {**source, "titre": f"Sortie {i}"} for i in range(10)}
    records["11"] = {**source, "titre": "Absente", "channel_id": 20}
    ctx.bot.cogs["ActiviteCog"] = NS(initialized=True, events_for_guild=lambda _: records)
    first = await activities(ctx, "", 7)
    second = await activities(ctx, "", 7, page=2)
    assert first["total"] == 10 and first["suite"] and len(second["activites"]) == 2
    assert first["activites"][0]["inscrits"] == 31 and not first["activites"][0]["liste_inscrits_complete"]
    assert (await activity_members(ctx, "Absente"))["statut"] == "introuvable"
    roster = await activity_members(ctx, "0", page=2)
    assert roster["total"] == 31 and not roster["suite"]
    assert [row["id"] for row in roster["membres"]] == [str(uid) for uid in range(27, 33)]
    assert all(row["nom"] is None for row in roster["membres"])
    records["0"]["participants"] = "corrompu"
    broken = await activity_members(ctx, "0")
    assert not broken["verification_complete"] and broken["total"] is None
    assert native_reads_valid(ctx)
    ctx.guild.get_channel(30).history_allowed = False
    assert not native_reads_valid(ctx)


@pytest.mark.asyncio
async def test_announcements_include_embeds_from_bots_with_urls_and_hide_private_sources():
    ctx = context()
    ctx.config = replace(ctx.config, channel_ids=frozenset())
    salon = ctx.guild.get_channel(30)
    salon.name = "annonces"
    message = NS(channel=salon, id=900, content="", embeds=[discord.Embed(title="Tournoi", description="Dimanche")],
                 attachments=[], author=ctx.guild.me)
    salon.messages.append(message)
    result = await announcements(ctx, "Annonce")
    assert result["total"] == 1 and result["verification_complete"]
    assert "Tournoi Dimanche" == result["annonces"][0]["texte"]
    assert result["annonces"][0]["source"] in ctx.sources
    with pytest.raises(EvoError):
        await announcements(ctx, "staff")
