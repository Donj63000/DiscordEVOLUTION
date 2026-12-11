from datetime import timedelta
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests_evo.helpers import context
from utils.evo_admin import (
    admin_read, admin_read_schemas, admin_read_valid, admin_schemas, execute_admin, is_staff, prepare_admin,
)
from utils.evo_config import EvoError


def role(identifier, name, position):
    item = MagicMock(spec=discord.Role)
    item.id, item.name, item.managed = identifier, name, False
    item.permissions = discord.Permissions.none()
    item.position = position
    item.is_default.return_value = identifier == 1
    item.__lt__.side_effect = lambda other: item.position < other.position
    return item


@pytest.fixture
def ctx(monkeypatch):
    monkeypatch.setenv("IASTAFF_ROLE", "Staff")
    monkeypatch.delenv("EVO_STAFF_ROLE_IDS", raising=False)
    monkeypatch.delenv("ENQUETE_STAFF_ROLE_IDS", raising=False)
    c = context()
    c.ephemeral, c.trigger_id = True, 121
    g = c.guild
    default, staff, bot, cosmetic = (
        role(1, "@everyone", 0), role(4, "Staff", 30),
        role(5, "Evo", 40), role(6, "Bleu", 5),
    )
    g.owner_id, g.roles, g.default_role = 7, [default, staff, bot, cosmetic], default
    g.members = []
    g.chunked = True
    for identifier, name, highest in [(2, "Val", staff), (3, "Alex", default), (99, "Evo", bot)]:
        m = MagicMock(spec=discord.Member)
        m.id, m.name, m.display_name, m.bot = identifier, name, name, identifier == 99
        m.roles, m.top_role = [default, highest] if highest != default else [default], highest
        m.guild_permissions = discord.Permissions.all() if highest != default else discord.Permissions.none()
        m.is_timed_out.return_value = False
        g.members.append(m)
    c.member, g.me = g.get_member(2), g.get_member(99)
    g.fetch_member = AsyncMock(side_effect=g.get_member)
    g.fetch_roles = AsyncMock(return_value=g.roles)
    g.fetch_channel = AsyncMock(side_effect=lambda cid: next(c for c in g.channels if c.id == cid))
    g.fetch_ban = AsyncMock(return_value=NS(user=NS(id=80, name="Alex")))
    g.unban, g.create_role, g.create_text_channel = AsyncMock(), AsyncMock(), AsyncMock()
    g.channels, g.text_channels = [], []
    for identifier, name, kind in [(10, "general", discord.TextChannel), (20, "sorties", discord.TextChannel),
                                   (30, "console", discord.TextChannel), (40, "Raids", discord.CategoryChannel),
                                   (50, "Vocal", discord.VoiceChannel), (60, "Salon", discord.VoiceChannel)]:
        channel = MagicMock(spec=kind)
        channel.id, channel.name, channel.guild, channel.category_id = identifier, name, g, None
        channel.permissions_for.return_value = discord.Permissions.all()
        channel.overwrites_for.return_value = discord.PermissionOverwrite()
        g.channels.append(channel)
        if kind == discord.TextChannel:
            g.text_channels.append(channel)
    c.channel = g.channels[0]
    return c


def moderation(action="bannir", membre="Alex", valeur="", motif=""):
    return {"action": action, "membre": membre, "valeur": valeur, "motif": motif}


async def confirm(ctx, name, args):
    preview, plan = await prepare_admin(ctx, name, args)
    assert preview and json.loads(json.dumps(plan)) == plan
    result = await execute_admin(ctx, name, plan)
    assert result["action_effectuee"] and preview in result["message"]
    return result


def test_schema_and_unambiguous_staff_role(ctx, monkeypatch):
    assert is_staff(ctx)
    assert len(admin_schemas(ctx)) == 5
    for schema in admin_schemas(ctx):
        props = schema["parameters"]
        assert schema["strict"] and props["required"] == list(props["properties"])
        assert props["additionalProperties"] is False
    ctx.ephemeral = False
    assert len(admin_schemas(ctx)) == 5
    ctx.guild.roles.append(role(8, "Staff", 12))
    assert not is_staff(ctx)
    monkeypatch.setenv("EVO_STAFF_ROLE_IDS", "4")
    assert is_staff(ctx)
    for invalid in ("1", "8", "4,xxx"):
        monkeypatch.setenv("EVO_STAFF_ROLE_IDS", invalid)
        assert not is_staff(ctx)


