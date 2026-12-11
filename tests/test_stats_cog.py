import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import stats
from stats import StatsCog


@pytest.mark.asyncio
async def test_stats_log_capping():
    bot = SimpleNamespace()
    cog = StatsCog(bot)
    cog.max_logs = 2

    author = SimpleNamespace(id=1, bot=False, roles=[], name="user")
    channel = SimpleNamespace(id=10)
    guild = SimpleNamespace()

    for idx in range(3):
        message = SimpleNamespace(
            id=idx,
            author=author,
            channel=channel,
            guild=guild,
            content="hi",
        )
        await cog.on_message(message)

    assert len(cog.stats_data["logs"]["messages_created"]) == 2
    assert cog.stats_data["logs"]["messages_created"][-1]["content"] is None


@pytest.mark.asyncio
async def test_message_received_during_restore_is_counted_once(monkeypatch, tmp_path):
    entered, resume = asyncio.Event(), asyncio.Event()

    async def read_snapshot():
        entered.set()
        await resume.wait()
        return {"messages": {"total": 99}}

    cog = StatsCog(SimpleNamespace(wait_until_ready=AsyncMock()))
    monkeypatch.setattr(stats, "DATA_FILE", tmp_path / "stats.json")
    monkeypatch.setattr(stats, "StatsStore", lambda *args: SimpleNamespace(load=read_snapshot))
    monkeypatch.setattr(cog.save_loop, "start", Mock())
    await cog.cog_load()
    await asyncio.wait_for(entered.wait(), 2)
    message = SimpleNamespace(
        id=1, author=SimpleNamespace(id=2, bot=False, roles=[], name="Ari"),
        channel=SimpleNamespace(id=3), guild=SimpleNamespace(), content="Bonjour",
    )
    pending = asyncio.create_task(cog.on_message(message))
    try:
        await asyncio.sleep(0)
    finally:
        resume.set()
        await asyncio.gather(pending, cog._init_task)
    assert cog.stats_data["messages"]["total"] == 100


@pytest.mark.asyncio
async def test_stats_panel_shows_configured_save_interval():
    cog = StatsCog(SimpleNamespace())
    cog.save_loop.change_interval(seconds=900)
    ctx = SimpleNamespace(send=AsyncMock())
    await cog.stats_all.callback(cog, ctx)
    footer = ctx.send.await_args.kwargs["embed"].footer.text.casefold()
    assert "900" in footer or "15 min" in footer

@pytest.mark.asyncio
async def test_unavailable_history_is_retried_before_counting(monkeypatch, tmp_path):
    cog = StatsCog(SimpleNamespace(wait_until_ready=AsyncMock()))
    read = AsyncMock(side_effect=[OSError("lecture refusée"), {"messages": {"total": 99}}])
    monkeypatch.setattr(stats, "DATA_FILE", tmp_path / "stats.json")
    monkeypatch.setattr(stats, "StatsStore", lambda *args: SimpleNamespace(load=read))
    monkeypatch.setattr(stats.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(cog.save_loop, "start", Mock())
    await cog.cog_load()
    message = SimpleNamespace(id=1, author=SimpleNamespace(bot=False, roles=[], id=7, name="Ari"),
                              channel=SimpleNamespace(id=2), guild=None, content="Bonjour")
    await cog.on_message(message)
    assert read.await_count == 2
    assert cog.stats_data["messages"]["total"] == 100


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [True, False], ids=["sauve", "refuse"])
async def test_staff_reset_counts_concurrent_message_after_console_decision(confirmed, tmp_path, monkeypatch):
    entered, resume = asyncio.Event(), asyncio.Event()
    cog = StatsCog(SimpleNamespace())
    cog.stats_data["messages"]["total"] = 21
    local_copy = tmp_path / "stats.json"
    monkeypatch.setattr(stats, "DATA_FILE", local_copy)

    async def write(data, *, force):
        assert force
        assert data["messages"]["total"] == 0
        entered.set()
        await resume.wait()
        return confirmed

    cog.store = SimpleNamespace(save=write)
    ctx = SimpleNamespace(send=AsyncMock(), command_failed=False)
    reset = asyncio.create_task(cog.stats_reset.callback(cog, ctx))
    await asyncio.wait_for(entered.wait(), 2)
    message = SimpleNamespace(id=1, author=SimpleNamespace(bot=False, roles=[], id=7, name="Ari"),
                              channel=SimpleNamespace(id=2), guild=None, content="Bonjour")
    pending = asyncio.create_task(cog.on_message(message))
    try:
        await asyncio.sleep(0)
        assert not pending.done()
        assert cog.stats_data["messages"]["total"] == 21
        ctx.send.assert_not_awaited()
    finally:
        resume.set()
        result, _ = await asyncio.gather(reset, pending)
    assert result is confirmed
    assert ctx.command_failed is not confirmed
    assert ("succès" in ctx.send.await_args.args[0]) is confirmed
    assert cog.stats_data["messages"]["total"] == (1 if confirmed else 22)
    assert len(cog.stats_data["logs"]["messages_created"]) == 1
    assert not local_copy.exists()
