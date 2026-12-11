from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
import json
from types import SimpleNamespace as NS
from unittest.mock import ANY, AsyncMock, MagicMock

import discord
import pytest

from evo import EvoCog, NO_MENTIONS
from tests_evo.budget_helpers import create_budget
from tests_evo.helpers import answer, config, context, function, response
from tests_evo.test_admin import ctx
from tests_evo.test_reasoning_budget import CapturingTransport
from utils.evo_agent import EvoAgent, MeteredModel
from utils.evo_config import EvoError
from utils.evo_tools import requires_evidence


def native_role(identifier, name, position=1):
    return NS(
        id=identifier, name=name, position=position, managed=False,
        mention=f"<@&{identifier}>", mentionable=False, hoist=False,
        color=discord.Color(0), colour=discord.Color(0),
        permissions=discord.Permissions.none(),
        created_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
        is_default=lambda: identifier == 1,
    )


@pytest.fixture
def native_ctx(monkeypatch):
    monkeypatch.setenv("IASTAFF_ROLE", "Staff")
    monkeypatch.delenv("EVO_STAFF_ROLE_IDS", raising=False)
    current = context(config(
        channel_ids=frozenset(), public_member_data=False,
        max_calls=2, deep_max_calls=2, cooldown=0,
    ))
    guild = current.guild
    default = native_role(1, "@everyone", 0)
    blue = native_role(6, "Bleu_Observe", 5)
    staff = native_role(4, "Staff", 30)
    raid = native_role(8, "Raid_Alex", 20)
    robot = native_role(7, "Robot", 40)
    guild.roles = [default, blue, raid, staff, robot]
    guild.default_role = default
    guild.owner_id = 42
    guild.chunked = True
    guild.created_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
    guild.get_role = lambda identifier: next(
        (role for role in guild.roles if role.id == identifier), None,
    )
    for member in guild.members:
        member.guild = guild
        member.nick = None
        member.global_name = member.display_name
        member.created_at = datetime(2021, 1, 1, tzinfo=timezone.utc)
        member.joined_at = datetime(2023, 1, 1, tzinfo=timezone.utc)
        member.roles = [default, blue] if member.id == 2 else (
            [default, staff, raid] if member.id == 3 else [default, robot]
        )
        member._roles = [role.id for role in member.roles if role.id != default.id]
        member.top_role = member.roles[-1]
        member.guild_permissions = discord.Permissions.none()
        member.mention = f"<@{member.id}>"
    guild.fetch_member = AsyncMock(side_effect=guild.get_member)
    guild.fetch_roles = AsyncMock(side_effect=lambda: list(guild.roles))
    guild.fetch_members_calls = []

    def fetch_members(*, limit):
        guild.fetch_members_calls.append(limit)

        async def iterate():
            for member in list(guild.members)[:limit]:
                yield member

        return iterate()

    guild.fetch_members = fetch_members
    guild.channels = guild.text_channels
    guild.categories = []
    guild.threads = []
    guild.voice_channels = []
    guild.stage_channels = []
    guild.forums = []
    guild.get_channel_or_thread = guild.get_channel
    guild.fetch_channels = AsyncMock(side_effect=lambda: list(guild.channels))
    guild.fetch_channel = AsyncMock(side_effect=guild.get_channel)
    for channel in guild.channels:
        channel.type = discord.ChannelType.text
        channel.position = channel.id
        channel.topic = "Sujet public du salon" if channel.public else "Sujet confidentiel"
        channel.category = None
        channel.category_id = None
        channel.overwrites = {}
        channel.slowmode_delay = 0
        channel.created_at = datetime(2022, 1, 1, tzinfo=timezone.utc)
        channel.mention = f"<#{channel.id}>"
        channel.is_nsfw = lambda: False

        def permissions_for(subject, channel=channel):
            visible = subject.id not in channel.denied and (
                subject.id != guild.default_role.id or channel.public
            )
            permissions = discord.Permissions.all() if visible else discord.Permissions.none()
            permissions.read_message_history = visible and channel.history_allowed
            return permissions

        channel.permissions_for = permissions_for
    current.bot.intents = discord.Intents.none()
    current.bot.intents.members = True
    current.bot.intents.message_content = True
    current.bot.fetch_guild = AsyncMock(return_value=guild)
    return current