@pytest.mark.asyncio
async def test_staff_can_prepare_in_the_channel_but_admin_bit_alone_cannot_delegate(ctx):
    ctx.ephemeral = False
    preview, plan = await prepare_admin(ctx, "admin_membre", moderation())
    assert preview and plan["actor"] == str(ctx.member.id)
    ctx.ephemeral = True
    ctx.member.roles = [ctx.guild.default_role]
    assert ctx.member.guild_permissions.administrator
    assert not is_staff(ctx)
    with pytest.raises(EvoError, match="Staff"):
        await prepare_admin(ctx, "admin_membre", moderation())


@pytest.mark.asyncio
async def test_ban_verifies_actor_and_preserves_messages(ctx):
    ctx.request_text = "Bannis <@3> pour spam massif"
    preview, plan = await prepare_admin(ctx, "admin_membre", moderation(membre="<@3>", motif="spam massif"))
    target = ctx.guild.get_member(3)
    target.ban.assert_not_awaited()
    assert "Alex (3)" in preview and "spam massif" in preview
    assert plan["params"]["membre"] == "3"
    await execute_admin(ctx, "admin_membre", plan)
    target.ban.assert_awaited_once()
    assert target.ban.await_args.kwargs["delete_message_seconds"] == 0
    assert "Staff 2" in target.ban.await_args.kwargs["reason"]
    assert {call.args[0] for call in ctx.guild.fetch_member.await_args_list} == {2, 3, 99}


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["Alex", "Alexs", "Aleex"])
async def test_moderation_rejects_names_when_member_inventory_is_partial(ctx, query):
    ctx.guild.chunked = False
    with pytest.raises(EvoError, match="partiel"):
        await prepare_admin(ctx, "admin_membre", moderation(membre=query))
    ctx.guild.fetch_member.assert_not_awaited()
    ctx.guild.get_member(3).ban.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("query", "changed"), [("3", False), ("<@3>", False), ("<@3>", True)])
async def test_moderation_resolves_an_uncached_id_and_rechecks_at_confirmation(ctx, query, changed):
    ctx.guild.chunked = False
    target = ctx.guild.get_member(3)
    ctx.guild.members.remove(target)
    ctx.guild.fetch_member.side_effect = lambda uid: target if uid == target.id else ctx.guild.get_member(uid)
    preview, plan = await prepare_admin(ctx, "admin_membre", moderation(membre=query))
    assert "Alex (3)" in preview and plan["params"]["membre"] == "3"
    ctx.guild.fetch_member.assert_awaited_once_with(3)
    target.ban.assert_not_awaited()
    if changed:
        target.roles.append(ctx.guild.roles[-1])
        with pytest.raises(EvoError, match="changé"):
            await execute_admin(ctx, "admin_membre", plan)
        target.ban.assert_not_awaited()
    else:
        await execute_admin(ctx, "admin_membre", plan)
        target.ban.assert_awaited_once()
    assert [call.args[0] for call in ctx.guild.fetch_member.await_args_list].count(3) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["staff", "permission", "bot", "target", "owner", "request", "remote", "actor"])
async def test_revoked_permissions_or_changed_request_prevent_mutation(ctx, change):
    _, plan = await prepare_admin(ctx, "admin_membre", moderation())
    target = ctx.guild.get_member(3)
    if change == "staff":
        ctx.member.roles.clear()
    elif change == "permission":
        ctx.member.guild_permissions.ban_members = False
    elif change == "bot":
        ctx.guild.me.guild_permissions.ban_members = False
    elif change == "target":
        target.top_role = ctx.member.top_role
    elif change == "owner":
        ctx.guild.owner_id = 3
    elif change == "request":
        ctx.trigger_id += 1
    elif change == "remote":
        ctx.guild.fetch_member.side_effect = lambda user_id: NS(id=2, roles=[])
    else:
        plan["actor"] = "3"
    with pytest.raises(EvoError):
        await execute_admin(ctx, "admin_membre", plan)
    target.ban.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_actions_are_rejected(ctx):
    for action in (moderation("isoler", valeur="40321"), moderation("isoler", valeur="0"),
                   moderation("owner"), moderation(membre="Val"), moderation(membre="Evo"),
                   moderation(motif="motif inventé"), dict(moderation(), autre="argument")):
        with pytest.raises(EvoError):
            await prepare_admin(ctx, "admin_membre", action)
    ctx.member.display_name = "Alex"
    with pytest.raises(EvoError, match="ambigu"):
        await prepare_admin(ctx, "admin_membre", moderation())


