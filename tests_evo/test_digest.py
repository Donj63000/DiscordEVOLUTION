import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests_evo.helpers import Channel, Guild, config, context
from utils import evo_digest
from utils.evo_config import EvoError
from utils.evo_digest import digest_channels, digest_valid, guild_digest, read_discord_message
from utils.evo_safety import json_text


def message(identifier, content, *, age=1, bot=False, pinned=False, webhook=None):
    return NS(id=identifier, content=content, pinned=pinned, author=NS(display_name="Val", bot=bot),
              created_at=datetime.now(timezone.utc) - timedelta(hours=age), webhook_id=webhook)


def history(channel, *messages, error=None, before_end=None):
    channel.queries = []

    async def read(**kwargs):
        channel.queries.append(kwargs)
        if error:
            raise error
        available = sorted(messages, key=lambda item: item.id, reverse=True)
        if isinstance(kwargs.get("before"), discord.Object):
            available = [item for item in available if item.id < kwargs["before"].id]
        for item in available[:kwargs["limit"]]:
            yield item
        if before_end:
            before_end()

    channel.history = read
    return channel


def setup_ctx(**kwargs):
    ctx = context(config(**{"channel_ids": frozenset(), **kwargs}))
    for channel in ctx.guild.text_channels:
        history(channel)
    return ctx


@pytest.mark.asyncio
async def test_public_digest_limits_time_metadata_and_sources():
    ctx = setup_ctx()
    ctx.trigger_id = 901
    history(ctx.channel, message(901, "demande"), message(902, "hors période", age=75),
            message(903, "bot interne", bot=True), message(904, "webhook", webhook=55),
            message(905, "Tournoi à 19h ! sk-" + "A" * 20 + " https://example.org/cle <@200>"))
    staff = history(ctx.guild.get_channel(20), message(906, "enquête"))
    sorties = history(ctx.guild.get_channel(30), message(907, "Sortie de vendredi confirmée", age=70))
    result = await guild_digest(ctx)
    assert not staff.queries
    assert len(ctx.channel.queries) == len(sorties.queries) == 1
    assert sorties.queries[0]["oldest_first"] is False
    assert sorties.queries[0]["before"] - sorties.queries[0]["after"] == timedelta(days=3)
    assert ctx.digest_channels == {10, 30}
    assert result["couverture"]["salons_lus"] == 2
    assert result["couverture"]["extraits"] == 2
    assert [row["salon"] for row in result["messages"]] == ["sorties", "general"]
    assert ctx.sources == {"https://discord.com/channels/1/30/907", "https://discord.com/channels/1/10/905"}
    assert "[secret retiré]" in result["messages"][1]["texte"]
    assert all(value not in json_text(result) for value in ("enquête", "<@200>", "example.org", "sk-"))
    assert "2/2" in ctx.digest_report
    assert digest_valid(ctx)
    with pytest.raises(EvoError, match="seul relevé"):
        await guild_digest(ctx)
    assert len(sorties.queries) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("forbidden", [2, 99, "history", "server", "console", "log", "nsfw", "override"])
async def test_unreadable_sources_never_scanned_or_named(forbidden, monkeypatch):
    ctx = setup_ctx()
    source = history(ctx.guild.get_channel(30), message(801, "sensible"))
    if forbidden in {2, 99}:
        source.denied.add(forbidden)
    elif forbidden == "history":
        source.history_allowed = False
    elif forbidden == "server":
        source.guild = Guild(2)
    elif forbidden == "console":
        monkeypatch.setenv("CHANNEL_CONSOLE_ID", str(source.id))
    elif forbidden == "log":
        source.name = "mod-logs"
    elif forbidden == "nsfw":
        source.is_nsfw = lambda: True
    elif forbidden == "override":
        source.overwrites = {77: discord.PermissionOverwrite(read_message_history=False)}
    with pytest.raises(EvoError, match="non accessible"):
        await guild_digest(ctx, salon="<#30>")
    result = await guild_digest(ctx)
    assert not source.queries
    assert "sensible" not in json_text(result)
    assert ctx.digest_channels == {10}


