from copy import deepcopy
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest

from tests_evo.helpers import answer, function
from tests_evo.test_digest import history, message
from tests_evo.test_discord_info_workflow import (
    PlannedTransport, capture_reads, native_agent, native_ctx, sent_data,
)
from tests_evo.test_discord_search import native_message, native_page
from utils.evo_config import EvoError

pytestmark = pytest.mark.asyncio


@pytest.fixture
def history_ctx(native_ctx):
    for channel in native_ctx.guild.text_channels:
        history(channel)
    native_ctx.bot.http = NS(request=AsyncMock(return_value=native_page()))
    return native_ctx


def capture_history_reads(monkeypatch):
    from utils import evo_agent

    reads = []
    original = evo_agent.discord_read

    async def record(ctx, name, params):
        result = await original(ctx, name, params)
        reads.append((name, deepcopy(params), deepcopy(result)))
        return result

    monkeypatch.setattr(evo_agent, "discord_read", record)
    return reads


def memory_data(agent, ctx):
    return json.dumps(vars(agent.sessions.get(ctx.session_key)), ensure_ascii=False, default=list)


@pytest.mark.parametrize("instruction", ["Lis ce message", "Analyse ce message ancien", "Résume ce message"])
async def test_old_message_link_reads_directly_and_uses_one_synthesis(history_ctx, monkeypatch, instruction):
    marker = "ARCHIVE_CONFIRME_571"
    item = message(800, f"{marker} : le départ était prévu à 06h42.", age=24 * 600, bot=True)
    item.embeds = [discord.Embed(title="Archive", description="Détail_embarque_942")]
    item.attachments = []
    history_ctx.channel.fetch_message = AsyncMock(return_value=item)
    link = "https://discord.com/channels/1/10/800"
    reads = capture_history_reads(monkeypatch)
    rendered_answer = f"{marker} confirme un départ prévu à 06h42."

    async with native_agent(history_ctx, answer(rendered_answer)) as (agent, transport, budget):
        rendered = await agent.answer(history_ctx, f"{instruction} : {link}", 2100)
        assert marker in rendered and link in rendered
        assert len(transport.calls) == 1 and not transport.calls[0]["tools"]
        assert marker in sent_data(transport.calls[0])
        assert "Détail_embarque_942" in sent_data(transport.calls[0])
        assert [(name, params) for name, params, _ in reads] == [
            ("lire_message_discord", {"lien": link}),
        ]
        history_ctx.channel.fetch_message.assert_awaited_once_with(800)
        history_ctx.bot.http.request.assert_not_awaited()
        assert not any(channel.queries for channel in history_ctx.guild.text_channels)
        memory = agent.sessions.get(history_ctx.session_key)
        assert memory.discord_read == {"outil": "lire_message_discord", "parametres": {"lien": link}}
        assert marker not in memory_data(agent, history_ctx)
        assert "Détail_embarque_942" not in memory_data(agent, history_ctx)
        assert not memory.turns and not memory.evidence
        assert history_ctx.proposal is None
        assert (await budget.status())["calls"] == 1


@pytest.mark.parametrize("instruction,rendered_answer", [
    ("Traduis en anglais ce texte", "Read this message"),
    ("Corrige ce texte", "Lis ce message"),
])
async def test_editing_quoted_text_with_a_discord_link_does_not_read_messages(
    history_ctx, monkeypatch, instruction, rendered_answer,
):
    link = "https://discord.com/channels/1/10/800"
    history_ctx.channel.fetch_message = AsyncMock()
    reads = capture_history_reads(monkeypatch)
    question = f"{instruction} : « Lis ce message : {link} »"

    async with native_agent(history_ctx, answer(f"{rendered_answer} : {link}")) as (agent, transport, budget):
        rendered = await agent.answer(history_ctx, question, 2105)
        assert rendered_answer in rendered
        assert len(transport.calls) == 1 and not transport.calls[0]["tools"]
        assert not reads
        history_ctx.channel.fetch_message.assert_not_awaited()
        history_ctx.bot.http.request.assert_not_awaited()
        history_ctx.guild.fetch_member.assert_not_awaited()
        history_ctx.guild.fetch_roles.assert_not_awaited()
        assert not any(channel.queries for channel in history_ctx.guild.text_channels)
        assert agent.sessions.get(history_ctx.session_key).discord_read == {}
        assert history_ctx.proposal is None
        assert (await budget.status())["calls"] == 1


