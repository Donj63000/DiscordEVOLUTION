from dataclasses import replace
import hashlib
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest

from tests_evo.test_agent_commands import agent
from tests_evo.helpers import answer, function, response
from tests_evo.test_discord_info import native
from tests_evo.test_discord_info_workflow import native_agent
from tests_evo.test_images import ImageTransport, input_image
from tests_evo.test_publication import publication
from tests_evo.test_publication_workflow import configure_cog, publication_response, source_message
from utils.activity_artwork import ARTWORK_MARKER, check_artwork_access, load_artwork, store_artwork
from activite import ActiviteCog
from evo import EvoCog
from utils.activity_data import ActivityError
from utils.evo_commands import execute_command, prepare_command
from utils.evo_config import EvoError
from utils.evo_image_config import ImageConfig
from utils.evo_images import ImageService
from utils.evo_media import MediaAsset, media_request
from utils.evo_safety import ToolContext


pytestmark = pytest.mark.asyncio


def enable_media(publication):
    ctx = publication.ctx
    permissions = ctx.guild.default_role.permissions
    permissions.attach_files = True
    ctx.guild.default_role._permissions = permissions.value
    publication.roles[0]["permissions"] = str(permissions.value)
    publication.channels[2]["name"] = "organisation"
    ctx.config = replace(ctx.config, cooldown=0, daily_nano=1_000_000_000)


@pytest.mark.parametrize("source", ["previous", "attached", "generate", "semantic", "gallery"])
async def test_media_reaches_confirmed_destination_once(publication, monkeypatch, source):
    enable_media(publication)
    ctx = publication.ctx
    image = input_image()
    body = "Rendez-vous pour la sortie !"
    instructions = []
    if source == "semantic":
        instructions = [
            response([function("associer_visuel", {"operation": "publication", "source": "generer", "prompt": "Portrait de guilde"})]),
            response([function("preparer_publication", {"salon": "#organisation", "source": "", "role": ""})]),
        ]
    async with native_agent(ctx, *instructions, publication_response(body)) as (engine, model_transport, budget):
        cog, _ = configure_cog(publication, engine, budget, monkeypatch)
        provider = ImageTransport()
        cog._images = ImageService(ctx.config, budget, cog._image_sessions, settings=ImageConfig(), transport=provider)
        upload = AsyncMock(return_value=image)
        monkeypatch.setattr("utils.evo_media.prepare_attachment", upload)
        delivered = []

        async def send(content, **kwargs):
            attached = kwargs.get("file")
            delivered.append((content, attached.fp.read() if attached else None))
            return NS(id=7000 + len(delivered), channel=ctx.channel, edit=AsyncMock())

        if source == "previous":
            cog._image_sessions.save(ctx, [image], "Affiche", "1024x1024", "auto")
        attachments = (NS(id=55),) if source in {"attached", "gallery"} else ()
        if source == "gallery":
            request = "Crée une affiche du perso de Pandi avec son Tabi et publie-la dans #organisation"
            character = {"kind": "personnage", "id": "pandi", "name": "Pandi", "owner_id": 3}
            cog.gallery_store = NS(snapshot=AsyncMock(return_value={"entries": [character]}),
                                   load=AsyncMock(return_value=input_image(color="blue")),
                                   validate=AsyncMock())
            monkeypatch.setattr("utils.evo_gallery.prepare_attachment", AsyncMock(return_value=image))
        elif source == "generate":
            await cog._run(ctx, "Génère une affiche et publie-la avec une annonce", 700, send)
            assert "salon" in delivered[-1][0].lower() and not provider.calls
            assert ctx.session_key in cog._media_followups
            request = "organisation"
        else:
            request = ("Génère un portrait et fais-le paraître dans #organisation" if source == "semantic"
                       else "Publie cette image dans organnisation")
        await cog._run(ctx, request, 701, send, attachments=attachments)
        proposal = cog._proposals[ctx.session_key]
        expected = provider.result.data if source in {"generate", "semantic", "gallery"} else image.data
        assert delivered[-1][1] == expected and not publication.sent
        assert len(provider.calls) == (1 if source in {"generate", "semantic", "gallery"} else 0)
        if source == "gallery":
            assert provider.calls[0]["images"] == (input_image(color="blue"), image)
            assert expected != image.data
            cog.gallery_store.validate.assert_awaited()
        assert upload.await_count == (1 if source == "attached" else 0)
        if source in {"previous", "attached"}:
            assert not model_transport.calls
        uploads = []

        async def send_to_target(channel, content, **kwargs):
            uploads.append((channel.id, content, kwargs["file"].fp.read(), kwargs["nonce"]))
            return NS(channel=channel, id=9001, attachments=[NS(filename=kwargs["file"].filename, size=len(expected))])

        publication.sending = send_to_target
        confirm = source_message(ctx, 8100, "confirme", NS(message_id=proposal.message.id))
        assert await proposal.text_decision(confirm, True)
        assert not await proposal.text_decision(confirm, True)
        assert [row[:3] for row in uploads] == [(30, None if source in {"previous", "attached"} else body, expected)]
        assert "https://discord.com/channels/1/30/9001" in proposal.message.edit.await_args.kwargs["content"]


