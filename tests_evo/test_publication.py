import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest

from tests_evo.test_discord_info import channel_data, native, overwrite, thread_data
from utils.evo_config import EvoError
from utils.evo_messages import split_messages, utf16_length
from utils.evo_publication import (
    PUBLICATION_READ_EXCLUDED, PUBLICATION_TOOL, PublicationReadContext, execute_publication,
    prepare_publication, publication_read_context, resolve_destination,
)
from utils.evo_tools import EvoTools

pytestmark = pytest.mark.asyncio


@pytest.fixture
def publication(native, monkeypatch):
    native.channels[2]["name"] = "📢annonces📢"
    native.ctx.publication_target = "30"
    native.ctx.request_text = "Rédige un message dans annonce pour annoncer la génération d'images."
    native.ctx.trigger_id = 1001
    native.sent = []
    native.sending = None

    async def get_channel(identifier):
        value = next((row for row in native.channels if int(row["id"]) == identifier), None)
        if value is None:
            raise discord.NotFound(NS(status=404, reason="Not Found"), {"code": 10003, "message": "Unknown Channel"})
        return {**deepcopy(value), "guild_id": "1"}

    async def send(channel, content, **kwargs):
        if native.sending is not None:
            return await native.sending(channel, content, **kwargs)
        native.sent.append((channel, content, kwargs))
        return NS(id=9000 + len(native.sent), channel=channel)

    monkeypatch.setattr(native.http, "get_channel", AsyncMock(side_effect=get_channel))
    monkeypatch.setattr(discord.TextChannel, "send", send)
    monkeypatch.setattr(discord.Thread, "send", send)
    return native


async def prepared(publication, text="Bonjour la guilde !", channel="30"):
    return await prepare_publication(publication.ctx, {"salon": channel, "texte": text})


async def test_publication_schema_is_strict_and_bounded(publication):
    assert PUBLICATION_TOOL["name"] == "publier_message_discord"
    assert PUBLICATION_TOOL["strict"]
    assert PUBLICATION_TOOL["parameters"]["required"] == ["salon", "texte"]
    assert not PUBLICATION_TOOL["parameters"]["additionalProperties"]
    assert PUBLICATION_TOOL["parameters"]["properties"]["texte"]["maxLength"] == 6000


@pytest.mark.parametrize("query", ["30", "<#30>", "annonce", "#annonces", "📢annonces📢", "ANNONCES"])
async def test_destination_resolves_exact_id_name_and_safe_announcement_alias(publication, query):
    channel = await resolve_destination(publication.ctx, query)
    assert isinstance(channel, discord.TextChannel)
    assert channel.id == 30
    assert not publication.sent
    assert channel.guild is not publication.ctx.guild
    assert publication.ctx.guild.get_channel(30).name == "sorties"


async def test_current_conversation_is_an_explicit_destination(publication):
    assert (await resolve_destination(publication.ctx, "ici")).id == 10


@pytest.mark.parametrize("names", [("annonce", "annonces"), ("annonces", "📢 annonces 📢"), ("raid", "RAID")])
async def test_ambiguous_names_never_choose_an_arbitrary_channel(publication, names):
    publication.channels.extend([channel_data(60, names[0]), channel_data(61, names[1])])
    query = "raid" if "raid" in names else "annonce"
    with pytest.raises(EvoError, match="ambigu"):
        await resolve_destination(publication.ctx, query)
    assert not publication.sent


@pytest.mark.parametrize("query", ["", "@Val", "<@2>", "<@&4>", "salon absent", "18446744073709551616"])
async def test_invalid_missing_and_member_destinations_are_rejected(publication, query):
    with pytest.raises(EvoError):
        await resolve_destination(publication.ctx, query)
    assert not publication.sent


async def test_preparation_does_not_send_and_preserves_exact_content(publication):
    body = "📢 **Nouveauté**\n\nBonjour @everyone et <@3>.\nCréez vos images avec Evo."
    preview, plan = await prepared(publication, body)
    assert body in preview
    assert "<#30>" in preview
    assert plan["texte"] == body and plan["target"] == "30"
    assert plan["apercu_fichier"] is False
    assert not publication.sent


