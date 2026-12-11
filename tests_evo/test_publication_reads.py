from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from evo import EvoCog
from tests_evo.helpers import function, response
from tests_evo.test_discord_info import channel_data, native, overwrite, role_data
from tests_evo.test_discord_info_workflow import capture_reads, native_agent, sent_data
from tests_evo.test_publication import publication
from tests_evo.test_publication_workflow import (
    approval_view, configure_cog, publication_response, source_message,
)
from utils.evo_config import EvoError
from utils.evo_publication import PUBLICATION_READ_EXCLUDED
from utils.evo_tools import MUTATING_TOOLS

pytestmark = pytest.mark.asyncio


ACTIVITY_REQUEST = "Cherche les prochaines sorties puis publie le résumé dans #annonces"


def activities_for(publication, *, available=True):
    ctx = publication.ctx
    public = channel_data(60, "sorties-publiques")
    publication.channels.append(public)
    ctx.guild._channels[60] = discord.TextChannel(state=publication.state, guild=ctx.guild, data=public)
    private = channel_data(20, "sorties-privees", [
        overwrite(1, deny=True), overwrite(2, allow=True, kind=1), overwrite(99, allow=True, kind=1),
    ])
    ctx.guild._channels[20] = discord.TextChannel(state=publication.state, guild=ctx.guild, data=private)
    begins = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    events = {
        "public": {"channel_id": 60, "message_id": 6060, "starts_at": begins,
                   "titre": "Donjon Bworker public", "description": "Départ public vérifié",
                   "participants": [2, 3], "creator_id": 2, "capacity": 8},
        "private": {"channel_id": 20, "message_id": 2020, "starts_at": begins,
                    "titre": "SORTIE_STAFF_CONFIDENTIELLE", "description": "SECRET_CALENDRIER_PRIVE",
                    "participants": [], "capacity": 5},
    }
    calendar = NS(initialized=available, events_for_guild=Mock(return_value=events))
    ctx.bot.get_cog = lambda name: calendar if name == "ActiviteCog" else None
    return calendar


def activity_response():
    return response([function("activites", {"recherche": "", "jours": 7})])


def assert_public_read_catalogue(payload):
    names = {tool["name"] for tool in payload["tools"]}
    assert not names & (MUTATING_TOOLS | PUBLICATION_READ_EXCLUDED | {"profil"})
    assert not any(name.startswith("build_") for name in names)
    return names


async def test_member_roles_are_read_locally_before_the_first_publication_generation(publication):
    publication.roles.append(role_data(80, "Vétéran_vérifié", 4))
    publication.members[0]["roles"] = ["80"]
    assert [role.name for role in publication.ctx.member.roles] == ["@everyone", "Membre"]
    body = "Val possède le rôle Vétéran_vérifié."
    async with native_agent(publication.ctx, publication_response(body)) as (agent, transport, budget):
        reads = capture_reads(agent)
        create = transport.create

        async def generate(payload):
            assert [name for name, _, _ in reads] == ["membre_discord"]
            return await create(payload)

        transport.create = generate
        preview = await agent.answer(publication.ctx, "Quels sont mes rôles et publie le résultat dans #annonces", 7001)
        assert "Confirmation requise" in preview
        assert len(transport.calls) == 1 and (await budget.status())["calls"] == 1
        assert reads[0][2]["id"] == "2"
        assert [(role["id"], role["nom"]) for role in reads[0][2]["roles"]] == [("80", "Vétéran_vérifié")]
        assert reads[0][2]["verification_complete"] and not reads[0][2]["cache_utilise"]
        assert "Vétéran_vérifié" in sent_data(transport.calls[0])
        assert "publier_message_discord" in assert_public_read_catalogue(transport.calls[0])
        assert publication.http.get_member.await_count >= 1 and publication.http.get_roles.await_count >= 1
        assert json.loads(publication.ctx.proposal.steps[0][1])["texte"] == body
        assert not publication.sent


async def test_public_activities_are_read_before_publication_is_offered(publication):
    calendar = activities_for(publication)
    body = "Prochaine sortie : Donjon Bworker public, 6 places disponibles."
    async with native_agent(publication.ctx, activity_response(), publication_response(body)) as (agent, transport, _):
        reads = capture_reads(agent)
        await agent.answer(publication.ctx, ACTIVITY_REQUEST, 7002)
        assert len(transport.calls) == 2
        first = assert_public_read_catalogue(transport.calls[0])
        assert "activites" in first and "publier_message_discord" not in first
        assert "publier_message_discord" in assert_public_read_catalogue(transport.calls[1])
        assert [name for name, _, _ in reads] == ["activites"]
        result = reads[0][2]
        assert [row["titre"] for row in result["activites"]] == ["Donjon Bworker public"]
        assert result["activites"][0]["places_restantes"] == 6
        calendar.events_for_guild.assert_called_once_with(1)
        supplied = sent_data(transport.calls[1])
        assert "Donjon Bworker public" in supplied
        assert "https://discord.com/channels/1/60/6060" in supplied
        assert "SORTIE_STAFF_CONFIDENTIELLE" not in supplied and "SECRET_CALENDRIER_PRIVE" not in supplied
        assert "https://discord.com/channels/1/20/2020" not in supplied
        assert json.loads(publication.ctx.proposal.steps[0][1])["texte"] == body
        assert not publication.sent


