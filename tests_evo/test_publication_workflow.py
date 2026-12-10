import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest

from evo import EvoCog
from tests_evo.helpers import answer, function, response
from tests_evo.test_discord_info import channel_data, native
from tests_evo.test_discord_info_workflow import native_agent
from tests_evo.test_publication import publication
from utils.evo_config import EvoError
from utils.evo_messages import split_messages
from utils.evo_operations import Approval

pytestmark = pytest.mark.asyncio


CAPTURE_REQUEST = (
    "Rédige un message dans annonce pour annoncer aux membres que tu prends maintenant en charge la "
    "génération d'images, tu réponds en MP on a juste à te mentionner, à t'envoyer une image si on veut, "
    "à demander une génération d'image et tu réponds en MP, explique également ta capacité de pouvoir "
    "passer à l'action à la demande des membres du staff, tu es alimenté par GPT6.2sol-xhigh comme "
    "modèle, et tu es là pour la guilde !"
)


def publication_response(body, target="30"):
    return response([function("publier_message_discord", {"salon": target, "texte": body})])


@asynccontextmanager
async def no_typing():
    yield


def configure_cog(publication, agent, budget, monkeypatch):
    ctx = publication.ctx
    ctx.bot.user = ctx.guild.me
    ctx.bot.get_guild = lambda identifier: ctx.guild if identifier == ctx.guild.id else None
    ctx.bot.ensure_evo_leadership = AsyncMock()
    monkeypatch.setenv("EVO_ENABLED", "1")
    monkeypatch.setattr(discord.TextChannel, "typing", lambda channel: no_typing())
    private_send = AsyncMock()
    monkeypatch.setattr(discord.Member, "send", private_send)
    cog = EvoCog(ctx.bot)
    cog.config, cog.agent, cog.budget = ctx.config, agent, budget
    return cog, private_send


def source_message(ctx, identifier, content, reference=None):
    return NS(id=identifier, guild=ctx.guild, channel=ctx.channel, author=ctx.member,
              content=content, webhook_id=None, edited_at=None, attachments=[], reference=reference,
              reply=AsyncMock())


def approval_view(cog, ctx):
    proposal = Approval(cog, ctx)
    proposal.message = NS(id=5000, guild=ctx.guild, channel=ctx.channel, edit=AsyncMock())
    cog._proposals[(ctx.guild.id, ctx.member.id)] = proposal
    return proposal


async def test_capture_request_previews_in_source_and_publishes_to_the_requested_channel(
    publication, monkeypatch,
):
    body = "📢 Nouveauté : Evo génère des images !\n\nMentionnez Evo pour créer une image ou retoucher une photo."
    ctx = publication.ctx
    async with native_agent(ctx, publication_response(body)) as (agent, transport, budget):
        cog, private_send = configure_cog(publication, agent, budget, monkeypatch)
        preview = NS(id=5000, guild=ctx.guild, channel=ctx.channel, edit=AsyncMock())
        request = source_message(ctx, 4001, "<@99> " + CAPTURE_REQUEST)
        request.reply.return_value = preview
        try:
            await cog.on_message(request)
            assert len(transport.calls) == 1
            assert {tool["name"] for tool in transport.calls[0]["tools"]} == {
                "publier_message_discord", "demander_precision",
            }
            assert "identifiant est 30" in transport.calls[0]["instructions"]
            assert not publication.sent
            private_send.assert_not_awaited()
            request.reply.assert_awaited_once()
            rendered = request.reply.await_args.args[0]
            assert "Confirmation requise" in rendered and "<#30>" in rendered and body in rendered
            assert request.reply.await_args.kwargs["mention_author"] is False
            proposal = cog._proposals[(ctx.guild.id, ctx.member.id)]
            assert proposal.message is preview and not proposal.ctx.ephemeral
            assert json.loads(proposal.plan.steps[0][1])["target"] == "30"
            approval = source_message(ctx, 6001, "confirme", NS(message_id=5000))
            await cog.on_message(approval)
            assert [(channel.id, text) for channel, text, _ in publication.sent] == [(30, body)]
            assert len(transport.calls) == 1
            receipt = preview.edit.await_args.kwargs["content"]
            assert "https://discord.com/channels/1/30/9001" in receipt
            assert "Publication confirmée dans <#30>" in receipt
            assert preview.edit.await_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}
            assert request.reply.await_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}
            private_send.assert_not_awaited()
            assert proposal.claimed and not cog._proposals
        finally:
            for proposal in tuple(cog._proposals.values()):
                proposal.stop()


