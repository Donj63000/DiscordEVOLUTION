from io import BytesIO
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
import pytest_asyncio

from tests_evo import test_image_workflow as image_workflow
from tests_evo.test_agent_commands import USER, agent, confirmation
from utils.evo_admin import is_staff
from utils.slash_support import invoke_from_component, invoke_from_confirmation_message


@pytest_asyncio.fixture
async def delivery():
    fixture = image_workflow.ImageDiscordWorkflowTests()
    await fixture.asyncSetUp()
    try:
        yield fixture
    finally:
        try:
            await fixture.asyncTearDown()
        finally:
            while fixture._cleanups:
                cleanup, args, kwargs = fixture._cleanups.pop()
                cleanup(*args, **kwargs)


def make_staff(fixture):
    role = NS(id=11, name="Staff", managed=False)
    fixture.ctx.guild.roles = [role]
    fixture.ctx.member.roles = [role]
    assert is_staff(fixture.ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("staff", [False, True])
async def test_text_response_stays_in_originating_conversation(delivery, staff):
    if staff:
        make_staff(delivery)
    delivery.ctx.member.send = AsyncMock()
    request = delivery.message(600, "Evo, bonjour")
    await delivery.cog.on_message(request)
    request.reply.assert_awaited_once()
    delivery.ctx.member.send.assert_not_awaited()
    context = delivery.agent.answer.await_args.args[0]
    assert not context.ephemeral
    assert context.session_key == (1, 10, 2)
    assert request.reply.await_args.kwargs["mention_author"] is False
    assert request.reply.await_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}
    assert delivery.published[0].message.channel.id == request.channel.id
    assert delivery.published[0].message.id in delivery.cog._last_messages[(1, 10, 2)][0]


@pytest.mark.asyncio
async def test_thread_response_is_bound_to_the_same_thread(delivery):
    thread = MagicMock(spec=discord.Thread)
    thread.id, thread.name, thread.guild = 12, "sortie", delivery.ctx.guild
    thread.parent_id, thread.parent = 10, delivery.channel
    thread.archived = False
    thread.is_private.return_value = False

    def permissions(subject):
        value = delivery.permissions_for(subject)
        value.send_messages_in_threads = True
        return value

    thread.permissions_for.side_effect = permissions
    delivery.channel = thread
    delivery.ctx.member.send = AsyncMock()
    request = delivery.message(601, "Evo, bonjour")
    await delivery.cog.on_message(request)
    request.reply.assert_awaited_once()
    delivery.ctx.member.send.assert_not_awaited()
    assert delivery.agent.answer.await_args.args[0].channel.id == thread.id
    assert delivery.published[0].message.channel.id == thread.id
    assert (1, thread.id, 2) in delivery.cog._last_messages


@pytest.mark.asyncio
async def test_reply_to_public_summary_continues_the_same_conversation(delivery):
    async def summarize(ctx, question, trigger_id):
        ctx.digest_report = "Périmètre public vérifié"
        return "Voici les événements récents."

    delivery.agent.answer.side_effect = summarize
    await delivery.cog.on_message(delivery.message(602, "Evo, quoi de neuf ?"))
    response = delivery.published[-1].message
    followup = delivery.message(603, "La suite", reference=response.id)
    await delivery.cog.on_message(followup)
    assert delivery.agent.answer.await_count == 2
    assert delivery.agent.answer.await_args.args[1] == "La suite"
    assert not delivery.agent.answer.await_args.args[0].ephemeral
    followup.reply.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [None, False, True])
async def test_staff_slash_only_uses_private_visibility_when_requested(delivery, private):
    make_staff(delivery)
    delivery.ctx.member.send = AsyncMock()
    interaction = delivery.interaction(604)
    options = {} if private is None else {"prive": private}
    await delivery.cog.evo.callback(delivery.cog, interaction, "Bonjour", **options)
    expected = {"thinking": True, **({"ephemeral": True} if private else {})}
    interaction.response.defer.assert_awaited_once_with(**expected)
    assert delivery.agent.answer.await_args.args[0].ephemeral is bool(private)
    delivery.ctx.member.send.assert_not_awaited()
    assert delivery.published[0].target == "original"