@pytest.mark.parametrize("mixed", [False, True])
async def test_model_cannot_prepare_publication_before_required_reads(publication, mixed):
    calendar = activities_for(publication)
    calls = [function("publier_message_discord", {"salon": "30", "texte": "Sortie inventée"}, "publish")]
    if mixed:
        calls.insert(0, function("activites", {"recherche": "", "jours": 7}, "read"))
    async with native_agent(publication.ctx, response(calls)) as (agent, transport, _):
        with pytest.raises(EvoError, match="préparée"):
            await agent.answer(publication.ctx, ACTIVITY_REQUEST, 7003)
        assert len(transport.calls) == 1
        assert "publier_message_discord" not in assert_public_read_catalogue(transport.calls[0])
        calendar.events_for_guild.assert_not_called()
        assert publication.ctx.proposal is None and not publication.sent


async def test_calendar_read_failure_stops_before_a_publication_proposal(publication):
    calendar = activities_for(publication, available=False)
    async with native_agent(publication.ctx, activity_response()) as (agent, transport, _):
        with pytest.raises(EvoError, match="calendrier"):
            await agent.answer(publication.ctx, ACTIVITY_REQUEST, 7004)
        assert len(transport.calls) == 1
        calendar.events_for_guild.assert_not_called()
        assert publication.ctx.proposal is None and not publication.sent


async def test_mutation_before_publication_is_rejected_without_model_usage(publication):
    async with native_agent(publication.ctx) as (agent, transport, budget):
        with pytest.raises(EvoError, match="modification"):
            await agent.answer(publication.ctx, "Crée un rôle Donjon puis publie le résultat dans #annonces", 7005)
        assert not transport.calls and not transport.count_calls
        assert (await budget.status())["calls"] == 0
        assert publication.ctx.proposal is None and not publication.sent


async def test_source_becoming_private_after_preview_prevents_confirmed_publication(publication, monkeypatch):
    activities_for(publication)
    ctx = publication.ctx
    async with native_agent(ctx, activity_response(), publication_response("Donjon Bworker public demain.")) as (agent, transport, budget):
        cog, private_send = configure_cog(publication, agent, budget, monkeypatch)
        await agent.answer(ctx, ACTIVITY_REQUEST, 7006)
        proposal = approval_view(cog, ctx)
        changed = channel_data(60, "sorties-publiques", [
            overwrite(1, deny=True), overwrite(2, allow=True, kind=1), overwrite(99, allow=True, kind=1),
        ])
        ctx.guild._channels[60] = discord.TextChannel(state=publication.state, guild=ctx.guild, data=changed)
        try:
            accepted = await proposal.text_decision(source_message(ctx, 8006, "confirme", NS(message_id=5000)), True)
            assert accepted and proposal.claimed
            assert not publication.sent and len(transport.calls) == 2
            receipt = proposal.message.edit.await_args.kwargs["content"]
            assert "visibilité" in receipt and "nouvel aperçu" in receipt
            assert "Publication confirmée" not in receipt
            private_send.assert_not_awaited()
        finally:
            proposal.stop()


async def test_private_slash_reads_only_public_facts_and_drops_private_history(publication, monkeypatch):
    activities_for(publication)
    ctx = publication.ctx
    ctx.ephemeral = True
    async with native_agent(ctx, activity_response(), publication_response("Donjon Bworker public demain.")) as (agent, transport, budget):
        cog, private_send = configure_cog(publication, agent, budget, monkeypatch)
        memory = agent.sessions.save(ctx.session_key, "Question privée", "DOSSIER_PRIVE_A_NE_PAS_RECOPIER", [], set())
        memory.discord_read = {"secret": "IDENTIFIANT_PRIVE"}
        memory.brief["secret"] = "NOTE_PRIVEE"
        preview = NS(id=5000, guild=ctx.guild, channel=ctx.channel, edit=AsyncMock())
        interaction = NS(
            id=7007, guild=ctx.guild, channel=ctx.channel, user=ctx.member,
            response=NS(defer=AsyncMock(), send_message=AsyncMock()),
            edit_original_response=AsyncMock(return_value=preview), followup=NS(send=AsyncMock()),
        )
        try:
            await EvoCog.evo.callback(cog, interaction, question=ACTIVITY_REQUEST, prive=True)
            interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
            assert len(transport.calls) == 2
            for payload in transport.calls:
                supplied = sent_data(payload)
                assert_public_read_catalogue(payload)
                for secret in ("DOSSIER_PRIVE_A_NE_PAS_RECOPIER", "IDENTIFIANT_PRIVE", "NOTE_PRIVEE",
                               "SORTIE_STAFF_CONFIDENTIELLE", "SECRET_CALENDRIER_PRIVE"):
                    assert secret not in supplied
            assert "Donjon Bworker public" in sent_data(transport.calls[1])
            proposal = cog._proposals[ctx.session_key]
            assert proposal.ctx.ephemeral and proposal.message is preview
            assert json.loads(proposal.plan.steps[0][1])["target"] == "30"
            assert not publication.sent
            private_send.assert_not_awaited()
        finally:
            for proposal in tuple(cog._proposals.values()):
                proposal.stop()
