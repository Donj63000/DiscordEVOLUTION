import asyncio
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest

from tests_evo.helpers import config
from utils.evo_config import EvoError
from utils.evo_discord_info import (
    channel_info, channels_info, guild_info, member_info, members_info,
    native_reads_valid, role_members, roles_info,
)
from utils.evo_safety import ToolContext

pytestmark = pytest.mark.asyncio


def member_data(identifier, name, roles=(), nick=None, bot=False):
    return {
        "user": {"id": str(identifier), "username": name, "discriminator": "0", "avatar": None, "bot": bot},
        "roles": [str(role) for role in roles], "nick": nick, "flags": 0,
        "joined_at": "2024-01-02T03:04:05+00:00",
    }


def role_data(identifier, name, position=1, **permissions):
    return {"id": str(identifier), "name": name, "position": position,
            "permissions": str(discord.Permissions(**permissions).value)}


def channel_data(identifier, name, overwrites=()):
    return {"id": str(identifier), "type": 0, "name": name, "position": identifier,
            "topic": f"Sujet {name}", "permission_overwrites": list(overwrites)}


def overwrite(identifier, *, allow=False, deny=False, kind=0):
    value = discord.Permissions(view_channel=True).value
    return {"id": str(identifier), "type": kind,
            "allow": str(value if allow else 0), "deny": str(value if deny else 0)}


def thread_data(identifier=50, parent=10, private=True):
    return {"id": str(identifier), "guild_id": "1", "parent_id": str(parent), "owner_id": "2",
            "name": "fil-confidentiel" if private else "fil-public", "type": 12 if private else 11,
            "message_count": 0, "member_count": 2,
            "thread_metadata": {"archived": False, "archive_timestamp": "2026-01-01T00:00:00+00:00",
                                "auto_archive_duration": 1440, "locked": False}}


@pytest.fixture
def native(monkeypatch):
    client = discord.Client(intents=discord.Intents.all())
    state = client._connection
    state.user = NS(id=99)
    roles = [role_data(1, "@everyone", 0, view_channel=True, send_messages=True, read_message_history=True),
             role_data(4, "Membre", 1), role_data(5, "Staff", 2)]
    members = [member_data(2, "Val", [4]), member_data(3, "Alex", [5]), member_data(99, "Evo", bot=True)]
    channels = [channel_data(10, "general"), channel_data(20, "prive", [overwrite(1, deny=True)]),
                channel_data(30, "sorties"), channel_data(40, "console")]
    payload = {"id": "1", "name": "Evolution", "owner_id": "7", "member_count": len(members),
               "roles": deepcopy(roles), "members": deepcopy(members), "channels": deepcopy(channels)}
    guild = discord.Guild(data=payload, state=state)

    async def get_member(guild_id, identifier):
        found = next((row for row in members if int(row["user"]["id"]) == identifier), None)
        if found is None:
            raise discord.NotFound(NS(status=404, reason="Not Found"), {"code": 10007, "message": "Unknown Member"})
        return deepcopy(found)

    async def get_members(guild_id, limit, after):
        available = sorted((row for row in members if int(row["user"]["id"]) > (after or 0)),
                           key=lambda row: int(row["user"]["id"]))
        return deepcopy(available[:limit])

    http = state.http
    monkeypatch.setattr(http, "get_member", AsyncMock(side_effect=get_member))
    monkeypatch.setattr(http, "get_members", AsyncMock(side_effect=get_members))
    monkeypatch.setattr(http, "get_roles", AsyncMock(side_effect=lambda gid: deepcopy(roles)))
    monkeypatch.setattr(http, "get_all_guild_channels", AsyncMock(side_effect=lambda gid: deepcopy(channels)))
    remote_guild = NS(id=1, name="Evolution actuelle", owner_id=7, approximate_member_count=123,
                      description="Serveur", features=[], premium_tier=1, premium_subscription_count=2)
    bot = NS(guilds=[guild], fetch_guild=AsyncMock(return_value=remote_guild), get_cog=lambda name: None)
    ctx = ToolContext(bot, guild, guild.get_channel(10), guild.get_member(2), config(public_member_data=False))
    return NS(ctx=ctx, roles=roles, members=members, channels=channels, http=http, state=state,
              remote_guild=remote_guild)


