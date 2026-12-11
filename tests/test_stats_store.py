import asyncio
import os
import sys
import types
from itertools import count
from unittest.mock import AsyncMock

import pytest

# Insert repo root in path
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

try:
    import discord as fake_discord
    USING_REAL_DISCORD = True
except ImportError:
    fake_discord = sys.modules.setdefault("discord", types.ModuleType("discord"))
    fake_discord.Client = object
    USING_REAL_DISCORD = False


class _Attachment:
    def __init__(self, filename, data: bytes):
        self.filename = filename
        self._data = data

    async def read(self):
        return self._data


class _Message:
    _ids = count(1)

    def __init__(self, content="", author=None, attachments=None):
        self.id = next(self._ids)
        self.content = content
        self.author = author
        self.attachments = list(attachments or [])
        self.pinned = False
        self.deleted = False

    async def edit(self, *, content=None, attachments=None):
        if content is not None:
            self.content = content
        if attachments is not None:
            self.attachments = [_Attachment(f.filename, f.fp.read()) if hasattr(f, "fp") else f for f in attachments]

    async def delete(self):
        self.deleted = True

    async def pin(self, *, reason=None):
        self.pinned = True


class _Channel:
    def __init__(self, name="console", messages=None, bot_user=None):
        self.id = 123
        self.name = name
        self._messages = list(messages or [])
        self.bot_user = bot_user

    async def history(self, limit=200):
        yielded = 0
        for msg in list(self._messages):
            if yielded >= limit:
                break
            yielded += 1
            yield msg

    async def pins(self):
        return [m for m in self._messages if getattr(m, "pinned", False)]

    async def fetch_message(self, message_id):
        for msg in self._messages:
            if msg.id == message_id and not msg.deleted:
                return msg
        raise fake_discord.NotFound

    async def send(self, content, *, file=None):
        attachments = []
        if file is not None:
            data = b""
            path = getattr(file, "fp", None)
            if isinstance(path, str) and os.path.exists(path):
                with open(path, "rb") as fh:
                    data = fh.read()
            elif hasattr(path, "read"):
                position = path.tell()
                path.seek(0)
                data = path.read()
                path.seek(position)
            attachments.append(_Attachment(getattr(file, "filename", ""), data))
        msg = _Message(content, author=self.bot_user, attachments=attachments)
        self._messages.insert(0, msg)
        return msg


class _Utils:
    @staticmethod
    def get(iterable, **attrs):
        for item in iterable:
            if all(getattr(item, k, None) == v for k, v in attrs.items()):
                return item
        return None

    @staticmethod
    def utcnow():
        import datetime
        return datetime.datetime.utcnow()


class _File:
    def __init__(self, fp, filename=None):
        self.fp = fp
        self.filename = filename


if not USING_REAL_DISCORD:
    fake_discord.Message = _Message
    fake_discord.TextChannel = _Channel
    fake_discord.File = _File
    fake_discord.Forbidden = type("Forbidden", (Exception,), {})
    fake_discord.NotFound = type("NotFound", (Exception,), {})
    fake_discord.utils = _Utils

from utils.stats_store import StatsStore


class _Bot:
    def __init__(self, channel):
        self._channel = channel
        self.user = object()
        channel.bot_user = self.user
        self.guilds = [types.SimpleNamespace(text_channels=[channel])]

    def get_all_channels(self):
        return [self._channel]


@pytest.mark.asyncio
async def test_stats_recover_channel_before_first_flush(monkeypatch, tmp_path):
    import stats

    channel = _Channel()
    bot = _Bot(channel)
    bot.wait_until_ready = AsyncMock()
    assert await StatsStore(bot).save({"messages": {"total": 73}})
    guild = bot.guilds.pop()
    retrying, available = asyncio.Event(), asyncio.Event()

    async def wait_for_channel(_delay):
        retrying.set()
        await available.wait()

    monkeypatch.setattr(stats.asyncio, "sleep", wait_for_channel)
    monkeypatch.setattr(stats, "DATA_FILE", tmp_path / "stats.json")
    cog = stats.StatsCog(bot)
    monkeypatch.setattr(cog.save_loop, "start", lambda: None)
    await cog.cog_load()
    try:
        await asyncio.wait_for(retrying.wait(), 2)
        assert not cog.initialized
        message = types.SimpleNamespace(
            id=3, author=types.SimpleNamespace(bot=False, roles=[], id=7, name="Ari"),
            channel=channel, guild=None, content="Bonjour",
        )
        pending = asyncio.create_task(cog.on_message(message))
    finally:
        bot.guilds.append(guild)
        available.set()
        await cog._init_task
    await pending
    await cog.save_stats_data()
    assert (await StatsStore(bot).load())["messages"]["total"] == 74


def test_stats_store_save_and_load(tmp_path, monkeypatch):
    monkeypatch.delenv("STATS_PIN_MESSAGES", raising=False)
    monkeypatch.delenv("CONSOLE_PIN_SNAPSHOTS", raising=False)
    chan = _Channel()
    bot = _Bot(chan)
    store = StatsStore(bot)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        saved = loop.run_until_complete(store.save({"val": 1}))
        assert saved is True
        assert len(chan._messages) == 1
        msg = chan._messages[0]
        assert msg.content.startswith("===BOTSTATS===")
        assert msg.pinned is False

        # simulate reload with a fresh store
        new_store = StatsStore(bot)
        loaded = loop.run_until_complete(new_store.load())
        assert loaded == {"val": 1}
    finally:
        loop.close()
        asyncio.set_event_loop(None)