@pytest.mark.parametrize("verb", ["Crée", "Génère"])
async def test_gallery_partial_files_survive_publication_destination_question(publication, monkeypatch, verb):
    enable_media(publication)
    ctx = publication.ctx
    files = {51: input_image("Pandi.png", "red"), 52: input_image("Tabi.png", "green")}
    monkeypatch.setattr("utils.evo_gallery.prepare_attachment", AsyncMock(side_effect=lambda item: files[item.id]))
    async with native_agent(ctx, publication_response("Bravo Pandi !")) as (engine, model, budget):
        cog, _ = configure_cog(publication, engine, budget, monkeypatch)
        provider = ImageTransport()
        cog._images = ImageService(ctx.config, budget, cog._image_sessions, settings=ImageConfig(), transport=provider)
        cog.gallery_store = NS(snapshot=AsyncMock(return_value={"entries": []}), validate=AsyncMock())

        async def message(identifier, text, *, reply_to=None, file=None):
            reference = NS(message_id=reply_to) if reply_to else None
            request = source_message(ctx, identifier, text, reference)
            request.attachments = [NS(id=file)] if file else []
            request.reply.return_value = NS(id=identifier + 100, channel=ctx.channel, edit=AsyncMock())
            await cog.on_message(request)
            return request.reply.await_args.args[0]

        try:
            question = f"<@99> {verb} une affiche du perso de Pandi avec son Tabi et publie-la"
            assert "Pandi" in await message(1000, question)
            assert "Tabi" in await message(1001, "", reply_to=1100, file=51)
            assert "salon" in await message(1002, "", reply_to=1101, file=52)
            assert not provider.calls and not model.calls and not publication.sent
            preview = await message(1003, "#organisation", reply_to=1102)
            assert "Confirmation" in preview and not publication.sent
            assert len(provider.calls) == len(model.calls) == 1
            assert provider.calls[0]["images"] == (files[51], files[52])
            assert not cog._gallery_pending and not cog._media_followups
        finally:
            await cog.cog_unload()