@pytest.mark.asyncio
async def test_timeout_kick_unban_and_voice_controls(ctx):
    member = ctx.guild.get_member(3)
    await confirm(ctx, "admin_membre", moderation("isoler", valeur="30"))
    assert member.timeout.await_args.args == (timedelta(minutes=30),)
    await confirm(ctx, "admin_membre", moderation("lever_isolement"))
    assert member.timeout.await_args.args == (None,)
    await confirm(ctx, "admin_membre", moderation("expulser"))
    member.kick.assert_awaited_once()
    await confirm(ctx, "admin_membre", moderation("debannir", membre="80"))
    assert ctx.guild.unban.await_args.args[0].id == 80
    member.voice = NS(channel=ctx.guild.channels[-2])
    await confirm(ctx, "admin_membre", moderation("deplacer_vocal", valeur="Salon"))
    assert member.move_to.await_args.args == (ctx.guild.channels[-1],)


@pytest.mark.asyncio
async def test_roles_and_channel_overwrites_cannot_grant_privileges(ctx):
    add = moderation("ajouter_role", valeur="<@&6>")
    member = ctx.guild.get_member(3)
    _, plan = await prepare_admin(ctx, "admin_membre", add)
    cosmetic = ctx.guild.roles[-1]
    cosmetic.permissions.administrator = True
    with pytest.raises(EvoError):
        await execute_admin(ctx, "admin_membre", plan)
    cosmetic.permissions.administrator = False
    for channel, flag in [(ctx.guild.get_channel(30), "view_channel"), (ctx.channel, "manage_channels")]:
        channel.overwrites_for.return_value = discord.PermissionOverwrite(**{flag: True})
        with pytest.raises(EvoError):
            await execute_admin(ctx, "admin_membre", plan)
        channel.overwrites_for.return_value = discord.PermissionOverwrite()
    member.add_roles.assert_not_awaited()
    await execute_admin(ctx, "admin_membre", plan)
    member.add_roles.assert_awaited_once()
    member.roles.append(cosmetic)
    await confirm(ctx, "admin_membre", moderation("retirer_role", valeur="Bleu"))
    member.remove_roles.assert_awaited_once()
    await confirm(ctx, "admin_role", dict(action="creer", role="Vert", valeur=""))
    assert not ctx.guild.create_role.await_args.kwargs["permissions"].value
    with pytest.raises(EvoError):
        await prepare_admin(ctx, "admin_role", dict(action="renommer", role="Bleu", valeur="Staff"))