async def test_writer_cannot_change_the_user_selected_destination(publication):
    with pytest.raises(EvoError, match="exactement"):
        await prepared(publication, channel="10")
    assert not publication.sent


async def test_destination_must_be_bound_before_preparing(publication):
    del publication.ctx.publication_target
    with pytest.raises(EvoError, match="identifiée"):
        await prepared(publication)
    assert not publication.sent


@pytest.mark.parametrize("body", ["", "   ", "x" * 6001, "😀" * 3001, "Mot\u202edangereux", "mot de passe=aaaaaaaaaaaa"])
async def test_invalid_sensitive_or_oversized_content_is_rejected_without_truncating(publication, body):
    with pytest.raises(EvoError):
        await prepared(publication, body)
    assert not publication.sent


async def test_long_announcement_keeps_complete_preview_and_ordered_parts(publication):
    body = "**Annonce de guilde**\n\n" + "Rendez-vous pour la prochaine sortie, venez nombreux.\n" * 90
    preview, plan = await prepared(publication, body)
    assert plan["apercu_fichier"] is True
    assert plan["texte"] == body.strip()
    assert "Texte intégral" in preview and utf16_length(preview) < 400
    result = await execute_publication(publication.ctx, plan)
    parts = [content for _, content, _ in publication.sent]
    assert parts == split_messages(body)
    assert 2 <= len(parts) <= 4 and all(utf16_length(part) <= 1900 for part in parts)
    assert result["publication_complete"]
    assert result["messages_confirmes"] == len(parts)
    assert result["sources"] == [f"https://discord.com/channels/1/30/{9001+i}" for i in range(len(parts))]
    nonces = [options["nonce"] for _, _, options in publication.sent]
    assert len(set(nonces)) == len(parts)
    assert all(len(value) == 24 for value in nonces)


async def test_execution_posts_in_target_and_returns_the_actual_message_link(publication):
    _, plan = await prepared(publication)
    result = await execute_publication(publication.ctx, plan)
    assert len(publication.sent) == 1
    channel, content, options = publication.sent[0]
    assert channel.id == 30 and content == "Bonjour la guilde !"
    assert options["allowed_mentions"].to_dict() == {"parse": []}
    assert options["suppress_embeds"] is True
    assert result["action_effectuee"] and result["publication_complete"]
    assert result["sources"] == ["https://discord.com/channels/1/30/9001"]
    assert result["sources"][0] in result["message"]


@pytest.mark.parametrize("who,permission", [(2, "view_channel"), (2, "send_messages"), (99, "view_channel"), (99, "send_messages")])
async def test_destination_checks_requester_and_bot_permissions(publication, who, permission):
    value = discord.Permissions(**{permission: True}).value
    publication.channels[2]["permission_overwrites"] = [{"id": str(who), "type": 1, "allow": "0", "deny": str(value)}]
    with pytest.raises(EvoError, match="doivent pouvoir"):
        await prepared(publication)
    assert not publication.sent


async def test_private_destination_is_allowed_only_when_both_members_can_write(publication):
    value = discord.Permissions(view_channel=True, send_messages=True).value
    publication.channels[2]["permission_overwrites"] = [
        {"id": "1", "type": 0, "allow": "0", "deny": str(value)},
        {"id": "2", "type": 1, "allow": str(value), "deny": "0"},
        {"id": "99", "type": 1, "allow": str(value), "deny": "0"},
    ]
    _, plan = await prepared(publication)
    result = await execute_publication(publication.ctx, plan)
    assert result["publication_complete"]
    assert publication.sent[0][0].id == 30