@pytest.mark.asyncio
async def test_ephemeral_and_permissions_are_both_required():
    ctx = setup_ctx()
    ctx.ephemeral = True
    staff = history(ctx.guild.get_channel(20), message(501, "Débat interne"))
    denied = history(ctx.guild.get_channel(30), message(502, "privé"))
    denied.denied.add(ctx.member.id)
    result = await guild_digest(ctx)
    assert result["messages"][0]["texte"] == "Débat interne"
    assert not denied.queries
    assert digest_valid(ctx)
    ctx.ephemeral = False
    assert not digest_valid(ctx)
    ctx.ephemeral = True
    staff.denied.add(ctx.member.id)
    assert not digest_valid(ctx)


@pytest.mark.asyncio
async def test_midflight_revocation_prevents_disclosure():
    ctx = setup_ctx()
    source = ctx.guild.get_channel(30)
    history(source, message(302, "projet secret"), before_end=lambda: source.denied.add(ctx.member.id))
    with pytest.raises(EvoError, match="changé"):
        await guild_digest(ctx)
    assert not ctx.sources
    assert not digest_valid(ctx)


def thread(ctx, identifier, parent, *, private=False, archived=False):
    channel = MagicMock(spec=discord.Thread)
    channel.id, channel.parent, channel.guild = identifier, parent, ctx.guild
    channel.name = f"fil-{identifier}"
    channel.permissions_for.side_effect = parent.permissions_for
    channel.archived = archived
    channel.is_private.return_value = private
    channel.last_message_id = identifier
    return history(channel, message(identifier + 100, "Discussion du fil"))