@pytest.mark.parametrize("followup,expected_page", [("La suite", 2), ("Page 3", 3)])
async def test_selected_message_search_paginates_locally_without_retaining_excerpts(
    history_ctx, monkeypatch, followup, expected_page,
):
    first_marker, next_marker = "TOURNOI_PAGE_INITIALE_781", "TOURNOI_PAGE_SUIVANTE_982"
    first = native_message(1, channel=30, content=f"Tournoi {first_marker}, inscription confirmée.")
    following = native_message(2, channel=30, content=f"Tournoi {next_marker}, départ à 20h15.")
    history_ctx.bot.http.request.side_effect = [
        native_page(first, total=75), native_page(following, total=75),
    ]
    params = {"recherche": "tournoi", "salon": "<#30>", "jours": 30, "page": 1}
    planned = PlannedTransport([
        function("rechercher_messages_discord", params),
    ], f"Tournoi {first_marker} : inscription confirmée.")
    reads = capture_history_reads(monkeypatch)

    async with native_agent(history_ctx, transport=planned) as (agent, transport, budget):
        first_answer = await agent.answer(
            history_ctx, "Retrouve les messages Discord concernant le tournoi dans <#30>.", 2101,
        )
        assert first_marker in first_answer
        assert len(transport.calls) == 2
        assert "rechercher_messages_discord" in {tool["name"] for tool in transport.calls[0]["tools"]}
        assert not transport.calls[1]["tools"]
        assert first_marker in sent_data(transport.calls[1])
        assert len(reads) == 1 and reads[0][0] == "rechercher_messages_discord"
        assert reads[0][2]["page"] == 1 and reads[0][2]["suite"]
        memory = agent.sessions.get(history_ctx.session_key)
        assert memory.discord_read == {"outil": "rechercher_messages_discord", "parametres": params}
        assert first_marker not in memory_data(agent, history_ctx)
        assert not memory.turns and not memory.evidence

        transport.rendered = f"Tournoi {next_marker} : départ à 20h15."
        next_answer = await agent.answer(history_ctx, followup, 2102)
        assert next_marker in next_answer
        assert len(transport.calls) == 3 and not transport.calls[-1]["tools"]
        assert len(reads) == 2
        assert reads[1][0] == "rechercher_messages_discord"
        assert reads[1][1] == {**params, "page": expected_page}
        assert reads[1][2]["page"] == expected_page
        assert next_marker in sent_data(transport.calls[-1])
        assert first_marker not in sent_data(transport.calls[-1])
        assert history_ctx.bot.http.request.await_count == 2
        offsets = [call.kwargs["params"]["offset"] for call in history_ctx.bot.http.request.await_args_list]
        assert offsets == [0, (expected_page - 1) * 25]
        assert not any(channel.queries for channel in history_ctx.guild.text_channels)
        memory = agent.sessions.get(history_ctx.session_key)
        assert memory.discord_read == {
            "outil": "rechercher_messages_discord", "parametres": {**params, "page": expected_page},
        }
        assert all(marker not in memory_data(agent, history_ctx) for marker in (first_marker, next_marker))
        assert history_ctx.proposal is None
        assert (await budget.status())["calls"] == 3


async def test_search_and_member_roles_are_collected_once_then_synthesized_together(history_ctx, monkeypatch):
    marker = "TOURNOI_CONFIRMATION_326"
    history_ctx.bot.http.request.return_value = native_page(
        native_message(channel=30, content=f"Tournoi {marker}, rassemblement à 20h."),
    )
    params = {"recherche": "tournoi", "salon": "<#30>", "jours": 30, "page": 1}
    planned = PlannedTransport([
        function("rechercher_messages_discord", params, "history"),
        function("membre_discord", {"nom": "moi", "recherche": "", "page": 1}, "roles"),
    ], f"{marker} : tournoi à 20h ; tu possèdes le rôle Bleu_Observe.")
    history_reads = capture_history_reads(monkeypatch)

    async with native_agent(history_ctx, transport=planned) as (agent, transport, budget):
        native_reads = capture_reads(agent)
        rendered = await agent.answer(
            history_ctx, "Retrouve les messages du tournoi dans <#30> et indique mes rôles Discord.", 2103,
        )
        assert marker in rendered and "Bleu_Observe" in rendered
        assert len(transport.calls) == 2
        assert transport.calls[0]["tools"] and not transport.calls[1]["tools"]
        assert marker in sent_data(transport.calls[-1])
        assert "Bleu_Observe" in sent_data(transport.calls[-1])
        assert [(name, arguments) for name, arguments, _ in history_reads] == [
            ("rechercher_messages_discord", params),
        ]
        assert [name for name, _, _ in native_reads] == ["membre_discord"]
        history_ctx.bot.http.request.assert_awaited_once()
        history_ctx.guild.fetch_member.assert_awaited_once_with(history_ctx.member.id)
        history_ctx.guild.fetch_roles.assert_awaited_once()
        assert marker not in memory_data(agent, history_ctx)
        assert history_ctx.proposal is None
        assert (await budget.status())["calls"] == 2