@pytest.mark.parametrize("change", ["role", "permission", "name", "deleted", "owner", "request", "trigger", "text", "target"])
async def test_changes_after_preview_prevent_sending(publication, change):
    _, plan = await prepared(publication)
    if change == "role":
        publication.members[0]["roles"] = ["5"]
    elif change == "permission":
        value = discord.Permissions(send_messages=True).value
        publication.channels[2]["permission_overwrites"] = [{"id": "2", "type": 1, "allow": "0", "deny": str(value)}]
    elif change == "name":
        publication.channels[2]["name"] = "autre-destination"
    elif change == "deleted":
        publication.channels[:] = [row for row in publication.channels if row["id"] != "30"]
    elif change == "owner":
        publication.remote_guild.owner_id = 2
    elif change == "request":
        publication.ctx.request_text = "Autre demande"
    elif change == "trigger":
        publication.ctx.trigger_id += 1
    elif change == "text":
        plan["texte"] = "Texte injecté"
    else:
        plan["target"] = "10"
    try:
        result = await execute_publication(publication.ctx, plan)
    except EvoError:
        result = {"publication_complete": False}
    assert not result["publication_complete"] and not publication.sent


async def test_lost_membership_does_not_use_the_cached_user(publication):
    _, plan = await prepared(publication)
    publication.members[:] = [row for row in publication.members if row["user"]["id"] != "2"]
    result = await execute_publication(publication.ctx, plan)
    assert not result["publication_complete"] and not publication.sent


@pytest.mark.parametrize("kind", [2, 4, 15])
async def test_voice_categories_and_forums_are_not_message_destinations(publication, kind):
    item = channel_data(60, "autre")
    item["type"] = kind
    if kind == 2:
        item.update(bitrate=64000, user_limit=0)
    publication.channels.append(item)
    with pytest.raises(EvoError):
        await resolve_destination(publication.ctx, "60")


async def test_console_is_protected_even_by_configured_uncached_id(publication, monkeypatch):
    monkeypatch.setenv("CHANNEL_CONSOLE_ID", "30")
    with pytest.raises(EvoError, match="stockage"):
        await prepared(publication)
    assert not publication.sent


async def test_timeout_does_not_retry_or_claim_success(publication):
    _, plan = await prepared(publication)
    sender = AsyncMock(side_effect=TimeoutError)
    publication.sending = sender
    result = await execute_publication(publication.ctx, plan)
    assert result["resultat_incertain"] and not result["publication_complete"]
    assert result["messages_confirmes"] == 0
    assert "Vérifie" in result["message"] and result["action_effectuee"] is None
    assert sender.await_count == 1
    again = await execute_publication(publication.ctx, plan)
    assert again == result and sender.await_count == 1


async def test_partial_failure_keeps_receipts_and_never_resends_confirmed_parts(publication):
    _, plan = await prepared(publication, "Une annonce importante et complète.\n" * 130)
    delivered = []

    async def sender(channel, content, **kwargs):
        if delivered:
            raise TimeoutError
        delivered.append(content)
        return NS(id=8888, channel=channel)

    publication.sending = sender
    result = await execute_publication(publication.ctx, plan)
    assert result["resultat_incertain"] and result["action_effectuee"]
    assert not result["publication_complete"] and result["messages_confirmes"] == 1
    assert "partielle" in result["message"]
    assert result["sources"] == ["https://discord.com/channels/1/30/8888"]
    assert len(delivered) == 1
    assert await execute_publication(publication.ctx, plan) == result
    assert len(delivered) == 1


async def test_parallel_confirmations_share_one_execution(publication):
    _, plan = await prepared(publication)
    first, second = await asyncio.gather(execute_publication(publication.ctx, plan), execute_publication(publication.ctx, plan))
    assert first == second and first["publication_complete"]
    assert len(publication.sent) == 1


async def test_nonce_is_stable_across_contexts_and_enforced_by_the_discord_sdk(publication):
    from copy import copy
    from discord.http import handle_message_parameters

    _, plan = await prepared(publication)
    await execute_publication(publication.ctx, plan)
    first_nonce = publication.sent[0][2]["nonce"]
    other = copy(publication.ctx)
    other._publication_executions = {}
    await execute_publication(other, plan)
    assert publication.sent[1][2]["nonce"] == first_nonce
    with handle_message_parameters(content=plan["texte"], nonce=first_nonce) as parameters:
        assert parameters.payload["enforce_nonce"] is True
        assert parameters.payload["nonce"] == first_nonce