async def test_member_roles_use_fetched_ids_and_fresh_role_definitions(native):
    native.roles.append(role_data(80, "Nouveau rôle", 4))
    native.members[0]["roles"] = ["80"]
    assert native.ctx.guild.get_role(80) is None
    result = await member_info(native.ctx)
    assert [(role["id"], role["nom"]) for role in result["roles"]] == [("80", "Nouveau rôle")]
    assert result["nombre_roles"] == 1
    assert result["role_par_defaut"]["nom"] == "@everyone"
    assert result["verification_complete"] and not result["cache_utilise"]
    assert native.ctx.guild.get_role(80) is None
    assert [role.id for role in native.ctx.member.roles] == [1, 4]


@pytest.mark.parametrize("target", ["moi", "<@2>", "<@!2>", "2"])
async def test_exact_member_resolution_fetches_the_requested_id(native, target):
    result = await member_info(native.ctx, target)
    assert result["id"] == "2"
    assert result["date_arrivee_serveur"] == "2024-01-02T03:04:05+00:00"
    native.http.get_member.assert_awaited_once_with(1, 2)
    native.http.get_members.assert_not_awaited()


@pytest.mark.parametrize("target", ["bot", "toi", "le bot", "ton profil"])
async def test_bot_alias_fetches_bot_roles_without_confusing_the_requester(native, target):
    native.members[2]["roles"] = ["5"]
    result = await member_info(native.ctx, target)
    assert result["id"] == "99" and result["bot"]
    assert [role["nom"] for role in result["roles"]] == ["Staff"]
    assert result["verification_complete"] and native.ctx.member.id == 2
    native.http.get_member.assert_awaited_once_with(1, 99)
    native.http.get_members.assert_not_awaited()


async def test_member_not_in_cache_and_public_role_without_profile_consent(native):
    native.members.append(member_data(123, "Nouveau", [5]))
    result = await member_info(native.ctx, "<@123>")
    assert result["id"] == "123"
    assert result["roles"][0]["nom"] == "Staff"
    assert "profil_declare" not in result and "permissions" not in result


async def test_removed_role_never_reappears_from_cached_member(native):
    native.members[0]["roles"] = []
    result = await member_info(native.ctx)
    assert result["roles"] == [] and result["nombre_roles"] == 0
    assert result["verification_complete"]


async def test_authoritative_unknown_member_does_not_fall_back_to_cache(native):
    native.members[:] = [row for row in native.members if row["user"]["id"] != "3"]
    assert native.ctx.guild.get_member(3) is not None
    with pytest.raises(EvoError, match="n'est pas membre"):
        await member_info(native.ctx, "<@3>")


async def test_unavailable_member_api_labels_cache_and_never_claims_verified(native):
    native.http.get_member.side_effect = TimeoutError
    result = await member_info(native.ctx)
    assert result["cache_utilise"] and not result["verification_complete"]
    assert result["roles"][0]["nom"] == "Membre"
    assert result["total"] is None and result["limites"]


async def test_unknown_role_names_are_preserved_by_id_without_invention(native):
    native.members[0]["roles"] = ["85"]
    native.http.get_roles.side_effect = TimeoutError
    result = await member_info(native.ctx)
    assert result["roles"] == [{"id": "85", "nom": None, "etat": "role_non_resolu"}]
    assert not result["verification_complete"]