@pytest.mark.asyncio
async def test_both_allowlists_apply_to_threads_but_never_override_console(monkeypatch):
    ctx = setup_ctx(history_channels=frozenset({10, 30}), channel_ids=frozenset({10, 30}))
    ctx.ephemeral = True
    parent = ctx.channel
    monkeypatch.setenv("CHANNEL_CONSOLE_ID", "30")
    ctx.guild.threads = [
        thread(ctx, 40, parent), thread(ctx, 41, parent, private=True),
        thread(ctx, 42, ctx.guild.get_channel(30)), thread(ctx, 43, parent, archived=True),
        thread(ctx, 44, ctx.guild.get_channel(20)),
    ]
    result = await guild_digest(ctx)
    assert ctx.digest_channels == {10, 40}
    assert all(not ch.queries for ch in ctx.guild.threads[1:])
    assert result["messages"][0]["salon"] == "fil-40"
    ctx.guild.threads = []
    assert not digest_valid(ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("restrictions", [
    {"history_channels": frozenset({10})}, {"channel_ids": frozenset({10})},
])
async def test_configured_restrictions_narrow_scope(restrictions):
    ctx = setup_ctx(**restrictions)
    assert digest_channels(ctx) == [ctx.channel]
    await guild_digest(ctx)
    assert not ctx.guild.get_channel(30).queries


@pytest.mark.asyncio
async def test_failed_sources_not_reported_as_empty_history():
    ctx = setup_ctx()
    history(ctx.channel, error=TimeoutError())
    result = await guild_digest(ctx)
    assert result["couverture"]["salons_en_echec"] == 1
    assert result["couverture"]["salons_lus"] == 1
    assert "1/2" in ctx.digest_report
    ctx = setup_ctx()
    history(ctx.channel, error=OSError())
    with pytest.raises(EvoError, match="échoué"):
        await guild_digest(ctx, salon="general")


@pytest.mark.asyncio
async def test_search_is_accent_insensitive_and_channel_must_be_unique():
    ctx = setup_ctx()
    channel = history(ctx.guild.get_channel(30), message(1, "Donjon BR"),
                      message(2, "texte " * 50 + "Événement reporté à demain"))
    channel.name = "général"
    with pytest.raises(EvoError, match="ambigu"):
        await guild_digest(ctx, salon="general")
    result = await guild_digest(ctx, recherche="evenement reporte", salon="<#30>")
    assert len(result["messages"]) == 1
    assert "Événement reporté" in result["messages"][0]["texte"]
    assert not ctx.channel.queries


@pytest.mark.asyncio
async def test_budget_prioritizes_channel_diversity_and_pinned_messages():
    ctx = setup_ctx()
    history(ctx.channel, *(message(i + 1000, "🎲" * 399, pinned=i == 90) for i in range(150)))
    history(ctx.guild.get_channel(30), message(2011, "Démonstration"))
    result = await guild_digest(ctx)
    assert len(json_text(result).encode()) <= 9500
    assert result["couverture"]["messages_lus"] == 151
    assert result["couverture"]["salons_au_plafond"] == 0
    assert result["couverture"]["parcours_complet"]
    assert result["couverture"]["extraits"] < 101
    assert {"https://discord.com/channels/1/10/1090", "https://discord.com/channels/1/30/2011"} <= ctx.sources


@pytest.mark.asyncio
async def test_bounded_concurrency_with_partial_timeout(monkeypatch):
    ctx = setup_ctx()
    monkeypatch.setattr(evo_digest, "_WINDOW_SECONDS", 0.2)
    monkeypatch.setattr(evo_digest, "_MAX_CHANNELS", 12)
    active = peak = 0

    async def stalled(**kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.Event().wait()
            yield message(101, "Inaccessible")
        finally:
            active -= 1

    for i in range(40, 70):
        channel = Channel(ctx.guild, i, f"c-{i}")
        channel.history = stalled
        ctx.guild.text_channels.append(channel)
    result = await guild_digest(ctx)
    assert active == 0
    assert peak == 4
    assert result["couverture"]["salons_non_parcourus"] == 30


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [{"jours": 0}, {"jours": True}, {"jours": 31}, {"recherche": "🎲"},
                                    {"recherche": "x" * 121}, {"salon": "x" * 101}])
async def test_invalid_request_does_not_broaden_scope(kwargs):
    ctx = setup_ctx()
    with pytest.raises(EvoError):
        await guild_digest(ctx, **kwargs)
    assert not any(c.queries for c in ctx.guild.text_channels)


@pytest.mark.asyncio
async def test_revocation_in_queue_blocks_read_before_contacting_discord(monkeypatch):
    ctx = setup_ctx()
    monkeypatch.setattr(evo_digest, "_WORKERS", 1)
    pending = ctx.guild.get_channel(30)
    history(ctx.channel, before_end=lambda: pending.denied.add(ctx.member.id))
    result = await guild_digest(ctx)
    assert not pending.queries
    assert result["couverture"]["salons_en_echec"] == 1
    assert result["couverture"]["salons_lus"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,field", [
    (discord.VoiceChannel, "voice_channels"), (discord.StageChannel, "stage_channels"),
])
async def test_voice_chat_needs_connect_for_requester_and_bot(kind, field):
    ctx = setup_ctx()
    voice = MagicMock(spec=kind)
    voice.name, voice.guild, voice.id, voice.last_message_id = "vocal", ctx.guild, 71, 801
    voice.overwrites = {}
    voice.is_nsfw.return_value = False
    setattr(ctx.guild, field, [history(voice, message(801, "Message écrit dans le vocal"))])
    allowed = {ctx.member.id, ctx.guild.default_role.id}
    voice.permissions_for.side_effect = lambda subject: discord.Permissions(
        view_channel=True, read_message_history=True, connect=subject.id in allowed,
    )
    assert voice not in digest_channels(ctx)
    allowed.add(ctx.guild.me.id)
    result = await guild_digest(ctx, salon="vocal")
    assert result["messages"][0]["texte"] == "Message écrit dans le vocal"
    allowed.remove(ctx.member.id)
    assert not digest_valid(ctx)


@pytest.mark.asyncio
async def test_disabled_content_intent_stops_before_reads():
    ctx = setup_ctx()
    ctx.bot.intents = discord.Intents.none()
    with pytest.raises(EvoError, match="désactivée"):
        await guild_digest(ctx)
    assert all(not c.queries for c in ctx.guild.text_channels)