def test_stats_store_can_pin_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("STATS_PIN_MESSAGES", "1")
    chan = _Channel()
    bot = _Bot(chan)
    store = StatsStore(bot)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        saved = loop.run_until_complete(store.save({"val": 1}))
        assert saved is True
        assert chan._messages[0].pinned is True
    finally:
        loop.close()
        asyncio.set_event_loop(None)


def test_stats_store_edits_existing_file_snapshot(tmp_path, monkeypatch):
    monkeypatch.delenv("STATS_PIN_MESSAGES", raising=False)
    monkeypatch.delenv("CONSOLE_PIN_SNAPSHOTS", raising=False)
    chan = _Channel()
    bot = _Bot(chan)
    store = StatsStore(bot)
    store.min_interval = 0
    first_payload = {f"k{i}": "x" * 80 for i in range(40)}
    second_payload = {**first_payload, "changed": "yes"}
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        assert loop.run_until_complete(store.save(first_payload)) is True
        first_message = chan._messages[0]
        assert len(chan._messages) == 1
        assert first_message.attachments[0].filename == "stats_data.json"

        assert loop.run_until_complete(store.save(second_payload)) is True

        assert len(chan._messages) == 1
        assert chan._messages[0] is first_message
        assert first_message.deleted is False
        assert first_message.attachments[0].filename == "stats_data.json"
        assert loop.run_until_complete(StatsStore(bot).load()) == second_payload
    finally:
        loop.close()
        asyncio.set_event_loop(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [20, 2200], ids=["texte", "piece-jointe"])
async def test_last_snapshot_survives_rejected_replacement(size, monkeypatch):
    channel = _Channel()
    bot = _Bot(channel)
    store = StatsStore(bot)
    old = {"value": "avant"}
    if not await store.save(old):
        pytest.fail("La préparation de la sauvegarde témoin a échoué")
    previous = channel._messages[0]

    async def delete():
        channel._messages.remove(previous)

    monkeypatch.setattr(previous, "delete", delete)
    monkeypatch.setattr(previous, "edit", AsyncMock(side_effect=OSError("édition refusée")))
    monkeypatch.setattr(channel, "send", AsyncMock(side_effect=OSError("envoi refusé")))
    if await store.save({"value": "x" * size}):
        pytest.fail("La sauvegarde a annoncé un succès après le refus du transport")
    assert await StatsStore(bot).load() == old


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True], ids=["envoi", "edition"])
async def test_lost_ack_reconciles_exact_remote_content(monkeypatch, existing):
    channel = _Channel()
    bot = _Bot(channel)
    store = StatsStore(bot)
    if existing:
        assert await store.save({"avant": True})
        write = channel._messages[0].edit
    else:
        write = channel.send

    async def lose_ack(*args, **kwargs):
        await write(*args, **kwargs)
        raise TimeoutError("Réponse Discord perdue")

    monkeypatch.setattr(channel._messages[0] if existing else channel,
                        "edit" if existing else "send", lose_ack)
    payload = {"nouveau": "lune"}
    assert await store.save(payload)
    assert len(channel._messages) == 1
    assert await StatsStore(bot).load() == payload


@pytest.mark.asyncio
async def test_previous_snapshot_survives_unpinnable_replacement(monkeypatch):
    monkeypatch.setenv("STATS_PIN_MESSAGES", "1")
    channel = _Channel()
    bot = _Bot(channel)
    store = StatsStore(bot)
    assert await store.save({"avant": True})
    original = channel._messages[0]
    monkeypatch.setattr(original, "edit", AsyncMock(side_effect=OSError()))
    monkeypatch.setattr(_Message, "pin", AsyncMock(side_effect=OSError()))
    assert not await store.save({"apres": True})
    assert not original.deleted
    assert original.pinned


@pytest.mark.asyncio
async def test_simultaneous_stores_share_one_snapshot(monkeypatch):
    channel = _Channel()
    bot = _Bot(channel)
    send = channel.send
    started, resume = asyncio.Event(), asyncio.Event()

    async def pause_before_write(*args, **kwargs):
        started.set()
        await resume.wait()
        return await send(*args, **kwargs)

    monkeypatch.setattr(channel, "send", pause_before_write)
    first = asyncio.create_task(StatsStore(bot).save({"version": 1}))
    await asyncio.wait_for(started.wait(), 2)
    second = asyncio.create_task(StatsStore(bot).save({"version": 2}))
    await asyncio.sleep(0)
    resume.set()
    assert await asyncio.gather(first, second) == [True, True]
    assert len(channel._messages) == 1
    assert await StatsStore(bot).load() == {"version": 2}

@pytest.mark.asyncio
async def test_failed_send_cannot_accept_an_older_matching_snapshot(monkeypatch):
    channel = _Channel()
    bot = _Bot(channel)
    store = StatsStore(bot)
    assert await store.save({"version": 1})
    older = channel._messages[0]
    older.edit = AsyncMock(side_effect=OSError("édition refusée"))
    older.delete = AsyncMock(side_effect=OSError("suppression refusée"))
    assert await store.save({"version": 2})
    latest = channel._messages[0]
    latest.edit = AsyncMock(side_effect=OSError("édition refusée"))
    channel.send = AsyncMock(side_effect=OSError("envoi refusé"))
    assert not await store.save({"version": 1})
    assert not latest.deleted
    assert await StatsStore(bot).load() == {"version": 2}
