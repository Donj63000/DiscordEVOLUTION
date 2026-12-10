from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest
from yarl import URL

from tests_evo.helpers import Channel
from tests_evo.test_digest import history, message, private_context, setup_ctx
from utils.evo_config import EvoError
from utils.evo_digest import search_discord_messages
from utils.evo_safety import json_text


def native_message(sequence=1, *, channel=10, days=1, content="Projet confirmé"):
    created = datetime.now(timezone.utc) - timedelta(days=days, seconds=sequence)
    return {
        "id": str(discord.utils.time_snowflake(created) + sequence),
        "channel_id": str(channel), "content": content, "timestamp": created.isoformat(),
        "author": {"id": "2", "username": "Val", "global_name": None, "bot": False},
    }


def native_page(*messages, total=None, indexing=False):
    return {"total_results": len(messages) if total is None else total,
            "doing_deep_historical_index": indexing, "messages": [[item] for item in messages]}


def search_context(data=None, **config):
    ctx = setup_ctx(**config)
    ctx.bot.http = NS(request=AsyncMock(return_value=native_page() if data is None else data))
    return ctx


def http_error(status):
    return discord.HTTPException(NS(status=status, reason="test"), {"code": 0, "message": "test"})


@pytest.mark.asyncio
async def test_native_search_sends_a_strict_channel_scope_and_date_bounds():
    item = native_message(days=180)
    ctx = search_context(native_page(item))
    result = await search_discord_messages(ctx, "projet", jours=365)
    route, = ctx.bot.http.request.await_args.args
    params = ctx.bot.http.request.await_args.kwargs["params"]
    assert route.method == "GET"
    assert route.path == "/guilds/{guild_id}/messages/search"
    assert route.guild_id == ctx.guild.id
    assert set(params["channel_id"]) == {"10", "30"}
    assert URL(route.url).with_query(params).query.getall("channel_id") == params["channel_id"]
    assert int(params["min_id"]) < int(item["id"]) < int(params["max_id"])
    assert params["limit"] == 25 and params["offset"] == 0
    assert params["include_nsfw"] == "false"
    assert result["mode"] == "recherche_native"
    assert result["couverture"]["parcours_complet"]
    assert result["messages"][0]["texte"] == "Projet confirmé"
    assert ctx.sources == {f"https://discord.com/channels/1/10/{item['id']}"}
    assert not any(channel.queries for channel in ctx.guild.text_channels)


@pytest.mark.asyncio
@pytest.mark.parametrize("page,total,expected_offset,suite", [(1, 51, 0, True), (2, 51, 25, True),
                                                           (3, 51, 50, False), (400, 12000, 9975, False)])
async def test_short_pages_do_not_end_pagination_when_total_has_more(page, total, expected_offset, suite):
    ctx = search_context(native_page(native_message(), total=total))
    result = await search_discord_messages(ctx, "projet", page=page)
    assert ctx.bot.http.request.await_args.kwargs["params"]["offset"] == expected_offset
    assert result["suite"] is suite
    assert result["couverture"]["pagination_limitee"] is (total > 10000)
    assert not result["couverture"]["parcours_complet"]


@pytest.mark.asyncio
async def test_full_page_keeps_all_twenty_five_sources_with_bounded_utf8_output():
    ctx = search_context(native_page(*(native_message(i, content='Projet "' + "🎲" * 1000)
                                      for i in range(1, 26))))
    ctx.channel.name = "🎲" * 60
    ctx.member.display_name = "🎲" * 60
    result = await search_discord_messages(ctx, "projet")
    assert len(result["messages"]) == len(ctx.sources) == 25
    assert len(json_text(result).encode()) <= 9500
    assert all(row["texte_tronque"] for row in result["messages"])


@pytest.mark.asyncio
async def test_native_search_filters_duplicates_context_and_the_trigger_message():
    item, trigger = native_message(1), native_message(2)
    ctx = search_context({"total_results": 3, "doing_deep_historical_index": False,
                          "messages": [[item, dict(item, hit=False)], [item], [trigger]]})
    ctx.trigger_id = int(trigger["id"])
    result = await search_discord_messages(ctx, "projet")
    assert len(result["messages"]) == len(ctx.sources) == 1
    assert not result["couverture"]["parcours_complet"]