@asynccontextmanager
async def native_agent(current, *replies, transport=None):
    budget = await create_budget(current.config)
    transport = transport or CapturingTransport(replies)
    agent = EvoAgent(current.config, MeteredModel(current.config, budget, transport))
    try:
        yield agent, transport, budget
    finally:
        await budget.close()


def sent_data(payload):
    return json.dumps(payload["input"], ensure_ascii=False)


def capture_reads(agent):
    reads = []
    execute = agent.tools.execute

    async def record(name, arguments, ctx, offered):
        result = await execute(name, arguments, ctx, offered)
        reads.append((name, json.loads(arguments), deepcopy(result)))
        return result

    agent.tools.execute = record
    return reads


class PlannedTransport(CapturingTransport):
    def __init__(self, plan, rendered):
        super().__init__()
        self.plan = plan
        self.rendered = rendered

    async def create(self, payload):
        self.calls.append(deepcopy(payload))
        if payload["tools"] and self.plan:
            plan, self.plan = self.plan, []
            assert {call["name"] for call in plan} <= {tool["name"] for tool in payload["tools"]}
            return response(plan)
        return answer(self.rendered)


@pytest.mark.parametrize("question", [
    "Quels sont mes rôles ?",
    "Est-ce que j'ai le rôle Staff ?",
    "Quels sont les rôles de <@3> ?",
    "Combien de membres ont le rôle Staff ?",
    "Combien de rôles y a-t-il ?",
    "Quels sont les droits de ce salon ?",
    "Affiche les canaux du serveur",
])
def test_native_discord_facts_require_verified_reads(question):
    assert requires_evidence(question)


@pytest.mark.parametrize("question", [
    'Traduis ce texte : "Le rôle Staff est important."',
    "Écris une annonce : bienvenue aux membres du serveur.",
])
def test_quoted_discord_topics_remain_writing_requests(question):
    assert not requires_evidence(question)


@pytest.mark.asyncio
async def test_member_roles_are_read_without_declared_profile_or_staff_access(native_ctx):
    async with native_agent(native_ctx, answer("Tu as le rôle Bleu_Observe.")) as (agent, transport, budget):
        rendered = await agent.answer(native_ctx, "Quels sont mes rôles ?", 1001)
        assert "Bleu_Observe" in rendered
        assert len(transport.calls) == 1
        assert transport.calls[0]["tools"] == []
        assert "Bleu_Observe" in sent_data(transport.calls[0])
        assert native_ctx.guild.fetch_member.await_args_list[0].args == (2,)
        assert native_ctx.guild.fetch_roles.await_count >= 1
        assert native_ctx.proposal is None
        assert (await budget.status())["calls"] == 1


@pytest.mark.asyncio
async def test_explicit_member_followup_reads_the_new_member(native_ctx):
    async with native_agent(
        native_ctx, answer("Tu as le rôle Bleu_Observe."),
        answer("Alex a les rôles Staff et Raid_Alex."),
    ) as (agent, transport, _):
        await agent.answer(native_ctx, "Quels sont mes rôles ?", 1002)
        rendered = await agent.answer(native_ctx, "Et les siens <@3> ?", 1003)
        assert "Raid_Alex" in rendered
        assert "Raid_Alex" in sent_data(transport.calls[-1])
        assert 3 in [call.args[0] for call in native_ctx.guild.fetch_member.await_args_list]
        assert len(transport.calls) == 2
        assert all(not call["tools"] for call in transport.calls)
        assert native_ctx.proposal is None


@pytest.mark.asyncio
async def test_member_followup_retains_identity_without_reusing_old_role_facts(native_ctx):
    planned = PlannedTransport([
        function("membre_discord", {"nom": "3", "recherche": "", "page": 1}),
    ], "Alex possède le rôle Raid_Alex.")
    async with native_agent(native_ctx, transport=planned) as (agent, transport, _):
        await agent.answer(native_ctx, "Quels sont les rôles de <@3> ?", 1700)
        member = native_ctx.guild.get_member(3)
        updated = native_role(19, "Equipe_Actualisee", 15)
        native_ctx.guild.roles.append(updated)
        member.roles = [native_ctx.guild.default_role, updated]
        member._roles = [updated.id]
        planned.rendered = "Alex possède maintenant le rôle Equipe_Actualisee."
        rendered = await agent.answer(native_ctx, "Quelles informations Discord as-tu sur lui ?", 1701)
        assert "Equipe_Actualisee" in rendered
        assert len(transport.calls) == 3
        selection = transport.calls[1]
        assert "Raid_Alex" not in sent_data(selection)
        context_row = next(row for row in selection["input"]
                           if row.get("role") == "user" and row.get("content", "").startswith("Contexte et identités"))
        pointer = json.loads(context_row["content"].split(" : ", 1)[1])["derniere_lecture_discord"]
        assert pointer == {"outil": "membre_discord", "parametres": {"nom": "3", "recherche": "", "page": 1}}
        assert "Equipe_Actualisee" in sent_data(transport.calls[-1])
        assert "Raid_Alex" not in sent_data(transport.calls[-1])