@pytest.mark.asyncio
async def test_long_announcement_about_images_is_not_an_image_request(delivery):
    question = ("Rédige un message dans annonces pour présenter la génération d'images. " + "Notre guilde évolue. " * 180).strip()
    assert 1200 < len(question) < 6000
    request = delivery.message(605, "Evo, " + question)
    await delivery.cog.on_message(request)
    delivery.agent.answer.assert_awaited_once()
    assert delivery.agent.answer.await_args.args[1] == question
    assert not delivery.transport.calls
    assert not any(item.files for item in delivery.published)


@pytest.mark.asyncio
async def test_complete_long_publication_preview_is_attached_in_same_conversation(delivery):
    body = "📣 Évolution\n" + "Texte complet à publier.\n" * 170

    async def prepare(ctx, question, trigger_id):
        ctx.proposal = NS(steps=(), preview="Publication dans #annonces à confirmer.", body=body)
        return ctx.proposal.preview

    delivery.agent.answer.side_effect = prepare
    delivery.ctx.member.send = AsyncMock()
    request = delivery.message(606, "Evo, publie un message dans annonces pour présenter le bot")
    await delivery.cog.on_message(request)
    request.reply.assert_awaited_once()
    delivery.ctx.member.send.assert_not_awaited()
    row = delivery.published[0]
    assert row.files == [("annonce-a-publier.txt", body.encode("utf-8"))]
    assert row.options["file"].fp.closed
    assert row.message.channel.id == request.channel.id
    assert delivery.cog._proposals[delivery.ctx.session_key].message is row.message


@pytest.mark.asyncio
async def test_long_preview_requires_attachment_permission_before_confirmation(delivery):
    delivery.attach_files = False

    async def prepare(ctx, question, trigger_id):
        ctx.proposal = NS(steps=(), preview="À confirmer.", body="Contenu long.\n" * 200)
        return ctx.proposal.preview

    delivery.agent.answer.side_effect = prepare
    await delivery.cog.on_message(delivery.message(607, "Evo, publie un message dans annonces"))
    assert not delivery.cog._proposals
    assert not any(row.files for row in delivery.published)
    assert "texte intégral" in delivery.published[-1].content


@pytest.mark.asyncio
async def test_failed_preview_upload_discards_confirmation_and_closes_file(delivery):
    delivery.fail_next_file = True

    async def prepare(ctx, question, trigger_id):
        ctx.proposal = NS(steps=(), preview="À confirmer.", body="Contenu long.\n" * 200)
        return ctx.proposal.preview

    delivery.agent.answer.side_effect = prepare
    delivery.ctx.member.send = AsyncMock()
    request = delivery.message(608, "Evo, publie un message dans annonces")
    await delivery.cog.on_message(request)
    assert not delivery.cog._proposals
    assert request.reply.await_args_list[0].kwargs["file"].fp.closed
    assert not any(row.files for row in delivery.published)
    delivery.ctx.member.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_private_image_reply_keeps_its_private_audience(delivery):
    private = MagicMock(spec=discord.DMChannel)
    private.id = 987
    private.fetch_message = AsyncMock(side_effect=delivery.fetch_message)

    async def send_private(content=None, **options):
        return await delivery.deliver(content, target="dm", delivery_channel=private, **options)

    delivery.ctx.ephemeral = True
    delivery.ctx.origin_message = delivery.message(609, "Evo, crée un logo")
    await delivery.cog._run(delivery.ctx, "Crée un logo", 609, send_private)
    first = delivery.latest_image()
    followup = delivery.message(610, "Ajoute Évolution", reference=first.message.id)
    followup.guild, followup.channel = None, private
    followup.reference.channel_id = private.id
    followup.reply = AsyncMock(side_effect=send_private)
    await delivery.cog.on_message(followup)
    assert len(delivery.transport.calls) == 2
    assert delivery.latest_image().target == "dm"
    assert delivery.transport.calls[1]["images"][0].data == first.files[0][1]
    assert (1, 10, 2, "private") in delivery.cog._image_sessions.items
    assert (1, 10, 2) not in delivery.cog._image_sessions.items


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [False, True])
async def test_text_command_receipt_obeys_selected_audience_and_preserves_source(agent, monkeypatch, private):
    ctx, _, received = agent
    source = confirmation(ctx, message_reference={"message_id": "900", "channel_id": "300", "guild_id": "100"})
    original_reference = source.reference
    public = AsyncMock(return_value=NS(id=901))
    direct = AsyncMock(return_value=NS(id=902))
    monkeypatch.setattr(discord.Message, "reply", public)
    monkeypatch.setattr(discord.Member, "send", direct)
    result = await invoke_from_confirmation_message(ctx.bot, source, "ping", "", private_response=private)
    assert received == [USER]
    assert result.confirmation_source is source
    assert source.content == "Je confirme" and source.reference is original_reference
    assert result.private_response is private
    destination, excluded = (direct, public) if private else (public, direct)
    destination.assert_awaited_once()
    excluded.assert_not_awaited()
    assert destination.await_args.args[0] == "Pong"
    assert destination.await_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}
    if not private:
        assert destination.await_args.kwargs["mention_author"] is False


