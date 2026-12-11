"""Je vérifie la reprise d'un statut dont la première sauvegarde a échoué."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from perco import PercoCog, PercoState


@pytest.mark.asyncio
async def test_slash_retry_persists_status_after_console_failure(monkeypatch):
    cog = PercoCog(SimpleNamespace())
    state = PercoState()
    guild = SimpleNamespace(id=1, name="Guilde", get_member=lambda uid: None)
    interaction = SimpleNamespace(guild=guild, user=SimpleNamespace(id=7),
                                  response=SimpleNamespace(defer=AsyncMock()),
                                  followup=SimpleNamespace(send=AsyncMock()))
    channel = SimpleNamespace(mention="#console")
    monkeypatch.setattr(cog, "_ensure_state", AsyncMock(return_value=state))
    monkeypatch.setattr(cog, "_is_staff", Mock(return_value=True))
    monkeypatch.setattr(cog, "_announce_status", AsyncMock(return_value=channel))
    store = AsyncMock(side_effect=[None, channel])
    monkeypatch.setattr(cog, "_store_status", store)
    full = discord.app_commands.Choice(name="Pleins", value="full")

    await cog.perco_command.callback(cog, interaction, full)
    assert "non sauvegardé" in interaction.followup.send.await_args.args[0]
    await cog.perco_command.callback(cog, interaction, full)
    cog._announce_status.assert_awaited_once()
    assert store.await_count == 2, "Le statut non sauvegardé doit être réessayé."
    assert "sauvegardé" in interaction.followup.send.await_args.args[0]

@pytest.mark.asyncio
async def test_simultaneous_commands_restore_then_announce_once(monkeypatch):
    guild = SimpleNamespace(id=1, name="Guilde", get_member=lambda uid: None)
    cog = PercoCog(SimpleNamespace())
    entered, resume = asyncio.Event(), asyncio.Event()

    async def restore(guild):
        entered.set()
        await resume.wait()
        return PercoState()

    read = AsyncMock(side_effect=restore)
    channel = SimpleNamespace(mention="#console")
    monkeypatch.setattr(cog, "_load_guild_status", read)
    monkeypatch.setattr(cog, "_announce_status", AsyncMock(return_value=channel))
    monkeypatch.setattr(cog, "_store_status", AsyncMock(return_value=channel))
    async def update():
        state = await cog._ensure_state(guild)
        return await cog._apply_status_update(guild, state, SimpleNamespace(id=7), "full")
    first = asyncio.create_task(update())
    await asyncio.wait_for(entered.wait(), 2)
    second = asyncio.create_task(update())
    resume.set()
    await asyncio.gather(first, second)
    read.assert_awaited_once()
    cog._store_status.assert_awaited_once()
    cog._announce_status.assert_awaited_once()