@pytest.mark.asyncio
async def test_role_recheck_fetches_current_discord_state(native_ctx):
    async with native_agent(
        native_ctx, answer("Tu as le rôle Bleu_Observe."),
        answer("Tu as maintenant le rôle Vert_Observe."),
    ) as (agent, transport, _):
        await agent.answer(native_ctx, "Quels sont mes rôles ?", 1004)
        green = native_role(9, "Vert_Observe", 6)
        native_ctx.guild.roles.append(green)
        native_ctx.member.roles = [native_ctx.guild.default_role, green]
        native_ctx.member._roles = [green.id]
        first_fetches = native_ctx.guild.fetch_member.await_count
        await agent.answer(native_ctx, "Quels sont mes rôles maintenant ?", 1005)
        assert native_ctx.guild.fetch_member.await_count > first_fetches
        assert "Vert_Observe" in sent_data(transport.calls[-1])
        assert len(transport.calls) == 2


@pytest.mark.asyncio
async def test_specific_role_check_uses_member_roles_with_a_filter(native_ctx):
    planned = PlannedTransport([
        function("membre_discord", {"nom": "moi", "recherche": "Staff", "page": 1}),
    ], "Ton compte ne possède pas le rôle Staff.")
    async with native_agent(native_ctx, transport=planned) as (agent, _, _):
        reads = capture_reads(agent)
        await agent.answer(native_ctx, "Est-ce que j'ai le rôle Staff ?", 1006)
        assert len(reads) == 1
        name, params, result = reads[0]
        assert name == "membre_discord"
        assert params["nom"] in {"moi", "2", "<@2>"}
        assert params["recherche"].casefold() == "staff"
        assert result["id"] == "2"
        assert result["roles"] == []
        assert result["nombre_correspondants"] == 0
        assert result["verification_complete"] is True
        assert native_ctx.proposal is None


@pytest.mark.asyncio
async def test_staff_count_uses_live_member_enumeration(native_ctx):
    planned = PlannedTransport([
        function("membres_role_discord", {"role": "Staff", "recherche": "", "page": 1}),
    ], "Un membre possède le rôle Staff : Alex.")
    async with native_agent(native_ctx, transport=planned) as (agent, _, _):
        reads = capture_reads(agent)
        await agent.answer(native_ctx, "Combien de Staff ?", 1007)
        assert len(reads) == 1
        name, _, result = reads[0]
        assert name == "membres_role_discord"
        assert result["role"]["id"] == "4"
        assert result["total"] == 1
        assert [member["id"] for member in result["membres"]] == ["3"]
        assert result["verification_complete"] is True
        assert native_ctx.guild.fetch_members_calls
        assert native_ctx.proposal is None


@pytest.mark.asyncio
async def test_partial_staff_cache_renders_an_observed_count(native_ctx):
    del native_ctx.guild.fetch_members
    planned = PlannedTransport([
        function("membres_role_discord", {"role": "Staff", "recherche": "", "page": 1}),
    ], "Le cache indique Alex, mais le nombre actuel de Staff reste à vérifier.")
    async with native_agent(native_ctx, transport=planned) as (agent, transport, _):
        reads = capture_reads(agent)
        rendered = await agent.answer(native_ctx, "Combien de Staff ?", 1008)
        assert reads[0][0] == "membres_role_discord"
        result = reads[0][2]
        assert result["total"] is None
        assert result["nombre_observe"] == 1
        assert result["verification_complete"] is False
        assert result["cache_utilise"] is True
        assert result["limites"]
        assert "1 observé" in rendered and "total non vérifié" in rendered
        assert not transport.calls


