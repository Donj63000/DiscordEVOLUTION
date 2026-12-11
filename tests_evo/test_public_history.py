import hashlib
from types import SimpleNamespace as NS

import discord
import pytest

from tests_evo.test_discord_info import channel_data, native, thread_data
from tests_evo.test_discord_info_workflow import capture_reads, native_agent
from tests_evo.test_images import input_image
from tests_evo.test_media_tasks import enable_media
from tests_evo.test_publication import publication
from tests_evo.test_publication_reads import ACTIVITY_REQUEST, activities_for, activity_response
from tests_evo.test_publication_workflow import approval_view, configure_cog, publication_response, source_message
from utils.evo_config import EvoError
from utils.evo_guild_content import activities, activity_members
from utils.evo_media import MediaAsset
from utils.evo_publication import execute_publication, prepare_publication, publication_read_context
from utils.evo_safety import public_history


pytestmark = pytest.mark.asyncio


def restrict_history(ctx, identifier):
    history = str(discord.Permissions(read_message_history=True).value)
    rules = [{"id": str(identifier), "type": 0, "allow": "0", "deny": history},
             *[{"id": str(person.id), "type": 1, "allow": history, "deny": "0"} for person in (ctx.member, ctx.guild.me)]]
    ctx.channel._fill_overwrites(channel_data(ctx.channel.id, ctx.channel.name, rules))
    assert all(ctx.channel.permissions_for(person).read_message_history for person in (ctx.member, ctx.guild.me))


@pytest.mark.parametrize("identifier", [1, 777])
async def test_history_restrictions_filter_current_activity_and_thread_but_preserve_private_read(publication, identifier):
    ctx = publication.ctx
    calendar = activities_for(publication)
    calendar.events_for_guild.return_value["public"]["channel_id"] = ctx.channel.id
    restrict_history(ctx, identifier)
    thread = discord.Thread(guild=ctx.guild, state=publication.state, data=thread_data(private=False))
    assert not public_history(thread, ctx.guild)
    reading = publication_read_context(ctx)
    assert (await activities(reading, "", 7))["activites"] == []
    assert (await activity_members(reading, "public"))["statut"] == "introuvable"
    assert not reading._publication_read_channels
    ctx.ephemeral = True
    private = await activity_members(ctx, "public")
    assert [row["id"] for row in private["membres"]] == ["2", "3"]


async def test_confirmation_rechecks_current_activity_history(publication, monkeypatch):
    ctx = publication.ctx
    calendar = activities_for(publication)
    calendar.events_for_guild.return_value["public"]["channel_id"] = ctx.channel.id
    async with native_agent(ctx, activity_response(), publication_response("Donjon Bworker demain.")) as (agent, _, budget):
        reads = capture_reads(agent)
        cog, _ = configure_cog(publication, agent, budget, monkeypatch)
        await agent.answer(ctx, ACTIVITY_REQUEST, 7010)
        assert reads[0][2]["activites"][0]["source"] == "https://discord.com/channels/1/10/6060"
        proposal = approval_view(cog, ctx)
        try:
            restrict_history(ctx, 777)
            assert await proposal.text_decision(source_message(ctx, 8010, "confirme", NS(message_id=5000)), True)
            assert "lecture Discord" in proposal.message.edit.await_args.kwargs["content"]
            assert not publication.sent
        finally:
            proposal.stop()


@pytest.mark.parametrize("target", [10, 30])
async def test_historical_image_checks_public_history_at_preview_and_send(publication, target):
    enable_media(publication)
    ctx = publication.ctx
    ctx.publication_target = str(target)
    picture = input_image()
    ctx.media_asset = MediaAsset(picture, hashlib.sha256(picture.data).hexdigest(), ctx.session_key, True)
    args = {"salon": str(target), "texte": "Affiche de la sortie"}
    _, plan = await prepare_publication(ctx, args)
    restrict_history(ctx, 1)
    with pytest.raises(EvoError, match="historique source"):
        await prepare_publication(ctx, args)
    result = await execute_publication(ctx, plan)
    assert not result["action_effectuee"] and "historique source" in result["message"]
    assert not publication.sent