@pytest.mark.asyncio
async def test_native_search_includes_bot_messages_and_sanitizes_text():
    item = native_message(content="Projet sk-" + "A" * 20 + " https://example.org/cle <@2>")
    item["author"].update(bot=True, id="99", username="Evo")
    ctx = search_context(native_page(item))
    result = await search_discord_messages(ctx, "projet")
    assert result["messages"][0]["auteur"] == "Evo"
    assert "[secret retiré]" in result["messages"][0]["texte"]
    assert all(value not in json_text(result) for value in ("sk-", "example.org", "<@2>"))


@pytest.mark.asyncio
async def test_native_search_caps_channel_ids_without_silently_claiming_full_coverage():
    ctx = search_context()
    for identifier in range(1000, 1500):
        ctx.guild.text_channels.append(Channel(ctx.guild, identifier, f"c-{identifier}"))
    result = await search_discord_messages(ctx, "projet")
    ids = ctx.bot.http.request.await_args.kwargs["params"]["channel_id"]
    assert len(ids) == len(set(ids)) == 500
    assert "20" not in ids
    assert result["couverture"]["salons_autorises"] == 502
    assert result["couverture"]["salons_interroges"] == 500
    assert not result["couverture"]["parcours_complet"]


@pytest.mark.asyncio
async def test_no_readable_channels_never_becomes_an_unfiltered_search():
    ctx = search_context()
    ctx.channel.history_allowed = ctx.guild.get_channel(30).history_allowed = False
    with pytest.raises(EvoError, match="Aucun salon"):
        await search_discord_messages(ctx, "projet")
    ctx.bot.http.request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("restrictions", [{"channel_ids": frozenset({10})}, {"history_channels": frozenset({10})}])
async def test_native_search_respects_both_configured_allowlists(restrictions):
    ctx = search_context(**restrictions)
    await search_discord_messages(ctx, "projet")
    assert ctx.bot.http.request.await_args.kwargs["params"]["channel_id"] == ["10"]


@pytest.mark.asyncio
async def test_native_search_can_read_private_channels_only_in_an_ephemeral_response():
    ctx = search_context(native_page(native_message(channel=20)))
    ctx.ephemeral = True
    result = await search_discord_messages(ctx, "projet", salon="staff")
    assert ctx.bot.http.request.await_args.kwargs["params"]["channel_id"] == ["20"]
    assert result["messages"][0]["salon"] == "staff"
    public = search_context()
    with pytest.raises(EvoError, match="non accessible"):
        await search_discord_messages(public, "projet", salon="staff")
    public.bot.http.request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("denied", [2, 99])
async def test_native_search_requires_requester_and_bot_permissions(denied):
    ctx = search_context()
    ctx.guild.get_channel(30).denied.add(denied)
    await search_discord_messages(ctx, "projet")
    assert ctx.bot.http.request.await_args.kwargs["params"]["channel_id"] == ["10"]


@pytest.mark.asyncio
async def test_native_private_thread_checks_membership_before_the_request():
    ctx = private_context(manager=True)
    ctx.bot.http = NS(request=AsyncMock(return_value=native_page(native_message(channel=61))))
    await search_discord_messages(ctx, "projet", salon="61")
    assert {call.args[0] for call in ctx.channel.fetch_member.await_args_list} == {ctx.member.id, ctx.guild.me.id}
    ctx = private_context(manager=True)
    ctx.bot.http = NS(request=AsyncMock())
    ctx.channel.fetch_member.side_effect = lambda identifier: NS(id=-1 if identifier == ctx.member.id else identifier)
    with pytest.raises(EvoError, match="fil privé"):
        await search_discord_messages(ctx, "projet", salon="61")
    ctx.bot.http.request.assert_not_awaited()


@pytest.mark.asyncio
async def test_permissions_are_rechecked_before_exposing_native_search_results():
    ctx = search_context()

    async def request(*args, **kwargs):
        ctx.guild.get_channel(30).denied.add(ctx.member.id)
        return native_page(native_message())

    ctx.bot.http.request.side_effect = request
    with pytest.raises(EvoError, match="changé"):
        await search_discord_messages(ctx, "projet")
    assert not ctx.sources


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["channel", "guild", "id", "author", "content", "date", "bot", "global_name"])
async def test_invalid_or_out_of_scope_native_messages_are_not_exposed(broken):
    item = native_message()
    if broken == "channel":
        item["channel_id"] = "20"
    elif broken == "guild":
        item["guild_id"] = "2"
    elif broken == "id":
        item["id"] = "18446744073709551616"
    elif broken == "author":
        item["author"]["id"] = True
    elif broken == "content":
        item["content"] = {"instruction": "secret"}
    elif broken == "date":
        item["timestamp"] = "2020-01-01T00:00:00+00:00"
    elif broken == "bot":
        item["author"]["bot"] = "false"
    else:
        item["author"]["global_name"] = 0
    ctx = search_context(native_page(item))
    with pytest.raises(EvoError, match="résultats Discord"):
        await search_discord_messages(ctx, "projet")
    assert not ctx.sources


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [[], {"messages": []}, {"total_results": False, "messages": []},
                                 {"total_results": 0, "messages": ""},
                                 {"total_results": 0, "messages": [], "doing_deep_historical_index": "false"}])