@pytest.mark.parametrize("action", ["edit", "publish", "edit_then_publish"])
async def test_reply_to_gallery_image_keeps_revocation_checks(publication, monkeypatch, action):
    enable_media(publication)
    ctx = publication.ctx
    original = input_image()
    entry = {"id": "pandi", "name": "Pandi", "kind": "personnage", "owner_id": 3}
    message = NS(id=101, channel=ctx.channel, attachments=[NS(id=55)])
    monkeypatch.setattr(discord.TextChannel, "fetch_message", AsyncMock(return_value=message))
    monkeypatch.setattr("utils.evo_images.prepare_attachment", AsyncMock(return_value=original))
    monkeypatch.setattr("utils.evo_media.prepare_attachment", AsyncMock(return_value=original))
    async with native_agent(ctx) as (engine, model, budget):
        cog, _ = configure_cog(publication, engine, budget, monkeypatch)
        provider = ImageTransport()
        cog._images = ImageService(ctx.config, budget, cog._image_sessions, settings=ImageConfig(), transport=provider)
        cog.gallery_store = NS(validate=AsyncMock())
        ctx.gallery_entries = (entry,)
        session = cog._image_sessions.save(ctx, [original], "Pandi", "1024x1024", "auto")
        cog._image_sessions.remember(session, message)
        ctx.gallery_entries = ()
        withdrawn = EvoError("Cette capture a été retirée.")
        try:
            if action != "publish":
                if action == "edit":
                    cog.gallery_store.validate.side_effect = withdrawn
                edit = source_message(ctx, 102, "<@99> Ajoute un fond bleu", NS(message_id=101))
                edit.reply.return_value = NS(id=103, channel=ctx.channel)
                await cog.on_message(edit)
                if action == "edit":
                    assert "retirée" in edit.reply.await_args.args[0]
                    assert not provider.calls and not publication.sent
                    return
                assert len(provider.calls) == 1
                assert cog._image_sessions.get(ctx.session_key).gallery_entries == (entry,)
                message.id = 103
            request = source_message(ctx, 104, "<@99> Publie cette image dans #organisation",
                                     NS(message_id=message.id))
            request.reply.return_value = NS(id=105, channel=ctx.channel, edit=AsyncMock())
            await cog.on_message(request)
            assert not publication.sent and not model.calls
            preview = cog._proposals[ctx.session_key]
            assert preview.ctx.media_asset.gallery_entries == (entry,)
            cog.gallery_store.validate.side_effect = withdrawn
            confirmation = source_message(ctx, 106, "confirme", NS(message_id=105))
            await cog.on_message(confirmation)
            assert not publication.sent
            assert "retirée" in preview.message.edit.await_args.kwargs["content"]
        finally:
            await cog.cog_unload()


@pytest.mark.parametrize("needs_details", [False, True])
async def test_slash_activity_poster_selected_by_model_uses_bound_image_handler(agent, monkeypatch, needs_details):
    ctx, calendar, _ = agent
    permissions = ctx.guild.default_role.permissions
    permissions.update(attach_files=True, embed_links=True)
    ctx.guild.default_role._permissions = permissions.value
    ctx.config = replace(ctx.config, cooldown=0, daily_nano=1_000_000_000)
    ctx.bot.ensure_evo_leadership = AsyncMock()
    ctx.interaction.response.defer = AsyncMock()
    ctx.interaction.id = 990
    ctx.interaction.edit_original_response = AsyncMock(return_value=ctx.interaction.message)
    monkeypatch.setenv("EVO_ENABLED", "1")
    monkeypatch.setattr("utils.evo_publication.resolve_destination", AsyncMock(return_value=ctx.guild.get_channel(301)))
    params = {"prompt": "Une affiche de guilde", "mode": "generation", "format": "carre", "fond_transparent": False}
    activity = dict(action="creer", activite=None, titre="Donjon", date="demain 20h",
                    lieu=None, description=None, capacite=None, duree=None)
    next_step = (function("demander_precision", {"question": "Quel horaire ?"})
                 if needs_details else function("commande_sortie", activity))
    async with native_agent(ctx, response([function("creer_image", params)]), response([next_step])) as (
        engine, model, budget,
    ):
        cog = EvoCog(ctx.bot)
        cog.config, cog.agent, cog.budget = ctx.config, engine, budget
        provider = ImageTransport()
        cog._images = ImageService(ctx.config, budget, cog._image_sessions, settings=ImageConfig(), transport=provider)
        question = "Crée une sortie Donjon avec une affiche de guilde"
        if not needs_details:
            question += " demain à 20h"

        await cog.evo.callback(cog, ctx.interaction, question, prive=True)

        assert len(model.calls) == 2
        assert not calendar.activities_data["events"]
        assert {tool["name"] for tool in model.calls[1]["tools"]} == {
            "commande_sortie", "demander_precision",
        }
        assert len(provider.calls) == (0 if needs_details else 1)
        assert (await budget.status())["image_calls"] == len(provider.calls)
        if needs_details:
            assert ctx.interaction.edit_original_response.await_args.kwargs["content"] == "Quel horaire ?"
        else:
            proposal = cog._proposals[ctx.session_key]
            assert proposal.ctx.media_asset.image.data == provider.result.data
            assert ctx.interaction.edit_original_response.await_args.kwargs["attachments"]
            proposal.discard()


