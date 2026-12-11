from copy import deepcopy
from dataclasses import replace
import json

import pytest

from tests_evo.helpers import answer, function, response
from tests_evo.test_discord_info_workflow import (
    CapturingTransport, capture_reads, native_agent, native_ctx, native_role,
)
from tests_evo.test_discord_info import native, role_data
from tests_evo.test_publication import publication
from tests_evo.test_media_tasks import enable_media
from tests_evo.test_images import ImageTransport
from tests_evo.test_publication_workflow import configure_cog, publication_response, source_message
from utils.evo_image_config import ImageConfig
from utils.evo_config import EvoError
from utils.evo_images import ImageService
from utils.evo_routing import publication_target


class RoleTransport(CapturingTransport):
    async def create(self, payload):
        self.calls.append(payload)
        names = {tool["name"] for tool in payload["tools"]}
        if "membres_role_discord" in names:
            return response([function("membres_role_discord", {
                "role": "Vétérans", "recherche": "", "page": 1,
            })])
        if "demander_precision" in names:
            return response([function("demander_precision", {"question": "As-tu une capture ?"})])
        return answer("Le rédacteur n'a aucun renseignement.")


def test_authorized_tool_can_be_discovered_before_a_domain_has_been_assigned():
    from utils.evo_catalog import capabilities

    schemas = {"commande_recente": {}, "membre_discord": {}, "demander_precision": {}}
    assert capabilities(schemas) == {"discord": ["membre_discord"], "autres_outils": ["commande_recente"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("question", [
    "Fais-moi la liste des membres Vétérans",
    "Qui sont les vétérans ?",
    "Combien de veterans avons-nous ?",
])
async def test_real_role_members_before_factual_answer(native_ctx, question):
    veteran = native_role(999, "Vétéran", 9)
    native_ctx.guild.roles.append(veteran)
    alex = native_ctx.guild.get_member(3)
    alex.roles.append(veteran)
    alex._roles.append(veteran.id)
    async with native_agent(native_ctx, transport=RoleTransport()) as (agent, _, _):
        reads = capture_reads(agent)
        result = await agent.answer(native_ctx, question, 57610)
        assert any(name == "membres_role_discord" for name, _, _ in reads)
        assert native_ctx.guild.fetch_members_calls
        assert "Vétéran" in result and "1" in result
        if "Combien" not in question:
            assert "Alex" in result


@pytest.mark.asyncio
async def test_semantic_discovery_then_second_read_uses_observed_role_id(native_ctx):
    class Planner(CapturingTransport):
        async def create(self, payload):
            self.calls.append(deepcopy(payload))
            names = {tool["name"] for tool in payload["tools"]}
            if len(self.calls) == 1:
                assert "decouvrir_outils" in names
                return response([function("decouvrir_outils", {"domaine": "discord"})])
            if len(self.calls) == 2:
                assert "roles_discord" in names
                return response([function("roles_discord", {"recherche": "Staff", "page": 1}, "roles")])
            item = next(item for item in payload["input"] if item.get("call_id") == "roles"
                        and item.get("type") == "function_call_output")
            identifier = json.loads(item["output"])["roles"][0]["id"]
            return response([function("membres_role_discord", {
                "role": identifier, "recherche": "", "page": 1,
            }, "members")])

    native_ctx.config = replace(native_ctx.config, max_calls=3)
    async with native_agent(native_ctx, transport=Planner()) as (agent, transport, _):
        reads = capture_reads(agent)
        rendered = await agent.answer(native_ctx, "Tu saurais me dire qui s'occupe de nous ici ?", 9821)
        assert [name for name, _, _ in reads] == ["roles_discord", "membres_role_discord"]
        assert reads[1][1]["role"] == reads[0][2]["roles"][0]["id"]
        assert "Alex" in rendered and len(transport.calls) == 3


@pytest.mark.asyncio
async def test_semantic_count_publication_needs_a_real_read_and_confirmation(publication):
    enable_media(publication)
    ctx = publication.ctx
    publication.roles.append(role_data(80, "Vétéran"))
    publication.members[1]["roles"].append("80")
    question = "Il faudrait que les vétérans soient au courant. Mets le décompte sur #organisation."
    assert publication_target(question) is None
    plan = function("preparer_publication", {"salon": "#organisation", "source": "décompte", "role": "vétérans"})
    async with native_agent(ctx, response([plan])) as (agent, transport, _):
        reads = capture_reads(agent)
        rendered = await agent.answer(ctx, question, 9822)
        assert [name for name, _, _ in reads] == ["membres_role_discord"]
        assert reads[0][2]["total"] == 1
        assert "1 au total" in rendered and "Confirmation" in rendered
        assert json.loads(ctx.proposal.steps[0][1])["target"] == "30"
        assert not publication.sent and len(transport.calls) == 1


@pytest.mark.asyncio
async def test_false_publication_claim_without_tool_result_is_not_delivered(native_ctx):
    async with native_agent(native_ctx, answer("J'ai publié un message.")) as (agent, _, _):
        result = await agent.answer(native_ctx, "Ça donnerait quoi dans #organisation ?", 9823)
        assert "Aucune action confirmée" in result
        assert not native_ctx.proposal


@pytest.mark.asyncio
async def test_unrelated_server_fact_does_not_authorize_roster_publication(publication):
    enable_media(publication)
    ctx = publication.ctx
    publication.roles.append(role_data(80, "Vétéran"))
    publication.members[1]["roles"].append("80")
    async with native_agent(ctx, response([function("guilde", {})]),
                            publication_response("Liste inventée")) as (agent, transport, _):
        reads = capture_reads(agent)
        with pytest.raises(EvoError):
            await agent.answer(ctx, "Liste les vétérans puis publie le résultat dans organisation", 9825)
        assert [name for name, _, _ in reads] == ["guilde"]
        assert "publier_message_discord" not in {tool["name"] for tool in transport.calls[-1]["tools"]}
        assert not ctx.proposal and not publication.sent


@pytest.mark.asyncio
async def test_image_budget_reports_verified_roster_before_failed_publication(publication, monkeypatch):
    enable_media(publication)
    ctx = publication.ctx
    ctx.config = replace(ctx.config, daily_nano=120_000_000, request_nano=120_000_000)
    publication.roles.append(role_data(80, "Vétéran"))
    publication.members[1]["roles"].append("80")
    question = ("Liste les membres Vétérans, crée une annonce pour leur proposer une sortie PvP "
                "et publie-la dans organisation avec une affiche")
    read = response([function("membres_role_discord", {"role": "Vétérans", "recherche": "", "page": 1})])
    async with native_agent(ctx, read, publication_response("Partant pour une sortie PvP ?")) as (agent, _, budget):
        cog, _ = configure_cog(publication, agent, budget, monkeypatch)
        provider = ImageTransport()
        cog._images = ImageService(ctx.config, budget, cog._image_sessions, settings=ImageConfig(), transport=provider)
        request = source_message(ctx, 9824, "<@99> " + question)
        try:
            await cog.on_message(request)
            rendered = request.reply.await_args.args[0]
            assert "Alex" in rendered and "1 au total" in rendered and "avant envoi" in rendered
            assert not provider.calls and not publication.sent and not cog._proposals
            assert not (await budget.status())["image_calls"]
        finally:
            await cog.cog_unload()