@pytest.mark.asyncio
async def test_channel_targets_and_deferred_permission_check(ctx):
    target = ctx.guild.get_channel(20)
    await confirm(ctx, "admin_salon", dict(action="renommer", salon="<#20>", valeur="actus"))
    assert target.edit.await_args.kwargs["name"] == "actus"
    await confirm(ctx, "admin_salon", dict(action="deplacer", salon="sorties", valeur="Raids"))
    assert target.edit.await_args.kwargs["sync_permissions"] is False
    await confirm(ctx, "admin_salon", dict(action="creer_texte", salon="entraide", valeur="Raids"))
    assert ctx.guild.create_text_channel.await_args.kwargs["category"].id == 40
    for protected in ("console", "ici"):
        with pytest.raises(EvoError):
            await prepare_admin(ctx, "admin_salon", dict(action="supprimer", salon=protected, valeur=""))
    _, plan = await prepare_admin(ctx, "admin_salon", dict(action="supprimer", salon="20", valeur=""))
    target.permissions_for.return_value.manage_channels = False
    with pytest.raises(EvoError):
        await execute_admin(ctx, "admin_salon", plan)
    target.delete.assert_not_awaited()
    target.permissions_for.return_value.manage_channels = True
    await execute_admin(ctx, "admin_salon", plan)
    target.delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_publication_without_ping_and_authorized_specific_message(ctx):
    ctx.channel.send.return_value = NS(id=100)
    result = await confirm(ctx, "admin_message", dict(action="publier", salon="ici", message="", texte="@everyone"))
    assert result["id"] == "100"
    assert ctx.channel.send.await_args.kwargs["allowed_mentions"].to_dict()["parse"] == []
    message = NS(id=80, channel=ctx.channel, author=ctx.guild.get_member(3), content="texte",
                 attachments=[], edited_at=None, delete=AsyncMock())
    ctx.channel.fetch_message.return_value = message
    params = dict(action="supprimer", salon="ici", message="https://discord.com/channels/1/10/80", texte="")
    for request in ("", "Supprime le 807"):
        ctx.request_text = request
        with pytest.raises(EvoError):
            await prepare_admin(ctx, "admin_message", params)
    ctx.channel.fetch_message.assert_not_awaited()
    ctx.request_text = "Supprime le 80"
    with pytest.raises(EvoError):
        await prepare_admin(ctx, "admin_message", dict(params, salon="20"))
    _, plan = await prepare_admin(ctx, "admin_message", params)
    message.content = "autre"
    with pytest.raises(EvoError):
        await execute_admin(ctx, "admin_message", plan)
    message.delete.assert_not_awaited()
    await confirm(ctx, "admin_message", params)
    message.delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_timeout_is_not_retried(ctx):
    target = ctx.guild.get_member(3)
    target.kick.side_effect = TimeoutError()
    _, plan = await prepare_admin(ctx, "admin_membre", moderation("expulser"))
    with pytest.raises(EvoError, match="incertain"):
        await execute_admin(ctx, "admin_membre", plan)
    target.kick.assert_awaited_once()


@pytest.mark.asyncio
async def test_private_staff_creation_rechecks_permissions_and_hides_from_default_role(ctx):
    params = dict(action="creer_texte_staff", salon="debrief", valeur="Raids")
    preview, plan = await prepare_admin(ctx, "admin_salon", params)
    assert "Staff (4)" in preview
    ctx.guild.me.guild_permissions.manage_roles = False
    with pytest.raises(EvoError):
        await execute_admin(ctx, "admin_salon", plan)
    ctx.guild.create_text_channel.assert_not_awaited()
    ctx.guild.me.guild_permissions.manage_roles = True
    await execute_admin(ctx, "admin_salon", plan)
    overwrites = ctx.guild.create_text_channel.await_args.kwargs["overwrites"]
    assert overwrites[ctx.guild.default_role].view_channel is False
    assert overwrites[ctx.guild.me].view_channel is True
    assert overwrites[ctx.member.top_role].view_channel is True


@pytest.mark.asyncio
@pytest.mark.parametrize("lock", [True, False])
async def test_lock_changes_only_default_role_write_permission(ctx, lock):
    target = ctx.guild.get_channel(20)
    target.overwrites_for.side_effect = lambda role: discord.PermissionOverwrite(
        send_messages=None if lock else False, attach_files=False,
    )
    action = "verrouiller" if lock else "deverrouiller"
    await confirm(ctx, "admin_salon", dict(action=action, salon="20", valeur=""))
    target.set_permissions.assert_awaited_once()
    assert target.set_permissions.await_args.args == (ctx.guild.default_role,)
    overwrite = target.set_permissions.await_args.kwargs["overwrite"]
    assert overwrite.send_messages is (False if lock else None)
    assert overwrite.attach_files is False


