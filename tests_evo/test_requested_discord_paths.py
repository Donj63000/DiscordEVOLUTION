from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest

from tests_evo.helpers import answer, function, response
from tests_evo.test_digest import message
from tests_evo.test_discord_info import native, role_data
from tests_evo.test_discord_info_workflow import CapturingTransport, capture_reads, native_agent
from tests_evo.test_images import ImageTransport
from tests_evo.test_media_tasks import enable_media
from tests_evo.test_publication import publication
from tests_evo.test_publication_workflow import configure_cog, publication_response, source_message
from utils.evo_image_config import ImageConfig
from utils.evo_images import ImageService


pytestmark = pytest.mark.asyncio


class ReadingTransport(CapturingTransport):
    def __init__(self, tool, parameters):
        super().__init__()
        self.tool = tool
        self.parameters = parameters

    async def create(self, payload):
        self.calls.append(deepcopy(payload))
        names = {tool["name"] for tool in payload["tools"]}
        if self.tool in names:
            return response([function(self.tool, self.parameters)])
        if "decouvrir_outils" in names:
            return response([function("decouvrir_outils", {"domaine": "discord"})])
        return answer("Rédaction de test.")


@pytest.mark.parametrize(("question", "tool", "arguments", "members"), [
    ("Qui possède le rôle Vetran ?", "membres_role_discord", {"role": "Vetran", "recherche": "", "page": 1}, {"2"}),
    ("Liste les membres du Staff", "membres_role_discord", {"role": "Staff", "recherche": "", "page": 1}, {"3"}),
    ("Qui peut écrire dans annonces ?", "membres_ecriture_discord", {"salon": "annonces", "page": 1}, {"2", "99"}),
])
async def test_requested_member_questions_from_discord_mention(publication, monkeypatch, question, tool, arguments, members):
    ctx = publication.ctx
    publication.roles.append(role_data(80, "Vétéran"))
    publication.members[0]["roles"].append("80")
    permission = discord.Permissions(send_messages=True).value
    publication.channels[2]["permission_overwrites"] = [{"id": "5", "type": 0, "deny": str(permission), "allow": "0"}]
    async with native_agent(ctx, transport=ReadingTransport(tool, arguments)) as (agent, _, budget):
        cog, _ = configure_cog(publication, agent, budget, monkeypatch)
        reads = capture_reads(agent)
        request = source_message(ctx, 4204, "<@99> " + question)
        request.reply.return_value = NS(id=4804, guild=ctx.guild, channel=ctx.channel)
        try:
            await cog.on_message(request)
            actual = next(value for name, _, value in reads if name == tool)
            assert actual["verification_complete"] and actual["total"] == len(members)
            assert {row["id"] for row in actual["membres"]} == members
            rendered = request.reply.await_args.args[0]
            assert all(row["nom"] in rendered for row in actual["membres"])
            publication.http.get_members.assert_awaited_once()
            assert not publication.sent and not cog._proposals
        finally:
            await cog.cog_unload()


async def test_requested_discord_news_scans_authorized_channel_and_links_source(publication, monkeypatch):
    ctx = publication.ctx
    entry = message(8123, "Sortie PvP dimanche à 21 heures.")
    channels = []

    async def read(channel, **kwargs):
        channels.append(channel.id)
        yield entry

    monkeypatch.setattr(discord.TextChannel, "history", read)
    async with native_agent(ctx, answer("Sortie PvP dimanche à 21 heures.")) as (agent, _, budget):
        cog, _ = configure_cog(publication, agent, budget, monkeypatch)
        request = source_message(ctx, 4205, "<@99> Quoi de neuf sur le Discord ?")
        request.reply.return_value = NS(id=4805, guild=ctx.guild, channel=ctx.channel)
        try:
            await cog.on_message(request)
            assert channels == [10]
            rendered = request.reply.await_args.args[0]
            assert "https://discord.com/channels/1/10/8123" in rendered
            assert "21 heures" in rendered and not publication.sent
        finally:
            await cog.cog_unload()


class RosterPublicationTransport(CapturingTransport):
    async def create(self, payload):
        self.calls.append(deepcopy(payload))
        names = {tool["name"] for tool in payload["tools"]}
        if "publier_message_discord" in names:
            return publication_response("Liste inventée à remplacer par les données Discord.")
        if "membres_role_discord" in names:
            return response([function("membres_role_discord", {"role": "Vétérans", "recherche": "", "page": 1})])
        return response([function("decouvrir_outils", {"domaine": "discord"})])