@pytest.mark.asyncio
async def test_legacy_text_command_delivery_stays_private_by_default(agent, monkeypatch):
    ctx, _, _ = agent
    direct, public = AsyncMock(), AsyncMock()
    monkeypatch.setattr(discord.Member, "send", direct)
    monkeypatch.setattr(discord.Message, "reply", public)
    result = await invoke_from_confirmation_message(ctx.bot, confirmation(ctx), "ping", "")
    assert result.private_response
    direct.assert_awaited_once()
    public.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [False, True])
async def test_component_command_receipt_obeys_selected_audience(agent, private):
    ctx, _, received = agent
    result = await invoke_from_component(ctx.bot, ctx.interaction, "ping", "", defer_response=False,
                                         followup_only=True, private_response=private)
    assert received == [USER]
    assert result.private_response is private
    call = ctx.interaction.followup.send.await_args
    assert call.kwargs["ephemeral"] is private
    assert call.kwargs["allowed_mentions"].to_dict() == {"parse": []}


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [False, True])
async def test_command_preserves_explicitly_requested_private_result(agent, monkeypatch, private):
    ctx, _, received = agent
    direct, public = AsyncMock(), AsyncMock()
    monkeypatch.setattr(discord.Member, "send", direct)
    monkeypatch.setattr(discord.Message, "reply", public)
    await invoke_from_confirmation_message(ctx.bot, confirmation(ctx), "profil", "", private_response=private)
    assert received == [(None, [])]
    direct.assert_awaited_once()
    assert set(direct.await_args.kwargs) == {"allowed_mentions"}
    public.assert_not_awaited()


@pytest.mark.asyncio
async def test_public_command_supports_attachments_without_direct_message(agent, monkeypatch):
    ctx, _, _ = agent
    captured = []

    async def receive(message, content=None, **options):
        captured.append((content, options["file"].fp.read(), options["allowed_mentions"].to_dict()))
        return NS(id=903)

    monkeypatch.setattr(discord.Message, "reply", receive)
    direct = AsyncMock()
    monkeypatch.setattr(discord.Member, "send", direct)

    @ctx.bot.command(name="recu_fichier")
    async def receipt(call):
        file = discord.File(BytesIO(b"fichier exact"), filename="recu.txt")
        try:
            await call.send("Reçu", file=file)
        finally:
            file.close()

    await invoke_from_confirmation_message(ctx.bot, confirmation(ctx), "recu_fichier", "", private_response=False)
    assert captured == [("Reçu", b"fichier exact", {"parse": []})]
    direct.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_public_command_receipt_never_falls_back_to_direct_message(agent, monkeypatch):
    ctx, _, _ = agent
    public = AsyncMock(side_effect=discord.Forbidden(NS(status=403, reason="Forbidden"), "Access denied"))
    direct = AsyncMock()
    monkeypatch.setattr(discord.Message, "reply", public)
    monkeypatch.setattr(discord.Member, "send", direct)

    @ctx.bot.command(name="deux_recus")
    async def receipts(call):
        await call.send("Premier reçu")
        await call.send("Second reçu")

    result = await invoke_from_confirmation_message(ctx.bot, confirmation(ctx), "deux_recus", "", private_response=False)
    assert result.delivery_failed and result.response_count == 2
    public.assert_awaited_once()
    direct.assert_not_awaited()