@pytest.mark.asyncio
async def test_real_discord_roles_and_confirmation_with_simulated_http(monkeypatch):
    from discord.ext import commands
    from evo import EvoCog
    from tests_evo.helpers import config
    from utils.evo_operations import Approval, prepare_proposal

    monkeypatch.setenv("EVO_ENABLED", "1")
    monkeypatch.setenv("EVO_STAFF_ROLE_IDS", "21")
    async with commands.Bot(command_prefix="!", intents=discord.Intents.none()) as bot:
        state = bot._connection
        users = {uid: {"id": str(uid), "username": f"user{uid}", "discriminator": "0", "avatar": None,
                       "bot": uid == 150} for uid in (100, 120, 150)}
        state.user = discord.ClientUser(state=state, data=users[150])
        base = discord.Permissions(view_channel=True, read_message_history=True, send_messages=True)
        admin = discord.Permissions(ban_members=True)
        guild = discord.Guild(state=state, data={
            "id": "11", "name": "Guilde", "owner_id": "200",
            "roles": [
                {"id": "11", "name": "@everyone", "position": 0, "permissions": str(base.value)},
                {"id": "21", "name": "Staff", "position": 2, "permissions": str(admin.value)},
                {"id": "31", "name": "Bot", "position": 3, "permissions": str(admin.value)},
            ],
        })
        state._guilds[11] = guild
        records = {}
        for uid, roles in ((100, ["21"]), (120, []), (150, ["31"])):
            records[uid] = {"user": users[uid], "roles": roles, "flags": 0, "joined_at": "2025-01-01T00:00:00+00:00"}
            guild._members[uid] = discord.Member(state=state, guild=guild, data=records[uid])
        guild._channels[10] = discord.TextChannel(state=state, guild=guild, data={
            "id": "10", "name": "general", "type": 0, "position": 0, "permission_overwrites": [],
        })
        monkeypatch.setattr(state.http, "get_member", AsyncMock(side_effect=lambda gid, mid: records[mid]))
        monkeypatch.setattr(state.http, "ban", AsyncMock())
        bot.ensure_evo_leadership = AsyncMock()
        cog = EvoCog(bot)
        cog.config = config(guild_id=11)
        actor = guild.get_member(100)
        tool = cog._context(guild, guild.get_channel(10), actor)
        tool.ephemeral, tool.request_text, tool.trigger_id = True, "Bannis <@120>", 555
        call = {"name": "admin_membre", "arguments": json.dumps(moderation(membre="<@120>"))}
        await prepare_proposal(tool, [call], {s["name"]: s for s in admin_schemas(tool)})
        view = Approval(cog, tool)
        cog._proposals[view.key] = view
        view.message = NS(id=888)
        click = NS(guild_id=11, channel_id=10, message=view.message, user=guild.get_member(120),
                   response=NS(defer=AsyncMock(), send_message=AsyncMock()), edit_original_response=AsyncMock(),
                   followup=NS(send=AsyncMock()))
        await view.decide(click, True)
        state.http.ban.assert_not_awaited()
        click.user = actor
        await view.decide(click, True)
        await view.decide(click, True)
        state.http.ban.assert_awaited_once()
        assert state.http.ban.await_args.args == (120, 11, 0)
        assert "confirmé" in click.edit_original_response.await_args.kwargs["content"]
        click.followup.send.assert_not_awaited()


def access(*changes, role_name="Bleu", channel=""):
    return {"action": "salon" if channel else "role", "role": role_name, "salon": channel,
            "regles": [{"droit": key, "etat": state} for key, state in changes]}


@pytest.mark.asyncio
async def test_role_permissions_restrict_scope_and_preserve_other_bits(ctx):
    role_object = ctx.guild.roles[-1]
    role_object.permissions.attach_files = True
    params = access(("reagir", "autoriser"), ("parler", "autoriser"), ("connecter", "autoriser"))
    preview, plan = await prepare_admin(ctx, "admin_permissions", params)
    assert "reagir" in preview and "parler" in preview and "Bleu (6)" in preview
    assert not role_object.permissions.speak
    await execute_admin(ctx, "admin_permissions", plan)
    updated = role_object.edit.await_args.kwargs["permissions"]
    assert updated == discord.Permissions(attach_files=True, speak=True, connect=True, add_reactions=True)
    assert role_object.permissions == discord.Permissions(attach_files=True)


@pytest.mark.asyncio
async def test_role_channel_permissions_merge_and_clear_only_selected_exceptions(ctx):
    target = ctx.guild.get_channel(20)
    target.overwrites_for.side_effect = lambda r: discord.PermissionOverwrite(
        attach_files=False, add_reactions=True,
    ) if r.id == 6 else discord.PermissionOverwrite()
    await confirm(ctx, "admin_permissions", access(
        ("ecrire", "refuser"), ("voir", "autoriser"), ("reagir", "heriter"), channel="sorties",
    ))
    call = target.set_permissions.await_args
    assert call.args == (ctx.guild.roles[-1],)
    changed = call.kwargs["overwrite"]
    assert changed.attach_files is False and changed.send_messages is False
    assert changed.view_channel is True and changed.add_reactions is None
    await confirm(ctx, "admin_permissions", access(("fichiers", "heriter"), ("reagir", "heriter"), channel="20"))
    assert target.set_permissions.await_args.kwargs["overwrite"] is None