@pytest.mark.asyncio
async def test_discord_recap_tool_keeps_verified_sources_and_rechecks_before_publication():
    from utils.evo_operations import digest_answer, discord_read, operations, private_by_default
    from utils.evo_safety import parse_arguments

    ctx = setup_ctx()
    question = "Quoi de neuf en ce moment ?"
    ctx.ephemeral = private_by_default(ctx, question)
    assert ctx.ephemeral
    tool, = operations(ctx, question)
    assert tool["name"] == "actualites_discord"
    args = parse_arguments('{"jours":3,"recherche":"","salon":""}', tool["parameters"])
    staff = history(ctx.guild.get_channel(20), message(711, "Calendrier de décembre confirmé"))
    result = await discord_read(ctx, tool["name"], args)
    rendered = digest_answer(ctx, result, "Le calendrier de décembre est confirmé.")
    assert "https://discord.com/channels/1/20/711" in rendered
    assert ctx.digest_report in rendered
    staff.history_allowed = False
    with pytest.raises(EvoError, match="droits"):
        digest_answer(ctx, result, "Le calendrier de décembre est confirmé.")


@pytest.mark.asyncio
async def test_channel_inventory_uses_the_same_visibility_and_validation():
    from utils.evo_operations import check_sources, discord_read

    ctx = setup_ctx()
    result = await discord_read(ctx, "plan_discord", {"recherche": "", "page": 1})
    assert {c["id"] for c in result["salons"]} == {"10", "30"}
    assert all(not c.queries for c in ctx.guild.text_channels)
    ctx.guild.get_channel(30).public = False
    with pytest.raises(EvoError, match="droits"):
        check_sources(ctx)


def private_context(*, manager):
    ctx = setup_ctx()
    ctx.ephemeral = True
    current = thread(ctx, 61, ctx.channel, private=True)
    current.parent_id = ctx.channel.id
    current.permissions_for.side_effect = None
    current.permissions_for.return_value = discord.Permissions(
        view_channel=True, read_message_history=True, send_messages_in_threads=True, manage_threads=manager,
    )
    current.fetch_member.side_effect = lambda identifier: NS(id=identifier)
    other = thread(ctx, 62, ctx.channel, private=True)
    ctx.channel = current
    ctx.guild.threads = [current, other]
    return ctx


@pytest.mark.asyncio
@pytest.mark.parametrize("manager", (False, True))
async def test_current_private_thread_requires_membership_for_both_parties_even_for_managers(manager):
    ctx = private_context(manager=manager)
    current, other = ctx.guild.threads
    result = await guild_digest(ctx)
    assert [r["salon"] for r in result["messages"]] == ["fil-61"]
    assert not other.queries
    other.fetch_member.assert_not_awaited()
    assert {call.args[0] for call in current.fetch_member.await_args_list} == {ctx.member.id, ctx.guild.me.id}
    assert digest_valid(ctx)
    current.fetch_member.side_effect = TimeoutError()
    with pytest.raises(EvoError, match="fil privé"):
        await ctx.ensure_access()
    ctx.ephemeral = False
    assert not digest_valid(ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [2, 99])
async def test_absent_private_thread_member_stops_before_any_history_read(missing):
    ctx = private_context(manager=True)
    ctx.channel.fetch_member.side_effect = lambda identifier: NS(id=-1 if identifier == missing else identifier)
    with pytest.raises(EvoError, match="fil privé"):
        await guild_digest(ctx)
    assert not any(c.queries for c in ctx.guild.text_channels + ctx.guild.threads)


@pytest.mark.asyncio
async def test_public_response_in_private_thread_never_reads_its_messages():
    ctx = private_context(manager=False)
    ctx.ephemeral = False
    result = await guild_digest(ctx)
    assert not result["messages"]
    assert not any(c.queries for c in ctx.guild.threads)