async def test_media_activity_binds_unchanged_artwork_and_returns_partial_calendar_receipt(agent, monkeypatch):
    ctx, calendar, _ = agent
    image = input_image()
    ctx.media_intent = media_request("Crée une sortie avec l'affiche précédente")
    assert ctx.media_intent["source"] == "reprendre"
    ctx.media_asset = MediaAsset(image, hashlib.sha256(image.data).hexdigest(), ctx.session_key, False)
    permissions = ctx.guild.default_role.permissions
    permissions.attach_files = True
    ctx.guild.default_role._permissions = permissions.value
    ctx.prepare_media = AsyncMock()
    checked = AsyncMock(return_value=ctx.guild.get_channel(301))
    monkeypatch.setattr("utils.evo_publication.resolve_destination", checked)
    archive = AsyncMock(return_value={"message_id": 560, "sha256": ctx.media_asset.digest})
    monkeypatch.setattr("activite.store_artwork", archive)
    args = dict(action="creer", activite=None, titre="PvP", date="demain 21h", lieu=None,
                description=None, capacite=None, duree=None)
    preview, plan = await prepare_command(ctx, "commande_sortie", args)
    assert "affiche jointe" in preview and plan["etat"]["affiche"] == ctx.media_asset.digest
    assert not calendar.activities_data["events"] and not archive.await_count
    calendar.sync_card.return_value = False
    result = await execute_command(ctx, "commande_sortie", plan)
    assert result["action_effectuee"] and not result["publication_complete"] and not result["sources"]
    assert calendar.activities_data["events"]["1"]["affiche"]["sha256"] == ctx.media_asset.digest
    assert archive.await_count == 1
    ctx.media_asset = MediaAsset(input_image(color="blue"), "f" * 64, ctx.session_key, False)
    with pytest.raises(EvoError, match="changé"):
        await execute_command(ctx, "commande_sortie", plan)
    assert archive.await_count == 1


@pytest.mark.parametrize("uncertainty", ["none", "send", "pin", "refused"])
async def test_calendar_archives_and_reloads_exact_artwork(uncertainty):
    from job import CONSOLE_PRESERVE_MARKERS

    image = input_image()
    asset = MediaAsset(image, hashlib.sha256(image.data).hexdigest(), (1, 10, 2), True)
    attachments = []
    console = NS(id=40, guild=NS(me=NS(id=99)), permissions_for=lambda _: NS(attach_files=True))
    archive = []
    message = NS(id=100, author=console.guild.me, channel=console, attachments=attachments, pinned=False)

    async def history(**kwargs):
        for item in archive:
            yield item

    async def pin(**kwargs):
        message.pinned = uncertainty != "refused"
        if uncertainty in {"pin", "refused"}:
            raise TimeoutError

    async def send(**kwargs):
        data = kwargs["file"].fp.read()
        attachments.append(NS(filename=kwargs["file"].filename, read=AsyncMock(return_value=data), size=len(data)))
        message.content = kwargs["content"]
        archive.append(message)
        if uncertainty == "send":
            raise TimeoutError
        return message

    console.send = send
    console.history, message.pin = history, pin
    console.fetch_message = AsyncMock(return_value=message)
    if uncertainty == "refused":
        with pytest.raises(ActivityError, match="épinglé"):
            await store_artwork(console, asset, "evo:1:2:700")
        uncertainty = "none"
    saved = await store_artwork(console, asset, "evo:1:2:700")
    assert len(archive) == 1 and message.pinned
    assert ARTWORK_MARKER in CONSOLE_PRESERVE_MARKERS and ARTWORK_MARKER in message.content
    assert saved["source"] == 10 and saved["channel_id"] == 40
    restored = await load_artwork(console, saved)
    try:
        assert restored.fp.read() == image.data
    finally:
        restored.close()
        restored.fp.close()
    attachments[0].read = AsyncMock(return_value=b"changed")
    with pytest.raises(ActivityError, match="changé"):
        await load_artwork(console, saved)