async def test_long_draft_followup_preserves_the_full_text_and_confirmation_payload(publication, monkeypatch):
    draft = "📢 **Annonce de guilde**\n\n" + "Les images de guilde sont disponibles avec Evo.\n" * 50 + "FIN_DU_BROUILLON_905"
    assert 1800 < len(draft) < publication.ctx.config.response_chars
    ctx = publication.ctx
    async with native_agent(ctx, answer(draft), publication_response(draft)) as (agent, transport, budget):
        cog, private_send = configure_cog(publication, agent, budget, monkeypatch)
        first = await agent.answer(ctx, "Rédige une annonce sur la génération d'images pour la guilde.", 4100)
        assert first == draft
        assert not transport.calls[0]["tools"]
        ctx.origin_message = source_message(ctx, 4101, "Publie-le dans <#30>")
        preview = await agent.answer(ctx, ctx.origin_message.content, 4101)
        assert len(transport.calls) == 2
        assert any(row.get("role") == "assistant" and row.get("content") == draft
                   for row in transport.calls[1]["input"])
        assert ctx.proposal.body == draft and "Texte intégral" in preview
        canonical = json.loads(ctx.proposal.steps[0][1])
        assert canonical["texte"] == draft and canonical["target"] == "30"
        assert not publication.sent
        proposal = approval_view(cog, ctx)
        try:
            accepted = await proposal.text_decision(source_message(ctx, 6101, "confirme", NS(message_id=5000)), True)
            assert accepted
            assert [text for _, text, _ in publication.sent] == split_messages(draft)
            assert all(channel.id == 30 for channel, _, _ in publication.sent)
            assert "FIN_DU_BROUILLON_905" in publication.sent[-1][1]
            assert len(transport.calls) == 2
            private_send.assert_not_awaited()
        finally:
            proposal.stop()


@pytest.mark.parametrize("problem", ["missing", "ambiguous", "requester_denied", "bot_denied"])
async def test_invalid_destination_blocks_before_model_generation(publication, problem):
    question = "Publie dans annonce : Bonjour la guilde."
    if problem == "missing":
        question = "Publie dans salon-inexistant : Bonjour la guilde."
    elif problem == "ambiguous":
        publication.channels.append(channel_data(60, "annonce"))
    else:
        subject = 2 if problem == "requester_denied" else 99
        permission = discord.Permissions(send_messages=True).value
        publication.channels[2]["permission_overwrites"] = [{"id": str(subject), "type": 1,
                                                               "allow": "0", "deny": str(permission)}]
    async with native_agent(publication.ctx) as (agent, transport, _):
        with pytest.raises(EvoError):
            await agent.answer(publication.ctx, question, 4200)
        assert not transport.calls and not transport.count_calls
        assert not publication.sent and publication.ctx.proposal is None


async def test_missing_channel_is_requested_without_model_generation(publication):
    async with native_agent(publication.ctx) as (agent, transport, _):
        result = await agent.answer(publication.ctx, "Publie cette annonce", 4201)
        assert "Dans quel salon" in result
        assert not transport.calls and not transport.count_calls
        assert not publication.sent and publication.ctx.proposal is None


async def test_model_cannot_redirect_the_publication_to_another_channel(publication):
    async with native_agent(publication.ctx, publication_response("Bonjour la guilde", target="10")) as (agent, transport, _):
        with pytest.raises(EvoError, match="exactement"):
            await agent.answer(publication.ctx, "Publie dans annonce : Bonjour la guilde.", 4202)
        assert len(transport.calls) == 1
        assert not publication.sent and publication.ctx.proposal is None


@pytest.mark.parametrize("body", ["A" * 5900, "É" * 5900, "🙂" * 2900], ids=["ascii", "accents", "emoji"])
async def test_long_json_arguments_preserve_every_character(publication, body):
    current = publication_response(body)
    assert len(current["output"][0]["arguments"].encode("utf-8")) > 4096
    async with native_agent(publication.ctx, current) as (agent, transport, _):
        await agent.answer(publication.ctx, "Publie une annonce dans #annonces pour présenter le bot", 4401)
        assert publication.ctx.proposal.body == body
        assert json.loads(publication.ctx.proposal.steps[0][1])["texte"] == body
        assert len(transport.calls) == 1 and not publication.sent