@pytest.mark.asyncio
async def test_sensitive_rights_and_escalation_never_reach_discord(ctx):
    for rule in [
        access(("administrator", "autoriser")),
        access(("manage_roles", "autoriser"), channel="20"),
        access(("ecrire", "heriter")),
        access(("ecrire", "autoriser"), ("ecrire", "refuser")),
        access(("ecrire", "autoriser"), role_name="Staff"),
        access(("ecrire", "refuser"), channel="console"),
        access(("connecter", "autoriser"), channel="20"),
        access(("voir", "refuser"), channel="Raids"),
    ]:
        with pytest.raises(EvoError):
            await prepare_admin(ctx, "admin_permissions", rule)
    ctx.guild.me.guild_permissions.speak = False
    with pytest.raises(EvoError):
        await prepare_admin(ctx, "admin_permissions", access(("parler", "autoriser")))
    ctx.member.roles.append(ctx.guild.roles[-1])
    with pytest.raises(EvoError):
        await prepare_admin(ctx, "admin_permissions", access(("ecrire", "autoriser")))
    ctx.guild.roles[-1].edit.assert_not_awaited()
    ctx.guild.get_channel(20).set_permissions.assert_not_awaited()


@pytest.mark.asyncio
async def test_permissions_rejected_when_live_acl_differs_from_cache(ctx):
    target = ctx.guild.get_channel(20)
    _, plan = await prepare_admin(ctx, "admin_permissions", access(("voir", "refuser"), channel="20"))
    remote = MagicMock(spec=discord.TextChannel)
    remote.id, remote.name = 20, target.name
    remote.overwrites_for.return_value = discord.PermissionOverwrite(send_messages=False)
    ctx.guild.fetch_channel = AsyncMock(return_value=remote)
    with pytest.raises(EvoError, match="droits du salon ont changé"):
        await execute_admin(ctx, "admin_permissions", plan)
    target.set_permissions.assert_not_awaited()
    ctx.guild.fetch_roles.return_value = ctx.guild.roles[:-1]
    with pytest.raises(EvoError, match="rôles ont changé"):
        await execute_admin(ctx, "admin_permissions", plan)


@pytest.mark.asyncio
async def test_private_staff_inventory_is_bounded_nominal_and_rechecked(ctx):
    assert [s["name"] for s in admin_read_schemas(ctx)] == ["etat_discord"]
    ctx.guild.roles.extend(role(i, f"Role {i}", i) for i in range(10, 22))
    listing = await admin_read(ctx, section="roles", recherche="", salon="", page=1)
    assert listing["suite"] and len(listing["roles"]) == 5 and listing["total"] == 16
    assert "Val" not in json.dumps(listing)
    listing = await admin_read(ctx, section="salons", recherche="", salon="", page=1)
    assert {item["id"] for item in listing["salons"]} == {"10", "20", "40", "50", "60"}
    assert admin_read_valid(ctx)
    ctx.guild.get_channel(20).permissions_for.return_value.view_channel = False
    assert not admin_read_valid(ctx)
    ctx.ephemeral = False
    assert not admin_read_schemas(ctx)
    with pytest.raises(EvoError):
        await admin_read(ctx, section="roles", recherche="", salon="", page=1)


@pytest.mark.asyncio
async def test_staff_specific_role_access_does_not_return_members(ctx):
    target = ctx.guild.get_channel(20)
    target.overwrites_for.return_value = discord.PermissionOverwrite(send_messages=False)
    result = await admin_read(ctx, section="acces", recherche="Bleu", salon="20", page=1)
    assert result["exceptions"] == {"send_messages": False}
    assert result["role"] == {"nom": "Bleu", "id": "6"}
    assert ctx.inspected_channels == {20}
    assert "Val" not in json.dumps(result)
    with pytest.raises(EvoError):
        await admin_read(ctx, section="acces", recherche="Bleu", salon="console", page=1)
    ctx.member.roles.clear()
    assert not admin_read_valid(ctx)
