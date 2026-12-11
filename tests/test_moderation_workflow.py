from types import SimpleNamespace
import asyncio
from unittest.mock import AsyncMock, Mock

import discord
import pytest

import moderation
from moderation import ModerationCog


@pytest.fixture
def warnings_cog(monkeypatch, tmp_path):
    monkeypatch.setattr(moderation, "WARNINGS_FILE", tmp_path / "warnings.json")
    bot = SimpleNamespace(wait_until_ready=AsyncMock(), is_closed=Mock(side_effect=[False, True]))
    return ModerationCog(bot)


def moderation_message():
    staff = SimpleNamespace(name=moderation.STAFF_CHANNEL_NAME, send=AsyncMock())
    message = SimpleNamespace(
        guild=SimpleNamespace(text_channels=[staff]),
        author=SimpleNamespace(id=42, bot=False, roles=[], mention="<@42>", send=AsyncMock()),
        content="Message de test", delete=AsyncMock(),
    )
    return message, staff


@pytest.mark.asyncio
async def test_warning_is_retried_after_console_becomes_available(warnings_cog, monkeypatch):
    warnings_cog.store.save = AsyncMock(side_effect=[None, SimpleNamespace(id=17)])
    monkeypatch.setattr(moderation.asyncio, "sleep", AsyncMock())
    warnings_cog._increment_warning("42")

    await warnings_cog._save_warnings()
    await warnings_cog._periodic_save()

    assert warnings_cog.store.save.await_count == 2
    assert warnings_cog.console_message_id == 17


@pytest.mark.asyncio
async def test_reset_does_not_confirm_a_failed_console_write(warnings_cog):
    warnings_cog.warnings["42"] = 2
    warnings_cog.store.save = AsyncMock(side_effect=OSError("registre indisponible"))
    ctx = SimpleNamespace(send=AsyncMock())

    member = SimpleNamespace(id=42, display_name="Test")
    assert await ModerationCog._cmd_reset.callback(warnings_cog, ctx, member) is False

    assert not any("ont été réinitialisés" in call.args[0] for call in ctx.send.await_args_list)
    assert "en attente" in ctx.send.await_args.args[0]
    assert warnings_cog._dirty
    warnings_cog.store.save = AsyncMock(return_value=SimpleNamespace(id=17))
    assert await ModerationCog._cmd_reset.callback(warnings_cog, ctx, member) is True
    assert "ont été réinitialisés" in ctx.send.await_args.args[0]
    assert not warnings_cog._dirty


@pytest.mark.asyncio
async def test_new_warning_during_save_keeps_the_new_revision_pending(warnings_cog, monkeypatch):
    entered, finish = asyncio.Event(), asyncio.Event()
    snapshots = []

    async def save(payload, **options):
        snapshots.append(payload)
        entered.set()
        await finish.wait()
        return SimpleNamespace(id=17)

    warnings_cog.store.save = save
    warnings_cog._increment_warning("42")
    pending = asyncio.create_task(warnings_cog._save_warnings())
    await entered.wait()
    warnings_cog._increment_warning("43")
    finish.set()
    await pending
    monkeypatch.setattr(moderation.asyncio, "sleep", AsyncMock())
    await warnings_cog._periodic_save()
    assert snapshots == [{"warnings": {"42": 1}}, {"warnings": {"42": 1, "43": 1}}]
    assert not warnings_cog._dirty


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted", [True, False])
async def test_moderation_reports_actual_message_deletion(warnings_cog, monkeypatch, deleted):
    message, staff = moderation_message()
    monkeypatch.setattr(warnings_cog, "_classify", lambda content: "test")
    warnings_cog.store.save = AsyncMock(return_value=SimpleNamespace(id=17))
    if not deleted:
        message.delete.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "")

    await warnings_cog._listener(message)

    staff.send.assert_awaited_once()
    claimed = any("a été supprimé" in call.args[0] for call in message.author.send.await_args_list)
    assert claimed == deleted


@pytest.mark.asyncio
async def test_failed_member_dm_does_not_interrupt_staff_notification(warnings_cog, monkeypatch):
    message, staff = moderation_message()
    monkeypatch.setattr(warnings_cog, "_classify", lambda content: "test")
    warnings_cog.store.save = AsyncMock(return_value=SimpleNamespace(id=17))
    message.author.send.side_effect = discord.HTTPException(
        SimpleNamespace(status=503, reason="Service Unavailable"), "",
    )

    await warnings_cog._listener(message)

    staff.send.assert_awaited_once()