async def test_permission_revocation_between_parts_preserves_the_first_receipt(publication):
    _, plan = await prepared(publication, "Une annonce importante et complète.\n" * 130)
    sender = AsyncMock()

    async def revoke(channel, content, **kwargs):
        value = discord.Permissions(send_messages=True).value
        publication.channels[2]["permission_overwrites"] = [{"id": "2", "type": 1, "allow": "0", "deny": str(value)}]
        return NS(id=8888, channel=channel)

    sender.side_effect = revoke
    publication.sending = sender
    result = await execute_publication(publication.ctx, plan)
    assert sender.await_count == 1
    assert not result["publication_complete"] and not result["resultat_incertain"]
    assert result["messages_confirmes"] == 1 and result["sources"] == ["https://discord.com/channels/1/30/8888"]
    assert "partielle" in result["message"]


async def test_cancellation_keeps_confirmed_parts_and_blocks_a_second_execution(publication):
    _, plan = await prepared(publication, "Une annonce importante et complète.\n" * 130)
    second_started = asyncio.Event()
    sends = 0

    async def blocked(channel, content, **kwargs):
        nonlocal sends
        sends += 1
        if sends == 1:
            return NS(id=8888, channel=channel)
        second_started.set()
        await asyncio.Event().wait()

    publication.sending = blocked
    task = asyncio.create_task(execute_publication(publication.ctx, plan))
    await second_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    result = await execute_publication(publication.ctx, plan)
    assert result["resultat_incertain"] and not result["publication_complete"]
    assert result["sources"] == ["https://discord.com/channels/1/30/8888"]
    assert result["messages_confirmes"] == 1 and sends == 2


async def test_verification_failure_never_uses_cached_permissions(publication):
    _, plan = await prepared(publication)
    publication.http.get_roles.side_effect = TimeoutError
    result = await execute_publication(publication.ctx, plan)
    assert result["action_effectuee"] is False and not result["resultat_incertain"]
    assert not result["publication_complete"] and not publication.sent


async def test_forbidden_send_is_not_retried(publication):
    _, plan = await prepared(publication)
    publication.sending = AsyncMock(side_effect=discord.Forbidden(NS(status=403, reason="Forbidden"), {"code": 50013}))
    result = await execute_publication(publication.ctx, plan)
    assert result["action_effectuee"] is False and not result["resultat_incertain"]
    assert publication.sending.await_count == 1 and not result["publication_complete"]


async def test_invalid_receipt_cannot_be_reported_as_success(publication):
    _, plan = await prepared(publication)
    publication.sending = AsyncMock(return_value=NS(id=8888, channel=NS(id=10)))
    result = await execute_publication(publication.ctx, plan)
    assert result["resultat_incertain"] and not result["publication_complete"]
    assert not result["sources"]


@pytest.mark.parametrize("private", [False, True])
async def test_thread_destinations_require_thread_permissions_and_membership(publication, monkeypatch, private):
    publication.roles[0]["permissions"] = str(discord.Permissions(
        view_channel=True, send_messages=True, send_messages_in_threads=True, read_message_history=True,
    ).value)
    item = thread_data(private=private)
    publication.channels.append(item)

    async def thread_member(thread_id, member_id):
        return {"id": str(thread_id), "user_id": str(member_id),
                "join_timestamp": "2026-01-01T00:00:00+00:00", "flags": 0}

    fetch = AsyncMock(side_effect=thread_member)
    monkeypatch.setattr(publication.http, "get_thread_member", fetch)
    publication.ctx.publication_target = "50"
    _, plan = await prepared(publication, channel="50")
    result = await execute_publication(publication.ctx, plan)
    assert result["publication_complete"] and publication.sent[0][0].id == 50
    if private:
        assert {call.args[1] for call in fetch.await_args_list} == {2, 99}
    else:
        fetch.assert_not_awaited()


@pytest.mark.parametrize("state", ["archived", "locked", "membership"])
async def test_inaccessible_threads_never_receive_a_message(publication, monkeypatch, state):
    publication.roles[0]["permissions"] = str(discord.Permissions.all().value)
    item = thread_data(private=True)
    publication.channels.append(item)
    if state in {"archived", "locked"}:
        item["thread_metadata"][state] = True
    fetch = AsyncMock(side_effect=discord.NotFound(NS(status=404, reason="Not Found"), {"code": 10007}))
    monkeypatch.setattr(publication.http, "get_thread_member", fetch)
    publication.ctx.publication_target = "50"
    with pytest.raises(EvoError):
        await prepared(publication, channel="50")
    assert not publication.sent