@pytest.mark.parametrize("roster_changed", [False, True])
async def test_requested_list_then_publication_has_roster_approval_and_single_receipt(publication, monkeypatch, roster_changed):
    ctx = publication.ctx
    ctx.config = replace(ctx.config, cooldown=0)
    publication.roles.append(role_data(80, "Vétéran"))
    publication.members[1]["roles"].append("80")
    publication.channels[2]["name"] = "organisation"
    async with native_agent(ctx, transport=RosterPublicationTransport()) as (agent, _, budget):
        cog, _ = configure_cog(publication, agent, budget, monkeypatch)
        reads = capture_reads(agent)
        preview = NS(id=5000, guild=ctx.guild, channel=ctx.channel, edit=AsyncMock())
        request = source_message(ctx, 4206, "<@99> Liste les vétérans puis publie le résultat dans organisation")
        request.reply.return_value = preview
        try:
            await cog.on_message(request)
            assert not publication.sent
            assert any(name == "membres_role_discord" and result["total"] == 1
                       and [row["id"] for row in result["membres"]] == ["3"] for name, _, result in reads)
            text = request.reply.await_args.args[0]
            assert "Confirmation" in text and "Alex" in text and "inventée" not in text
            if roster_changed:
                publication.members[1]["roles"].remove("80")
            confirmation = source_message(ctx, 6106, "confirme", NS(message_id=5000))
            await cog.on_message(confirmation)
            await cog.on_message(confirmation)
            publication.http.get_members.assert_awaited()
            receipt = preview.edit.await_args.kwargs["content"]
            if roster_changed:
                assert "nouvel aperçu" in receipt and not publication.sent
                return
            assert len(publication.sent) == 1
            channel, content, _ = publication.sent[0]
            assert channel.id == 30 and "Alex" in content and "inventée" not in content
            assert "https://discord.com/channels/1/30/9001" in receipt
        finally:
            await cog.cog_unload()


async def test_full_veteran_pvp_poster_invitation_from_mention_to_discord_receipt(publication, monkeypatch):
    enable_media(publication)
    ctx = publication.ctx
    publication.roles.append(role_data(80, "Vétéran"))
    publication.members[1]["roles"].append("80")
    body = "Alex, membre Vétéran, une sortie PvP te tente ? Réponds ici pour participer."
    question = ("Liste les membres Vétérans, crée une annonce pour leur proposer une sortie PvP "
                "et publie-la dans organisation avec une affiche")

    class InvitationTransport(RosterPublicationTransport):
        async def create(self, payload):
            if "publier_message_discord" not in {tool["name"] for tool in payload["tools"]}:
                return await super().create(payload)
            self.calls.append(deepcopy(payload))
            assert any("Alex" in str(row) and "Vétéran" in str(row) for row in payload["input"])
            return publication_response(body)

    async with native_agent(ctx, transport=InvitationTransport()) as (agent, _, budget):
        cog, _ = configure_cog(publication, agent, budget, monkeypatch)
        reads = capture_reads(agent)
        image_provider = ImageTransport()
        cog._images = ImageService(ctx.config, budget, cog._image_sessions, settings=ImageConfig(), transport=image_provider)
        preview = NS(id=5000, guild=ctx.guild, channel=ctx.channel, edit=AsyncMock())
        phases = []

        async def verify_image_inputs():
            assert any(name == "membres_role_discord" and result["total"] == 1
                       and [row["id"] for row in result["membres"]] == ["3"] for name, _, result in reads)
            assert "PvP" in image_provider.calls[0]["prompt"] and not publication.sent
            phases.append("generation")

        async def show_preview(text, **kwargs):
            assert "Confirmation" in text and body in text
            assert kwargs["file"].fp.read() == image_provider.result.data
            phases.append("apercu")
            return preview

        async def post(channel, text, **kwargs):
            assert channel.id == 30 and text == body
            assert kwargs["file"].fp.read() == image_provider.result.data
            phases.append("publication")
            return NS(channel=channel, id=9001, attachments=[
                NS(filename=kwargs["file"].filename, size=len(image_provider.result.data))])

        image_provider.callback = verify_image_inputs
        publication.sending = post
        request = source_message(ctx, 4207, "<@99> " + question)
        request.reply.side_effect = show_preview
        try:
            await cog.on_message(request)
            assert phases == ["generation", "apercu"], request.reply.await_args
            confirm = source_message(ctx, 6107, "confirme", NS(message_id=5000))
            await cog.on_message(confirm)
            await cog.on_message(confirm)
            assert phases == ["generation", "apercu", "publication"]
            assert len(image_provider.calls) == 1 and publication.http.get_members.await_count == 2
            assert "https://discord.com/channels/1/30/9001" in preview.edit.await_args.kwargs["content"]
        finally:
            await cog.cog_unload()