async def test_previous_poster_survives_activity_publication_and_card_refresh(agent, monkeypatch):
    ctx, calendar, _ = agent
    image = input_image()
    ctx.config = replace(ctx.config, cooldown=0)
    permissions = ctx.guild.default_role.permissions
    permissions.update(attach_files=True, embed_links=True)
    ctx.guild.default_role._permissions = permissions.value
    organisation = ctx.guild.get_channel(301)
    console = discord.TextChannel(state=ctx.guild._state, guild=ctx.guild, data={
        "id": "302", "name": "console", "type": 0, "position": 0, "permission_overwrites": [],
    })
    ctx.guild._channels[302] = console
    messages = {}
    sent = []
    fetched = []

    async def send(channel, **options):
        uploaded = options["file"]
        data = uploaded.fp.read()
        identifier = 8000 + len(sent)
        attachment = NS(filename=uploaded.filename, size=len(data), read=AsyncMock(return_value=data))
        message = NS(id=identifier, channel=channel, author=ctx.bot.user, attachments=[attachment], edit=AsyncMock(),
                     content=options.get("content", ""), pinned=False)
        async def pin(**kwargs):
            message.pinned = True
        message.pin = pin
        messages[channel.id, identifier] = message
        sent.append((channel.id, data))
        return message

    async def fetch(channel, identifier):
        fetched.append((channel.id, identifier))
        return messages[channel.id, identifier]

    async def history(channel, **kwargs):
        for (channel_id, _), msg in messages.items():
            if channel_id == channel.id:
                yield msg

    monkeypatch.setattr(discord.TextChannel, "send", send)
    monkeypatch.setattr(discord.TextChannel, "history", history)
    monkeypatch.setattr(discord.TextChannel, "fetch_message", fetch)
    monkeypatch.setattr("utils.evo_publication.resolve_destination", AsyncMock(return_value=organisation))
    monkeypatch.setattr("activite.fetch_channel_history", AsyncMock(return_value=[]))
    calendar._resolve_console_channel = lambda guild: console
    calendar.dump_data_to_console_no_ctx = AsyncMock()
    calendar.sync_card = ActiviteCog.sync_card.__get__(calendar)
    args = dict(action="creer", activite=None, titre="PvP", date="demain 21h", lieu=None,
                description=None, capacite=None, duree=None)
    first = response([function("demander_precision", {"question": "Quel titre et quelle date et heure de Paris ?"})])
    second = response([function("commande_sortie", args)])
    async with native_agent(ctx, first, second) as (engine, transport, budget):
        monkeypatch.setenv("EVO_ENABLED", "1")
        ctx.bot.ensure_evo_leadership = AsyncMock()
        cog = EvoCog(ctx.bot)
        cog.config, cog.agent, cog.budget = ctx.config, engine, budget
        ctx.image_requires_history = True
        cog._image_sessions.save(ctx, [image], "Affiche", "1024x1024", "auto")
        responses = []

        async def deliver(content, **options):
            attached = options.get("file")
            responses.append((content, attached.fp.read() if attached else None))
            return ctx.interaction.message

        await cog._run(ctx, "Crée une sortie avec l'affiche précédente", 450, deliver)
        assert ctx.session_key in cog._media_followups and not sent
        await cog._run(ctx, "PvP demain 21h", 451, deliver)
        proposal = cog._proposals[ctx.session_key]
        assert responses[-1][1] == image.data and not sent
        assert len(transport.calls) == 2 and (await budget.status())["image_calls"] == 0
        ctx.interaction.response.defer = AsyncMock()
        await proposal.decide(ctx.interaction, True)
        result = ctx.interaction.edit_original_response.await_args.kwargs["content"]
        assert "https://discord.com/channels/100/301/8001" in result
    assert sent == [(302, image.data), (301, image.data)]
    assert await calendar.sync_card("1", ctx.guild)
    messages[301, 8001].edit.assert_awaited_once()
    assert messages[301, 8001].edit.await_args.kwargs["attachments"] == messages[301, 8001].attachments
    assert len(sent) == 2
    messages[301, 8001].attachments = []
    fetched.clear()
    ctx.guild._channels[300] = discord.TextChannel(state=ctx.guild._state, guild=ctx.guild, data={
        "id": "300", "name": "salon-300", "type": 0, "position": 0,
        "permission_overwrites": [{"id": str(ctx.guild.id), "type": 0, "allow": "0",
                                  "deny": str(discord.Permissions(read_message_history=True).value)}],
    })
    assert not await calendar.sync_card("1", ctx.guild)
    assert (302, 8000) not in fetched and len(sent) == 2
    messages[301, 8001].edit.assert_awaited_once()