async def test_publication_cannot_mutate_the_shared_permission_cache(publication):
    cached_roles = publication.ctx.guild._roles.copy()
    cached_members = publication.ctx.guild._members.copy()
    cached_channels = publication.ctx.guild._channels.copy()
    _, plan = await prepared(publication)
    await execute_publication(publication.ctx, plan)
    assert publication.ctx.guild._roles == cached_roles
    assert publication.ctx.guild._members == cached_members
    assert publication.ctx.guild._channels == cached_channels


async def test_publication_read_exclusions_remove_private_or_untracked_readers():
    assert PUBLICATION_READ_EXCLUDED == {
        "membre", "conversation_salon", "ma_session_fm", "salon_discord", "salons_discord",
    }


async def test_publication_read_context_starts_without_private_memory_or_receipts(publication):
    origin = publication.ctx
    origin.ephemeral = True
    origin.sources.add("https://discord.com/channels/1/20/123")
    origin.conversation_brief = {"sujet": "privé"}
    origin.action_receipt = {"action_effectuee": True}
    origin.before_publish = lambda: None
    origin.digest_channels.add(20)
    origin._native_read_channels = {20: ("privé",)}
    origin.job_directory = object()
    origin.web_sources.add("https://example.com/")
    read = publication_read_context(origin)
    assert isinstance(read, PublicationReadContext) and read.ephemeral is False
    assert (read.bot, read.guild, read.channel, read.member, read.config) == (
        origin.bot, origin.guild, origin.channel, origin.member, origin.config,
    )
    assert read.request_text == origin.request_text and read.trigger_id == origin.trigger_id
    assert not read.sources and read.sources is not origin.sources
    assert not read.conversation_brief and not read.web_sources and not read.digest_channels
    assert not getattr(read, "_native_read_channels", {}) and not read._publication_read_channels
    assert read.action_receipt is read.before_publish is read.job_directory is None
    assert read.proposal is read.origin_message is read.interaction is None
    assert read.publication_target == ""


async def test_publication_reader_registers_public_current_and_other_channels(publication):
    read = publication_read_context(publication.ctx)
    assert read.readable_here(read.channel)
    assert read.readable_here(read.guild.get_channel(30))
    assert read._publication_read_channels == {10, 30}
    read.validate_sources()
    assert not publication.sent
    publication.http.get_member.assert_not_awaited()


async def test_private_current_channel_cannot_supply_a_publication(publication):
    ctx = publication.ctx
    data = channel_data(20, "staff", [overwrite(1, deny=True),
                                     overwrite(2, allow=True, kind=1), overwrite(99, allow=True, kind=1)])
    channel = discord.TextChannel(state=publication.state, guild=ctx.guild, data=data)
    ctx.guild._channels[channel.id] = channel
    ctx.channel = channel
    ctx.config = replace(ctx.config, channel_ids=frozenset())
    assert ctx.readable_here(channel)
    read = publication_read_context(ctx)
    assert not read.readable_here(channel)
    assert not read._publication_read_channels
    read.validate_sources()


@pytest.mark.parametrize("identifier,kind", [(5, 0), (3, 1), (555, 0), (777, 1)])
async def test_publication_reader_refuses_any_visibility_deny_including_uncached_targets(publication, identifier, kind):
    ctx = publication.ctx
    data = channel_data(30, "annonces", [overwrite(identifier, deny=True, kind=kind)])
    channel = discord.TextChannel(state=publication.state, guild=ctx.guild, data=data)
    ctx.guild._channels[channel.id] = channel
    assert channel.permissions_for(ctx.guild.default_role).view_channel
    assert channel.permissions_for(ctx.member).view_channel
    assert channel.permissions_for(ctx.guild.me).view_channel
    read = publication_read_context(ctx)
    assert not read.readable_here(channel)
    assert not read._publication_read_channels