async def test_roles_filter_searches_every_assigned_role_before_pagination(native):
    native.roles.extend(role_data(i, f"Rôle {i}", i) for i in range(100, 160))
    native.members[0]["roles"] = [str(i) for i in range(100, 160)]
    first = await member_info(native.ctx)
    second = await member_info(native.ctx, page=2)
    found = await member_info(native.ctx, recherche="<@&100>")
    assert len(first["roles"]) == 25 and first["page_suivante"] == 2
    assert len(second["roles"]) == 25 and second["page_suivante"] == 3
    assert {row["id"] for row in first["roles"]}.isdisjoint(row["id"] for row in second["roles"])
    assert found["nombre_roles"] == 60 and found["nombre_correspondants"] == 1
    assert found["roles"][0]["id"] == "100" and found["verification_complete"]


async def test_duplicate_display_names_require_explicit_identity(native):
    native.members[0]["nick"] = "Identique"
    native.members[1]["nick"] = "Identique"
    result = await member_info(native.ctx, "Identique")
    assert {row["id"] for row in result["a_preciser"]} == {"2", "3"}
    assert "id" not in result
    native.http.get_member.assert_not_awaited()


async def test_unique_exact_name_is_refetched_after_directory_lookup(native):
    result = await member_info(native.ctx, "Alex")
    assert result["id"] == "3" and result["roles"][0]["nom"] == "Staff"
    native.http.get_member.assert_awaited_once_with(1, 3)


async def test_partial_member_directory_never_resolves_a_name_or_claims_absence(native):
    native.state._intents.members = False
    named = await member_info(native.ctx, "Alex")
    listing = await members_info(native.ctx, recherche="introuvable")
    assert "id" not in named and not named["verification_complete"]
    assert listing["membres"] == [] and listing["total"] is None
    assert listing["cache_utilise"] and not listing["verification_complete"]


async def test_member_pagination_and_role_members_use_current_http_data(native):
    native.members.extend(member_data(i, f"Membre {i}", [5], bot=i == 100) for i in range(100, 135))
    first = await role_members(native.ctx, "Staff")
    second = await role_members(native.ctx, "<@&5>", page=2)
    listing = await members_info(native.ctx, recherche="Membre 10")
    assert first["total"] == 36 and len(first["membres"]) == 25
    assert len(second["membres"]) == 11 and not second["suite"]
    assert first["verification_complete"] and not first["cache_utilise"]
    assert next(row for row in first["membres"] if row["id"] == "100")["bot"]
    assert listing["total"] == 10


async def test_duplicate_role_names_do_not_select_an_arbitrary_role(native):
    native.roles.append(role_data(70, "Staff"))
    result = await role_members(native.ctx, "Staff")
    assert {row["id"] for row in result["a_preciser"]} == {"5", "70"}
    native.http.get_members.assert_not_awaited()


async def test_member_scan_cap_is_reported_as_partial(native, monkeypatch):
    monkeypatch.setattr("utils.evo_discord_info.MEMBER_SCAN_LIMIT", 2)
    result = await members_info(native.ctx)
    assert len(result["membres"]) == 2
    assert result["total"] is None and not result["verification_complete"]
    assert not result["cache_utilise"] and "limitée" in result["limites"][0]


async def test_deadline_cancels_pending_api_read_and_marks_cache(native, monkeypatch):
    cancelled = asyncio.Event()

    async def blocked(*args):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    native.http.get_members.side_effect = blocked
    monkeypatch.setattr("utils.evo_discord_info.READ_TIMEOUT", 0.02)
    result = await members_info(native.ctx)
    assert cancelled.is_set()
    assert result["cache_utilise"] and result["total"] is None


async def test_roles_directory_reports_all_server_roles_without_staff_gate(native):
    result = await roles_info(native.ctx)
    assert result["total"] == 3
    assert {role["nom"] for role in result["roles"]} == {"@everyone", "Membre", "Staff"}
    assert result["verification_complete"]