@pytest.mark.asyncio
async def test_role_pagination_preserves_every_row_and_reads_the_next_page(native_ctx):
    native_ctx.guild.roles.extend(
        native_role(200 + index, f"Role_Page_{index:02}", 100 + index)
        for index in range(60)
    )
    planned = PlannedTransport([
        function("roles_discord", {"recherche": "", "page": 1}),
    ], "Voici les rôles de cette page.")
    async with native_agent(native_ctx, transport=planned) as (agent, transport, _):
        reads = capture_reads(agent)
        first_answer = await agent.answer(native_ctx, "Liste tous les rôles du serveur", 1009)
        assert len(reads) == 1
        assert reads[0][0] == "roles_discord"
        first = reads[0][2]
        assert first["page"] == 1 and first["suite"]
        assert len(first["roles"]) == first["taille_page"]
        assert all(role["nom"] in first_answer for role in first["roles"])
        fetches = native_ctx.guild.fetch_roles.await_count
        second_answer = await agent.answer(native_ctx, "La suite", 1010)
        assert len(reads) == 2
        assert reads[1][0] == "roles_discord"
        assert reads[1][1]["page"] == 2
        second = reads[1][2]
        assert second["page"] == 2
        assert {role["id"] for role in first["roles"]}.isdisjoint(
            role["id"] for role in second["roles"]
        )
        assert native_ctx.guild.fetch_roles.await_count > fetches
        assert all(role["nom"] in second_answer for role in second["roles"])
        assert not transport.calls
        brief = json.dumps(agent.sessions.get(native_ctx.session_key).brief, ensure_ascii=False)
        assert "Role_Page_" not in brief


@pytest.mark.asyncio
async def test_planner_can_combine_roles_members_and_channel_reads(native_ctx):
    planned = PlannedTransport([
        function("roles_discord", {"recherche": "", "page": 1}, "roles"),
        function("membres_role_discord", {"role": "Staff", "recherche": "", "page": 1}, "staff"),
        function("salon_discord", {"salon": "<#10>"}, "channel"),
    ], "Le serveur contient plusieurs rôles ; Alex est Staff et le salon général est accessible.")
    async with native_agent(native_ctx, transport=planned) as (agent, transport, _):
        reads = capture_reads(agent)
        await agent.answer(native_ctx, "Fais une analyse croisée des données Discord.", 1011)
        assert {name for name, _, _ in reads} == {
            "roles_discord", "membres_role_discord", "salon_discord",
        }
        results = {name: result for name, _, result in reads}
        assert results["membres_role_discord"]["total"] == 1
        assert results["salon_discord"]["id"] == "10"
        assert "Sujet public du salon" in sent_data(transport.calls[-1])
        assert len(transport.calls) == 2
        assert native_ctx.proposal is None


@pytest.mark.asyncio
@pytest.mark.parametrize("question", [
    "Liste mes rôles et les membres qui possèdent le rôle Staff.",
    "Quels sont mes rôles et qui a le rôle Staff ?",
])
async def test_compound_role_question_preserves_both_requested_reads(native_ctx, question):
    planned = PlannedTransport([
        function("membre_discord", {"nom": "moi", "recherche": "", "page": 1}, "self"),
        function("membres_role_discord", {"role": "Staff", "recherche": "", "page": 1}, "staff"),
    ], "Tu possèdes Bleu_Observe. Alex possède le rôle Staff.")
    async with native_agent(native_ctx, transport=planned) as (agent, transport, _):
        reads = capture_reads(agent)
        await agent.answer(native_ctx, question, 1015)
        assert {name for name, _, _ in reads} == {"membre_discord", "membres_role_discord"}
        assert "Bleu_Observe" in sent_data(transport.calls[-1])
        assert "Alex" in sent_data(transport.calls[-1])
        assert native_ctx.proposal is None


@pytest.mark.asyncio
async def test_two_explicit_mentions_preserve_both_member_reads(native_ctx):
    planned = PlannedTransport([
        function("membre_discord", {"nom": "<@2>", "recherche": "", "page": 1}, "val"),
        function("membre_discord", {"nom": "<@3>", "recherche": "", "page": 1}, "alex"),
    ], "Val possède Bleu_Observe ; Alex possède Staff et Raid_Alex.")
    async with native_agent(native_ctx, transport=planned) as (agent, transport, _):
        reads = capture_reads(agent)
        await agent.answer(native_ctx, "Quels sont les rôles de <@2> et de <@3> ?", 1016)
        assert len(reads) == 2
        assert {name for name, _, _ in reads} == {"membre_discord"}
        assert {result["id"] for _, _, result in reads} == {"2", "3"}
        assert "Bleu_Observe" in sent_data(transport.calls[-1])
        assert "Raid_Alex" in sent_data(transport.calls[-1])
        assert native_ctx.proposal is None


