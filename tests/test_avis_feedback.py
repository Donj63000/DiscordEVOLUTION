#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from avis import AvisFeedback, build_staff_embed, is_cancel_message, normalize_name, parse_id_list


def test_normalize_name_strips_symbols():
    assert normalize_name("  #Avis!!!  ") == "avis"
    fancy_name = (
        "\U0001F4D1\U0001D406\U0001D41E\u0301\U0001D427\U0001D41E\u0301"
        "\U0001D42B\U0001D41A\U0001D425\U0001F4D1"
    )
    assert normalize_name(fancy_name)


def test_parse_id_list_filters_invalid_entries():
    assert parse_id_list("123, ,abc,45") == [123, 45]


def test_is_cancel_message_variants():
    assert is_cancel_message("ANNULER")
    assert is_cancel_message(" stop ")
    assert not is_cancel_message("continuer")


def test_build_staff_embed_contains_context():
    embed = build_staff_embed("Contenu test", "AB12", "Evolution", "#avis")
    assert "Contenu test" in embed.description
    assert "Evolution" in embed.fields[0].value
    assert "#avis" in embed.fields[0].value
    assert "AB12" in embed.title
    assert isinstance(embed, discord.Embed)


@pytest.mark.asyncio
async def test_concurrent_requests_open_only_one_private_feedback_session(monkeypatch):
    cog = AvisFeedback(SimpleNamespace())
    author = SimpleNamespace(id=7, bot=False, send=AsyncMock())
    context = SimpleNamespace(author=author, guild=SimpleNamespace(name="Guilde"),
                              channel=None, message=SimpleNamespace(delete=AsyncMock()))
    dm = SimpleNamespace(send=AsyncMock())
    staff = SimpleNamespace(send=AsyncMock())
    first_started, release = asyncio.Event(), asyncio.Event()

    async def open_dm(member):
        if not first_started.is_set():
            first_started.set()
            await release.wait()
        return dm

    collect = AsyncMock(return_value="Mon avis de test.")
    monkeypatch.setattr(cog, "_request_dm", open_dm)
    monkeypatch.setattr(cog, "_collect_dm_feedback", collect)
    monkeypatch.setattr(cog, "_resolve_staff_channel", lambda guild: staff)
    first = asyncio.create_task(cog.avis_cmd.callback(cog, context))
    try:
        await asyncio.wait_for(first_started.wait(), timeout=2)
        await asyncio.wait_for(cog.avis_cmd.callback(cog, context), timeout=2)
    finally:
        release.set()
        await first
    assert context.message.delete.await_count == 2
    assert collect.await_count == 1
    staff.send.assert_awaited_once()
    assert not cog.active_sessions

@pytest.mark.asyncio
async def test_cancelled_feedback_releases_reservation_before_dm_opens():
    cog = AvisFeedback(SimpleNamespace())
    entered = asyncio.Event()
    async def delete(**kwargs):
        entered.set()
        await asyncio.Event().wait()
    author = SimpleNamespace(id=7, bot=False)
    ctx = SimpleNamespace(author=author, message=SimpleNamespace(delete=delete))
    task = asyncio.create_task(cog.avis_cmd.callback(cog, ctx))
    await asyncio.wait_for(entered.wait(), 2)
    assert author.id in cog.active_sessions
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert author.id not in cog.active_sessions