async def test_reply_to_public_preview_revises_draft_without_publishing(publication, monkeypatch):
    ctx = publication.ctx
    ctx.config = replace(ctx.config, cooldown=0)
    draft = "📢 Evo peut créer et retoucher les images de la guilde."
    async with native_agent(ctx, publication_response(draft), answer("Evo crée vos images !")) as (agent, transport, budget):
        cog, private_send = configure_cog(publication, agent, budget, monkeypatch)
        preview = NS(id=5000, guild=ctx.guild, channel=ctx.channel, edit=AsyncMock())
        request = source_message(ctx, 4402, "<@99> Publie une annonce dans #annonces pour présenter le bot")
        request.reply.return_value = preview
        try:
            await cog.on_message(request)
            original = cog._proposals[(1, 2)]
            reply = source_message(ctx, 6002, "Raccourcis ce texte", NS(message_id=preview.id))
            reply.reply.return_value = NS(id=6003, channel=ctx.channel)
            await cog.on_message(reply)
            assert len(transport.calls) == 2
            assert not transport.calls[1]["tools"]
            assert any(row.get("content") == draft for row in transport.calls[1]["input"])
            assert original.is_finished() and not cog._proposals
            reply.reply.assert_awaited_once()
            private_send.assert_not_awaited()
            assert not publication.sent
        finally:
            for proposal in tuple(cog._proposals.values()):
                proposal.stop()


async def test_unrelated_private_history_is_not_used_for_a_new_announcement(publication):
    ctx = publication.ctx
    ctx.ephemeral = True
    async with native_agent(ctx, publication_response("Bonjour la guilde !")) as (agent, transport, _):
        memory = agent.sessions.save(ctx.session_key, "Question privée", "DOSSIER_PRIVE_A_NE_PAS_RECOPIER", [], set())
        memory.discord_read = {"secret": "IDENTIFIANT_PRIVE"}
        memory.brief["secret"] = "NOTE_PRIVEE"
        await agent.answer(ctx, "Publie un message dans #annonces pour souhaiter la bienvenue", 4403)
        data = json.dumps(transport.calls[0]["input"], ensure_ascii=False)
        assert "DOSSIER_PRIVE_A_NE_PAS_RECOPIER" not in data
        assert "IDENTIFIANT_PRIVE" not in data and "NOTE_PRIVEE" not in data
        assert not publication.sent


async def test_model_cannot_replace_the_publication_with_an_admin_action(publication):
    invalid = response([function("admin_message", {"action": "publier", "salon": "10", "message": "", "texte": "Bonjour"})])
    async with native_agent(publication.ctx, invalid) as (agent, transport, _):
        with pytest.raises(EvoError, match="préparée"):
            await agent.answer(publication.ctx, "Publie dans annonce : Bonjour la guilde.", 4203)
        assert len(transport.calls) == 1
        assert not publication.sent and publication.ctx.proposal is None


async def test_clarification_does_not_create_a_publication_proposal(publication):
    question = "Quel sujet souhaites-tu annoncer ?"
    choice = response([function("demander_precision", {"question": question})])
    async with native_agent(publication.ctx, choice) as (agent, transport, _):
        rendered = await agent.answer(publication.ctx, "Rédige un message dans annonce", 4204)
        assert rendered == question
        assert len(transport.calls) == 1
        assert not publication.sent and publication.ctx.proposal is None


async def test_duplicate_confirmation_cannot_publish_twice(publication, monkeypatch):
    ctx = publication.ctx
    async with native_agent(ctx, publication_response("Bonjour la guilde")) as (agent, _, budget):
        cog, private_send = configure_cog(publication, agent, budget, monkeypatch)
        await agent.answer(ctx, "Publie dans annonce : Bonjour la guilde", 4300)
        proposal = approval_view(cog, ctx)
        try:
            results = await asyncio.gather(
                proposal.text_decision(source_message(ctx, 6301, "confirme", NS(message_id=5000)), True),
                proposal.text_decision(source_message(ctx, 6302, "confirme", NS(message_id=5000)), True),
            )
            assert sorted(results) == [False, True]
            assert len(publication.sent) == 1 and publication.sent[0][0].id == 30
            private_send.assert_not_awaited()
        finally:
            proposal.stop()


async def test_lost_target_permission_after_preview_stops_publication_in_place(publication, monkeypatch):
    ctx = publication.ctx
    async with native_agent(ctx, publication_response("Bonjour la guilde")) as (agent, transport, budget):
        cog, private_send = configure_cog(publication, agent, budget, monkeypatch)
        await agent.answer(ctx, "Publie dans annonce : Bonjour la guilde", 4301)
        proposal = approval_view(cog, ctx)
        permission = discord.Permissions(send_messages=True).value
        publication.channels[2]["permission_overwrites"] = [{"id": "2", "type": 1, "allow": "0", "deny": str(permission)}]
        try:
            assert await proposal.text_decision(source_message(ctx, 6301, "confirme", NS(message_id=5000)), True)
            assert not publication.sent
            assert len(transport.calls) == 1
            receipt = proposal.message.edit.await_args.kwargs["content"]
            assert "doivent pouvoir" in receipt
            assert "https://discord.com/channels/1/30/" not in receipt
            private_send.assert_not_awaited()
        finally:
            proposal.stop()