@pytest.mark.parametrize("write_tool", ["admin_membre", "definir_mon_metier"])
async def test_history_reads_mixed_with_writes_are_rejected_before_collection(history_ctx, write_tool):
    history_ctx.ephemeral = True
    staff = history_ctx.guild.get_role(4)
    history_ctx.member.roles.append(staff)
    history_ctx.member._roles.append(staff.id)
    history_ctx.member.guild_permissions = discord.Permissions.all()
    target = history_ctx.guild.get_member(3)
    target.ban = AsyncMock()
    write_params = ({"action": "bannir", "membre": "<@3>", "valeur": "", "motif": "spam"}
                    if write_tool == "admin_membre" else {"metier": "Tailleur", "niveau": 100})
    question = ("Retrouve les messages Discord du tournoi et bannis <@3> pour spam."
                if write_tool == "admin_membre" else
                "Retrouve les messages Discord du tournoi et définis mon métier Tailleur niveau 100.")
    planned = PlannedTransport([
        function("rechercher_messages_discord", {
            "recherche": "tournoi", "salon": "", "jours": 30, "page": 1,
        }, "history"),
        function(write_tool, write_params, "write"),
    ], "Cette synthèse ne doit pas être appelée.")

    async with native_agent(history_ctx, transport=planned) as (agent, transport, budget):
        native_reads = capture_reads(agent)
        with pytest.raises(EvoError):
            await agent.answer(history_ctx, question, 2104)
        assert len(transport.calls) == 1
        history_ctx.bot.http.request.assert_not_awaited()
        history_ctx.guild.fetch_member.assert_not_awaited()
        history_ctx.guild.fetch_roles.assert_not_awaited()
        assert not native_reads
        target.ban.assert_not_awaited()
        assert not any(channel.queries for channel in history_ctx.guild.text_channels)
        assert history_ctx.proposal is None
        assert (await budget.status())["calls"] == 1


@pytest.mark.parametrize("mode,expected_calls", [("lien", 0), ("recherche", 1)])
async def test_revocation_before_synthesis_prevents_generation_and_cursor_persistence(
    history_ctx, monkeypatch, mode, expected_calls,
):
    marker = "HISTORIQUE_REVOQUE_451"
    source = history_ctx.guild.get_channel(30)
    reads = capture_history_reads(monkeypatch)
    if mode == "lien":
        source.fetch_message = AsyncMock(return_value=message(800, marker))
        question = "Lis ce message : https://discord.com/channels/1/30/800"
        planned = PlannedTransport([], "Cette synthèse ne doit pas être appelée.")
    else:
        history_ctx.bot.http.request.return_value = native_page(
            native_message(channel=30, content=f"Tournoi {marker}"),
        )
        question = "Retrouve les messages Discord concernant le tournoi dans <#30>."
        planned = PlannedTransport([
            function("rechercher_messages_discord", {
                "recherche": "tournoi", "salon": "<#30>", "jours": 30, "page": 1,
            }),
        ], "Cette synthèse ne doit pas être appelée.")

    async with native_agent(history_ctx, transport=planned) as (agent, transport, _):
        async def revoke_before_synthesis(payload):
            transport.count_calls.append(deepcopy(payload))
            if reads:
                source.denied.add(history_ctx.member.id)
            return 800

        transport.count = revoke_before_synthesis
        with pytest.raises(EvoError):
            await agent.answer(history_ctx, question, 2106)
        assert len(reads) == 1 and marker in json.dumps(reads[0][2], ensure_ascii=False)
        assert len(transport.calls) == expected_calls
        assert all(call["tools"] for call in transport.calls)
        memory = agent.sessions.get(history_ctx.session_key)
        assert memory.discord_read == {}
        assert marker not in memory_data(agent, history_ctx)
        assert not memory.turns and not memory.evidence
        assert history_ctx.proposal is None