async def test_private_and_console_channel_names_are_never_disclosed(native):
    result = await channels_info(native.ctx)
    assert {row["id"] for row in result["salons"]} == {"10", "30"}
    for query in ("prive", "<#!>", "20", "console", "40"):
        if query == "<#!>":
            with pytest.raises(EvoError):
                await channel_info(native.ctx, query)
        else:
            detail = await channel_info(native.ctx, query)
            assert "sujet" not in detail and detail["a_preciser"] == []


async def test_fresh_permission_revocation_prevents_leaking_cached_public_channel(native):
    native.channels[2]["permission_overwrites"] = [overwrite(2, deny=True, kind=1)]
    result = await channels_info(native.ctx)
    assert [row["id"] for row in result["salons"]] == ["10"]


async def test_private_channel_can_be_read_ephemerally_only_after_fresh_access_checks(native):
    native.channels[1]["permission_overwrites"].extend([overwrite(2, allow=True, kind=1),
                                                     overwrite(99, allow=True, kind=1)])
    public = await channel_info(native.ctx, "20")
    assert "sujet" not in public
    native.ctx.ephemeral = True
    private = await channel_info(native.ctx, "20")
    assert private["sujet"] == "Sujet prive"
    assert private["permissions_pour"]["id"] == "2"
    assert "permissions_autorisees" in private
    assert "overwrites" not in private


async def test_public_channel_with_restricted_role_is_not_republished_to_other_audiences(native):
    native.channels[2]["permission_overwrites"] = [overwrite(5, deny=True)]
    result = await channels_info(native.ctx)
    assert [row["id"] for row in result["salons"]] == ["10"]


async def test_effective_permissions_use_new_role_permissions_without_mutating_cache(native):
    native.roles[1]["permissions"] = str(discord.Permissions(manage_messages=True).value)
    assert not native.ctx.member.guild_permissions.manage_messages
    result = await channel_info(native.ctx)
    assert "manage_messages" in result["permissions_autorisees"]
    assert not native.ctx.member.guild_permissions.manage_messages


async def test_cached_former_owner_cannot_read_private_channel_after_transfer(native):
    native.ctx.guild.owner_id = 2
    native.ctx.ephemeral = True
    result = await channel_info(native.ctx, "20")
    assert "sujet" not in result


async def test_channel_access_fails_closed_when_authorization_refresh_is_unavailable(native):
    native.http.get_roles.side_effect = TimeoutError
    result = await channels_info(native.ctx)
    assert result["salons"] == [] and result["total"] is None
    assert not result["verification_complete"]
    native.http.get_roles.side_effect = lambda gid: deepcopy(native.roles)
    native.ctx.bot.fetch_guild.side_effect = TimeoutError
    result = await channel_info(native.ctx)
    assert "sujet" not in result and not result["verification_complete"]


async def test_failed_identity_verification_cancels_parallel_reads(native):
    cancelled = asyncio.Event()

    async def blocked_roles(*args):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    native.http.get_roles.side_effect = blocked_roles
    native.members[:] = [row for row in native.members if row["user"]["id"] != "2"]
    with pytest.raises(EvoError, match="n'est pas membre"):
        await channels_info(native.ctx)
    assert cancelled.is_set()


async def test_publish_guard_detects_permission_changes_after_successful_read(native):
    await channel_info(native.ctx, "30")
    assert native_reads_valid(native.ctx)
    changed = channel_data(30, "sorties", [overwrite(2, deny=True, kind=1)])
    native.ctx.guild._channels[30] = discord.TextChannel(state=native.state, guild=native.ctx.guild, data=changed)
    assert not native_reads_valid(native.ctx)


async def test_publish_guard_detects_member_role_changes(native):
    await channels_info(native.ctx)
    assert native_reads_valid(native.ctx)
    native.ctx.guild._members[2] = discord.Member(data=member_data(2, "Val", [5]), guild=native.ctx.guild, state=native.state)
    assert not native_reads_valid(native.ctx)