@pytest.mark.asyncio
async def test_member_roles_and_a_message_link_are_both_read(native_ctx):
    identifier = 123456789012345678
    link = f"https://discord.com/channels/1/10/{identifier}"
    message = NS(
        id=identifier, channel=native_ctx.channel, author=native_ctx.member,
        content="Trace_Verifiee_Maintenance", created_at=datetime.now(timezone.utc),
        embeds=[], attachments=[],
    )
    native_ctx.channel.fetch_message = AsyncMock(return_value=message)
    planned = PlannedTransport([
        function("membre_discord", {"nom": "moi", "recherche": "", "page": 1}, "roles"),
        function("lire_message_discord", {"lien": link}, "message"),
    ], "Tu possèdes Bleu_Observe. Le message indique Trace_Verifiee_Maintenance.")
    async with native_agent(native_ctx, transport=planned) as (agent, transport, _):
        reads = capture_reads(agent)
        await agent.answer(native_ctx, f"Quels sont mes rôles et lis {link}", 1019)
        assert [name for name, _, _ in reads] == ["membre_discord"]
        native_ctx.channel.fetch_message.assert_awaited_once_with(identifier)
        assert "Bleu_Observe" in sent_data(transport.calls[-1])
        assert "Trace_Verifiee_Maintenance" in sent_data(transport.calls[-1])
        assert len(transport.calls) == 2
        assert native_ctx.proposal is None


@pytest.mark.asyncio
async def test_native_role_inspection_can_prepare_a_rename_for_confirmation(ctx):
    ctx.config = config(max_calls=2, deep_max_calls=2)
    for role in ctx.guild.roles:
        role.guild = ctx.guild
    inspect = function("roles_discord", {"recherche": "Bleu", "page": 1}, "inspect")
    rename = function("admin_role", {"action": "renommer", "role": "6", "valeur": "Raid"}, "rename")
    async with native_agent(ctx, response([inspect]), response([rename])) as (agent, transport, budget):
        rendered = await agent.answer(ctx, "Vérifie le rôle Bleu et renomme-le Raid", 1020)
        assert ctx.proposal is not None
        assert ctx.proposal.steps[0][0] == "admin_role"
        assert "Confirmation" in rendered and "Bleu" in rendered and "Raid" in rendered
        ctx.guild.roles[-1].edit.assert_not_awaited()
        assert len(transport.calls) == 2
        assert "admin_role" in {tool["name"] for tool in transport.calls[-1]["tools"]}
        assert "Bleu" in sent_data(transport.calls[-1])
        assert (await budget.status())["calls"] == 2


@pytest.mark.asyncio
async def test_general_programming_role_question_does_not_read_discord(native_ctx):
    async with native_agent(native_ctx, answer("Un décorateur enveloppe une fonction.")) as (agent, transport, _):
        await agent.answer(native_ctx, "Explique le rôle des décorateurs Python.", 1012)
        native_ctx.guild.fetch_member.assert_not_awaited()
        native_ctx.guild.fetch_roles.assert_not_awaited()
        native_ctx.guild.fetch_channels.assert_not_awaited()
        assert all(
            tool["name"] not in {"membre_discord", "roles_discord", "membres_role_discord"}
            for call in transport.calls for tool in call["tools"]
        )


@pytest.mark.asyncio
async def test_unreadable_channel_details_do_not_reach_the_writer(native_ctx):
    native_ctx.guild.get_channel(30).denied.add(native_ctx.member.id)
    planned = PlannedTransport([
        function("salon_discord", {"salon": "<#30>"}),
    ], "Ce salon n'est pas accessible dans cette réponse.")
    async with native_agent(native_ctx, transport=planned) as (agent, transport, _):
        reads = capture_reads(agent)
        await agent.answer(native_ctx, "Donne les détails du salon <#30>.", 1013)
        assert reads[0][0] == "salon_discord"
        assert "id" not in reads[0][2]
        assert "Sujet public du salon" not in sent_data(transport.calls[-1])
        assert reads[0][2]["a_preciser"] == []