@pytest.mark.asyncio
async def test_search_reads_beyond_the_first_hundred_messages():
    ctx = setup_ctx()
    history(ctx.channel, *(message(2000 - i, "Projet retrouvé" if i == 124 else "Conversation récente")
                           for i in range(125)))
    result = await guild_digest(ctx, salon="general", recherche="projet retrouve")
    assert [row["texte"] for row in result["messages"]] == ["Projet retrouvé"]
    assert result["couverture"]["messages_lus"] == 125
    assert result["couverture"]["parcours_complet"]
    assert len(ctx.channel.queries) == 2
    assert ctx.channel.queries[1]["before"].id == 1901
    assert ctx.channel.queries[1]["after"] == ctx.channel.queries[0]["after"]


@pytest.mark.asyncio
async def test_search_cap_cannot_be_reported_as_proof_of_absence():
    ctx = setup_ctx()
    history(ctx.channel, *(message(2000 - i, "Projet recherché" if i == 510 else "Discussion")
                           for i in range(520)))
    result = await guild_digest(ctx, salon="general", recherche="projet")
    assert not result["messages"]
    assert len(ctx.channel.queries) == 5
    assert result["couverture"]["messages_lus"] == 500
    assert result["couverture"]["salons_au_plafond"] == 1
    assert result["couverture"]["salons_partiels"] == 1
    assert not result["couverture"]["parcours_complet"]
    assert "aucune conclusion d'absence" in ctx.digest_report