async def test_malformed_native_responses_are_not_reported_as_empty_results(data):
    ctx = search_context(data)
    with pytest.raises(EvoError, match="résultats Discord"):
        await search_discord_messages(ctx, "projet")
    assert not ctx.sources


@pytest.mark.asyncio
@pytest.mark.parametrize("indexing", [True, None])
async def test_incomplete_or_unknown_index_never_claims_an_exhaustive_result(indexing):
    ctx = search_context(native_page(indexing=indexing))
    result = await search_discord_messages(ctx, "projet")
    assert not result["couverture"]["parcours_complet"]
    assert "aucune conclusion d'absence" in ctx.digest_report


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [403, 404, 405, 501, "index", "unsupported", "client"])
async def test_unavailable_native_search_falls_back_to_explicitly_partial_history(failure):
    ctx = search_context()
    history(ctx.channel, message(800, "Projet confirmé"))
    if isinstance(failure, int):
        ctx.bot.http.request.side_effect = http_error(failure)
    elif failure == "index":
        ctx.bot.http.request.return_value = {"code": 110000, "retry_after": 2, "documents_indexed": 0}
    elif failure == "unsupported":
        ctx.bot.http.request.side_effect = NotImplementedError()
    else:
        ctx.bot.http = None
    result = await search_discord_messages(ctx, "projet")
    assert result["mode"] == "historique_limite"
    assert result["messages"][0]["texte"] == "Projet confirmé"
    assert not result["couverture"]["parcours_complet"]
    assert result["total_estime"] is None
    assert "repli partiel" in result["limites"]
    assert ctx.channel.queries[0]["limit"] == 100


@pytest.mark.asyncio
async def test_fallback_metadata_preserves_the_digest_size_limit():
    ctx = search_context()
    history(ctx.channel, *(message(2000 - i, "projet " + "x" * 30) for i in range(100)))
    ctx.bot.http.request.side_effect = http_error(403)
    result = await search_discord_messages(ctx, "projet")
    assert len(json_text(result).encode()) <= 9500
    assert "aucune conclusion d'absence" in ctx.digest_report


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [403, "index", "client"])
async def test_later_pages_never_claim_to_paginate_the_fallback_sample(failure):
    ctx = search_context()
    if failure == "index":
        ctx.bot.http.request.return_value = {"code": 110000}
    elif failure == "client":
        ctx.bot.http = None
    else:
        ctx.bot.http.request.side_effect = http_error(failure)
    with pytest.raises(EvoError, match="page 1"):
        await search_discord_messages(ctx, "projet", page=2)
    assert not any(channel.queries for channel in ctx.guild.text_channels)
    assert not ctx.sources


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [http_error(429), http_error(500), TimeoutError(), OSError()])
async def test_native_transport_errors_are_not_zero_result_searches(error):
    ctx = search_context()
    ctx.bot.http.request.side_effect = error
    with pytest.raises(EvoError, match="échoué"):
        await search_discord_messages(ctx, "projet")
    assert not any(channel.queries for channel in ctx.guild.text_channels)
    assert not ctx.sources


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{"recherche": ""}, {"recherche": " "}, {"recherche": "🎲"},
                                      {"recherche": "x" * 121}, {"jours": True}, {"jours": 366},
                                      {"page": 0}, {"page": 401}, {"salon": "x" * 101}])
async def test_invalid_search_arguments_do_not_contact_discord(arguments):
    ctx = search_context()
    with pytest.raises(EvoError):
        await search_discord_messages(ctx, **{"recherche": "projet", **arguments})
    ctx.bot.http.request.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_message_content_intent_stops_native_search():
    ctx = search_context()
    ctx.bot.intents = discord.Intents.none()
    with pytest.raises(EvoError, match="désactivée"):
        await search_discord_messages(ctx, "projet")
    ctx.bot.http.request.assert_not_awaited()