@pytest.mark.parametrize("private", [False, True])
async def test_publication_reader_accepts_only_public_threads(publication, private):
    ctx = publication.ctx
    channel = discord.Thread(guild=ctx.guild, state=publication.state, data=thread_data(private=private))
    ctx.guild._threads[channel.id] = channel
    read = publication_read_context(ctx)
    assert read.readable_here(channel) is (not private)
    assert read._publication_read_channels == (set() if private else {50})
    read.validate_sources()


@pytest.mark.parametrize("configured", [False, True])
async def test_publication_reader_never_uses_console(publication, monkeypatch, configured):
    if configured:
        monkeypatch.setenv("CHANNEL_CONSOLE_ID", "30")
    read = publication_read_context(publication.ctx)
    assert not read.readable_here(read.guild.get_channel(30 if configured else 40))
    assert not read._publication_read_channels


async def test_publication_reader_rechecks_current_cache_and_refuses_stale_channel(publication):
    read = publication_read_context(publication.ctx)
    previous = read.guild.get_channel(30)
    assert read.readable_here(previous)
    data = channel_data(30, "annonces", [overwrite(5, deny=True)])
    read.guild._channels[30] = discord.TextChannel(state=publication.state, guild=read.guild, data=data)
    assert not read.readable_here(previous)
    with pytest.raises(EvoError, match="visibilité"):
        read.validate_sources()


async def test_publication_reader_fails_when_a_used_source_is_deleted(publication):
    read = publication_read_context(publication.ctx)
    assert read.readable_here(read.channel)
    del read.guild._channels[read.channel.id]
    with pytest.raises(EvoError, match="visibilité"):
        read.validate_sources()


async def test_publication_reader_rejects_a_switch_to_private_mode(publication):
    read = publication_read_context(publication.ctx)
    read.ephemeral = True
    with pytest.raises(EvoError, match="publiques"):
        read.validate_sources()


async def test_publication_reader_keeps_existing_digest_permission_guards(publication):
    read = publication_read_context(publication.ctx)
    read.digest_channels.add(10)
    read.validate_sources()
    rule = {"id": "1", "type": 0, "allow": "0",
            "deny": str(discord.Permissions(read_message_history=True).value)}
    data = channel_data(10, "general", [rule])
    read.guild._channels[10] = discord.TextChannel(state=publication.state, guild=read.guild, data=data)
    with pytest.raises(EvoError, match="droits de lecture"):
        read.validate_sources()


async def test_publication_reader_keeps_existing_native_permission_guards(publication):
    read = publication_read_context(publication.ctx)
    read._native_read_channels = {30: None}
    with pytest.raises(EvoError, match="lecture Discord"):
        read.validate_sources()


async def test_activity_reading_excludes_private_origin_and_tracks_public_sources(publication):
    ctx = publication.ctx
    data = channel_data(20, "staff", [overwrite(1, deny=True),
                                     overwrite(2, allow=True, kind=1), overwrite(99, allow=True, kind=1)])
    ctx.guild._channels[20] = discord.TextChannel(state=publication.state, guild=ctx.guild, data=data)
    ctx.channel = ctx.guild.get_channel(20)
    ctx.config = replace(ctx.config, channel_ids=frozenset())
    starts = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    events = {str(identifier): {"channel_id": identifier, "message_id": 987 + identifier,
                               "starts_at": starts, "titre": f"Sortie {identifier}", "participants": []}
              for identifier in (20, 30)}
    activities = NS(initialized=True, events_for_guild=lambda identifier: events)
    ctx.bot.get_cog = lambda name: activities if name == "ActiviteCog" else None
    read = publication_read_context(ctx)
    result = await EvoTools().do_activites(read, "", 7)
    assert [row["titre"] for row in result["activites"]] == ["Sortie 30"]
    assert read._publication_read_channels == {30}
    read.validate_sources()
    changed = channel_data(30, "sorties", [overwrite(5, deny=True)])
    ctx.guild._channels[30] = discord.TextChannel(state=publication.state, guild=ctx.guild, data=changed)
    with pytest.raises(EvoError, match="visibilité"):
        read.validate_sources()