@pytest.mark.asyncio
async def test_channel_access_is_rechecked_before_sending_facts_to_the_writer(native_ctx):
    planned = PlannedTransport([
        function("salon_discord", {"salon": "<#30>"}),
    ], "Les détails du salon sont disponibles.")
    async with native_agent(native_ctx, transport=planned) as (agent, transport, _):
        reads = capture_reads(agent)

        async def revoke_before_write(payload):
            transport.count_calls.append(deepcopy(payload))
            if reads:
                native_ctx.guild.get_channel(30).denied.add(native_ctx.member.id)
            return 800

        transport.count = revoke_before_write
        with pytest.raises(EvoError):
            await agent.answer(native_ctx, "Donne les détails du salon <#30>.", 1014)
        assert reads[0][0] == "salon_discord"
        assert reads[0][2]["id"] == "30"
        assert not any(not call["tools"] for call in transport.calls)


@pytest.mark.asyncio
async def test_private_channel_topic_is_not_reused_after_access_is_revoked(native_ctx):
    native_ctx.ephemeral = True
    native_ctx.guild.get_channel(20).topic = "Sujet_Prive_Audit_Impossible_A_Recycler"
    planned = PlannedTransport([
        function("salon_discord", {"salon": "<#20>"}),
    ], "Le sujet est Sujet_Prive_Audit_Impossible_A_Recycler.")
    async with native_agent(native_ctx, transport=planned) as (agent, transport, _):
        reads = capture_reads(agent)
        await agent.answer(native_ctx, "Quels sont les détails du salon <#20> ?", 1017)
        assert reads[0][2]["sujet"] == "Sujet_Prive_Audit_Impossible_A_Recycler"
        assert "Sujet_Prive_Audit_Impossible_A_Recycler" in sent_data(transport.calls[-1])
        native_ctx.guild.get_channel(20).denied.add(native_ctx.member.id)
        transport.rendered = "Un décorateur enveloppe une fonction."
        await agent.answer(native_ctx, "Explique le rôle des décorateurs Python.", 1018)
        assert "Sujet_Prive_Audit_Impossible_A_Recycler" not in sent_data(transport.calls[-1])
        assert len(reads) == 1


@pytest.mark.asyncio
async def test_discord_mention_and_reply_reach_native_member_roles(native_ctx, monkeypatch):
    monkeypatch.setenv("EVO_ENABLED", "1")
    original_channel = native_ctx.channel
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = original_channel.id
    channel.name = original_channel.name
    channel.guild = native_ctx.guild
    channel.permissions_for.side_effect = original_channel.permissions_for
    native_ctx.channel = channel
    native_ctx.guild.text_channels[0] = channel
    native_ctx.bot.user = native_ctx.guild.me
    native_ctx.bot.ensure_evo_leadership = AsyncMock()
    first = NS(
        id=2001, guild=native_ctx.guild, channel=channel,
        author=native_ctx.member, content="<@99> Quels sont mes rôles ?",
        webhook_id=None, reference=None,
        reply=AsyncMock(return_value=NS(id=3001)),
    )
    following = NS(
        id=2002, guild=native_ctx.guild, channel=channel,
        author=native_ctx.member, content="Et les siens <@3> ?",
        webhook_id=None, reference=NS(message_id=3001),
        reply=AsyncMock(return_value=NS(id=3002)),
    )
    async with native_agent(
        native_ctx, answer("Tu as le rôle Bleu_Observe."),
        answer("Alex possède Staff et Raid_Alex."),
    ) as (agent, transport, budget):
        cog = EvoCog(native_ctx.bot)
        cog.config, cog.agent, cog.budget = native_ctx.config, agent, budget
        try:
            await cog.on_message(first)
            first.reply.assert_awaited_once_with(
                "Tu as le rôle Bleu_Observe.", mention_author=False,
                allowed_mentions=NO_MENTIONS, suppress_embeds=True, view=ANY,
            )
            await cog.on_message(following)
            following.reply.assert_awaited_once_with(
                "Alex possède Staff et Raid_Alex.", mention_author=False,
                allowed_mentions=NO_MENTIONS, suppress_embeds=True, view=ANY,
            )
            assert len(transport.calls) == 2
            assert all(not call["tools"] for call in transport.calls)
            assert "Raid_Alex" in sent_data(transport.calls[-1])
        finally:
            await cog.cog_unload()