@pytest.mark.asyncio
async def test_page_timeout_keeps_the_messages_already_read():
    ctx = setup_ctx()
    calls = []

    async def read(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            for i in range(100):
                yield message(2000 - i, "Discussion")
        else:
            yield message(1900, "Projet confirmé")
            raise TimeoutError()

    ctx.channel.history = read
    result = await guild_digest(ctx, salon="general", recherche="projet")
    assert result["messages"][0]["texte"] == "Projet confirmé"
    assert result["couverture"]["messages_lus"] == 101
    assert result["couverture"]["salons_en_echec"] == 0
    assert result["couverture"]["salons_en_echec_partiel"] == 1
    assert not result["couverture"]["parcours_complet"]


@pytest.mark.asyncio
async def test_global_timeout_keeps_an_unfinished_page(monkeypatch):
    ctx = setup_ctx()
    monkeypatch.setattr(evo_digest, "_WINDOW_SECONDS", 0.02)
    closed = []

    async def read(**kwargs):
        try:
            yield message(800, "Projet confirmé")
            await asyncio.Event().wait()
        finally:
            closed.append(True)

    ctx.channel.history = read
    result = await guild_digest(ctx, salon="general")
    assert closed == [True]
    assert result["couverture"]["messages_lus"] == 1
    assert result["couverture"]["salons_partiels"] == 1
    assert not result["couverture"]["parcours_complet"]


@pytest.mark.asyncio
async def test_pagination_gives_other_channels_a_turn(monkeypatch):
    ctx = setup_ctx()
    monkeypatch.setattr(evo_digest, "_WORKERS", 1)
    order = []
    history(ctx.channel, *(message(2000 - i, "Discussion") for i in range(150)))

    def traced(channel):
        original = channel.history

        async def read(**kwargs):
            order.append(channel.id)
            async for row in original(**kwargs):
                yield row

        channel.history = read

    traced(ctx.channel)
    traced(ctx.guild.get_channel(30))
    await guild_digest(ctx)
    assert order == [10, 30, 10]


@pytest.mark.asyncio
async def test_channel_inventory_does_not_consume_the_history_read():
    from utils.evo_operations import discord_read

    ctx = setup_ctx()
    history(ctx.channel, message(800, "Projet confirmé"))
    await discord_read(ctx, "plan_discord", {"recherche": "", "page": 1})
    result = await guild_digest(ctx, salon="general")
    assert result["messages"][0]["texte"] == "Projet confirmé"


@pytest.mark.asyncio
async def test_targeted_search_can_cover_a_year():
    ctx = setup_ctx()
    history(ctx.channel, message(800, "Projet ancien", age=24 * 180))
    result = await guild_digest(ctx, jours=365, salon="general", recherche="projet")
    assert result["messages"][0]["texte"] == "Projet ancien"
    query = ctx.channel.queries[0]
    assert query["before"] - query["after"] == timedelta(days=365)


@pytest.mark.asyncio
async def test_exact_message_reads_old_bot_content_and_embeds_without_history_scan():
    ctx = setup_ctx()
    item = message(800, "Texte ancien " * 30 + "https://example.org/secret", age=24 * 500, bot=True)
    item.embeds = [discord.Embed(title="Annonce", description="Détail confirmé")]
    item.attachments = [NS(filename="image.png")]
    ctx.channel.fetch_message = AsyncMock(return_value=item)
    result = await read_discord_message(ctx, "https://ptb.discord.com/channels/1/10/800")
    row, = result["messages"]
    assert "Détail confirmé" in row["texte"]
    assert len(row["texte"]) > 200
    assert row["pieces_jointes"] == 1
    assert "example.org" not in row["texte"]
    assert row["source"] == "https://discord.com/channels/1/10/800"
    assert ctx.sources == {row["source"]}
    ctx.channel.fetch_message.assert_awaited_once_with(800)
    assert not any(channel.queries for channel in ctx.guild.text_channels)


@pytest.mark.asyncio
@pytest.mark.parametrize("lien", [
    "https://example.org/channels/1/10/800", "https://discord.com/channels/2/10/800",
    "https://discord.com/channels/@me/10/800", "https://discord.com/channels/1/10/0",
    "https://discord.com/channels/1/10/18446744073709551616",
    "https://discord.com/channels/1/10/800?redirect=example.org",
])
async def test_invalid_message_links_do_not_contact_discord(lien):
    ctx = setup_ctx()
    ctx.channel.fetch_message = AsyncMock()
    with pytest.raises(EvoError):
        await read_discord_message(ctx, lien)
    ctx.channel.fetch_message.assert_not_awaited()
    assert not ctx.sources


@pytest.mark.asyncio
@pytest.mark.parametrize("denied", ["public", 2, 99])
async def test_exact_message_requires_shared_permissions_and_private_response(denied):
    ctx = setup_ctx()
    source = ctx.guild.get_channel(20)
    source.fetch_message = AsyncMock(return_value=message(800, "Interne"))
    ctx.ephemeral = denied != "public"
    if denied != "public":
        source.denied.add(denied)
    with pytest.raises(EvoError, match="non accessible"):
        await read_discord_message(ctx, "https://discord.com/channels/1/20/800")
    source.fetch_message.assert_not_awaited()
    assert not ctx.sources


@pytest.mark.asyncio
async def test_exact_private_message_can_be_read_ephemerally():
    ctx = setup_ctx()
    ctx.ephemeral = True
    source = ctx.guild.get_channel(20)
    source.fetch_message = AsyncMock(return_value=message(800, "Interne"))
    result = await read_discord_message(ctx, "https://discord.com/channels/1/20/800")
    assert result["messages"][0]["texte"] == "Interne"
    assert digest_valid(ctx)
    ctx.ephemeral = False
    assert not digest_valid(ctx)


@pytest.mark.asyncio
async def test_exact_message_revocation_blocks_source_registration():
    ctx = setup_ctx()
    source = ctx.guild.get_channel(30)

    async def fetch(identifier):
        source.denied.add(ctx.member.id)
        return message(identifier, "Confidentiel")

    source.fetch_message = fetch
    with pytest.raises(EvoError, match="changé"):
        await read_discord_message(ctx, "https://discord.com/channels/1/30/800")
    assert not ctx.sources


@pytest.mark.asyncio
async def test_exact_private_thread_message_checks_membership_even_for_managers():
    ctx = private_context(manager=True)
    ctx.channel.fetch_message = AsyncMock(return_value=message(800, "Fil privé"))
    await read_discord_message(ctx, "https://discord.com/channels/1/61/800")
    assert {call.args[0] for call in ctx.channel.fetch_member.await_args_list} == {ctx.member.id, ctx.guild.me.id}