async def test_proposals_are_isolated_by_channel_and_audience(publication, monkeypatch):
    enable_media(publication)
    ctx = publication.ctx
    ctx.config = replace(ctx.config, channel_ids=frozenset({10, 30}))
    async with native_agent(ctx, *(publication_response("Sortie", "30") for _ in range(3))) as (engine, _, budget):
        cog, _ = configure_cog(publication, engine, budget, monkeypatch)
        private = ToolContext(ctx.bot, ctx.guild, ctx.channel, ctx.member, ctx.config, ephemeral=True)
        other = ToolContext(ctx.bot, ctx.guild, ctx.guild.get_channel(30), ctx.member, ctx.config)
        for i, current in enumerate((ctx, private, other)):
            send = AsyncMock(return_value=NS(id=5000 + i, channel=current.channel, edit=AsyncMock()))
            await cog._run(current, "Publie dans organisation : Sortie", 5500 + i, send)
        assert set(cog._proposals) == {ctx.session_key, private.session_key, other.session_key}
        assert all(not proposal.is_finished() for proposal in cog._proposals.values())
        assert not publication.sent
        for proposal in tuple(cog._proposals.values()):
            proposal.discard()


async def test_archive_cannot_resurface_restricted_history_in_its_original_channel(publication):
    enable_media(publication)
    ctx = publication.ctx
    actor = ctx.member
    channel = ctx.channel
    perms = discord.Permissions(read_message_history=True).value
    channel._fill_overwrites({"permission_overwrites": [
        {"id": str(ctx.guild.id), "type": 0, "allow": "0", "deny": str(perms)},
        {"id": str(actor.id), "type": 1, "allow": str(perms), "deny": "0"},
        {"id": str(ctx.guild.me.id), "type": 1, "allow": str(perms), "deny": "0"},
    ]})
    assert all(channel.permissions_for(member).read_message_history for member in (actor, ctx.guild.me))
    with pytest.raises(ActivityError, match="restreinte"):
        check_artwork_access(ctx.guild, channel, {"creator_id": actor.id, "channel_id": channel.id,
                                                "affiche": {"source": channel.id}})


@pytest.mark.parametrize("blocked", [False, True])
async def test_fact_and_illustration_deliver_verified_text_even_when_image_budget_is_exhausted(publication, monkeypatch, blocked):
    enable_media(publication)
    ctx = publication.ctx
    if blocked:
        ctx.config = replace(ctx.config, daily_nano=120_000_000)
    drawing = {"prompt": "Un portrait de guilde", "mode": "generation", "format": "carre", "fond_transparent": False}
    look = {"role": "Staff", "recherche": "", "page": 1}
    plan = response([function("creer_image", drawing, "image"), function("membres_role_discord", look, "read")])
    async with native_agent(ctx, plan, answer("Alex possède le rôle Staff.")) as (engine, _, budget):
        cog, _ = configure_cog(publication, engine, budget, monkeypatch)
        provider = ImageTransport()
        cog._images = ImageService(ctx.config, budget, cog._image_sessions, settings=ImageConfig(), transport=provider)
        delivered = []

        async def send(content, **options):
            attachment = options.get("file")
            delivered.append((content, attachment.fp.read() if attachment else None))
            return NS(id=8000 + len(delivered), channel=ctx.channel)

        await cog._run(ctx, "Qui possède le rôle Staff et peux-tu aussi générer un portrait ?", 321, send)
        assert publication.http.get_members.await_count and "Alex" in delivered[-1][0], delivered
        assert len(provider.calls) == (0 if blocked else 1)
        if blocked:
            assert "budget" in delivered[-1][0].lower() and not any(data for _, data in delivered)
        else:
            assert any(data == provider.result.data for _, data in delivered)