async def test_publish_guard_detects_channel_becoming_console(native):
    await channel_info(native.ctx, "30")
    assert native_reads_valid(native.ctx)
    native.ctx.guild._channels[30].name = "console"
    native.ctx.guild._channels.pop(40)
    assert not native_reads_valid(native.ctx)


async def test_private_thread_requires_actual_membership_despite_parent_permissions(native, monkeypatch):
    payload = thread_data()
    thread = discord.Thread(guild=native.ctx.guild, state=native.state, data=payload)
    native.ctx.guild._threads[50] = thread
    native.ctx.ephemeral = True
    monkeypatch.setattr(native.http, "get_channel", AsyncMock(return_value=deepcopy(payload)))
    missing = discord.NotFound(NS(status=404, reason="Not Found"), {"code": 10007, "message": "Unknown Member"})
    monkeypatch.setattr(native.http, "get_thread_member", AsyncMock(side_effect=missing))
    denied = await channel_info(native.ctx, "50")
    assert "nom" not in denied and denied["a_preciser"] == []

    async def thread_member(thread_id, member_id):
        return {"id": str(thread_id), "user_id": str(member_id),
                "join_timestamp": "2026-01-01T00:00:00+00:00", "flags": 0}

    native.http.get_thread_member.side_effect = thread_member
    allowed = await channel_info(native.ctx, "50")
    assert allowed["nom"] == "fil-confidentiel"
    assert allowed["permissions_pour"]["id"] == "2"
    native.ctx.ephemeral = False
    public = await channel_info(native.ctx, "50")
    assert "nom" not in public


async def test_current_private_thread_reads_its_parent_and_rechecks_membership(native, monkeypatch):
    payload = thread_data()
    native.roles[0]["permissions"] = str(discord.Permissions(
        view_channel=True, send_messages=True, send_messages_in_threads=True, read_message_history=True,
    ).value)
    native.ctx.guild._roles[1] = discord.Role(guild=native.ctx.guild, state=native.state, data=native.roles[0])
    native.ctx.channel = discord.Thread(guild=native.ctx.guild, state=native.state, data=payload)
    native.ctx.guild._threads[50] = native.ctx.channel
    monkeypatch.setattr(native.http, "get_channel", AsyncMock(return_value=deepcopy(payload)))

    async def thread_member(thread_id, member_id):
        return {"id": str(thread_id), "user_id": str(member_id),
                "join_timestamp": "2026-01-01T00:00:00+00:00", "flags": 0}

    monkeypatch.setattr(native.http, "get_thread_member", AsyncMock(side_effect=thread_member))
    result = await channel_info(native.ctx)
    assert result["id"] == "50" and result["nom"] == "fil-confidentiel"
    assert result["verification_complete"] and native_reads_valid(native.ctx)
    assert native.http.get_thread_member.await_count == 4


async def test_guild_counts_distinguish_estimate_from_cached_gateway_counter(native):
    result = await guild_info(native.ctx)
    assert result["nombre_membres_discord"] == 123 and result["comptage_membres"] == "estimation_discord"
    assert result["comptage_membres_actualise"] and result["verification_complete"]
    native.ctx.bot.fetch_guild.side_effect = TimeoutError
    cached = await guild_info(native.ctx)
    assert cached["nombre_membres_discord"] == 3
    assert cached["comptage_membres"] == "compteur_gateway_en_cache"
    assert not cached["verification_complete"] and cached["cache_utilise"]


@pytest.mark.parametrize("target", ["0", str(2 ** 64), "<@&4>", "<@abc>"])
async def test_invalid_member_ids_and_role_mentions_are_not_coerced(native, target):
    with pytest.raises(EvoError):
        await member_info(native.ctx, target)
    native.http.get_member.assert_not_awaited()


@pytest.mark.parametrize("page", [0, -1, True, 1.5, 1001])
async def test_pagination_rejects_non_integer_or_out_of_range_values(native, page):
    with pytest.raises(EvoError):
        await members_info(native.ctx, page=page)
