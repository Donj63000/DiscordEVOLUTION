import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import players


@pytest.fixture(autouse=True)
def isolate_players_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(players, "DATA_FILE", str(tmp_path / "players.json"))
    monkeypatch.setattr(players, "LEGACY_DATA_FILE", str(tmp_path / "legacy.json"))


class DummyChannel:
    def __init__(self, name: str) -> None:
        self.name = name
        self.messages = []

    async def send(self, content: str):
        self.messages.append(content)


class DummyConsoleSnapshot:
    def __init__(self, content: str, message_id: int = 1):
        self.content = content
        self.id = message_id
        self.pinned = False

    async def pin(self, *, reason=None):
        self.pinned = True

    async def edit(self, *, content: str, attachments=None):
        self.content = content


class DummyGuild:
    def __init__(self, guild_id: int, text_channels):
        self.id = guild_id
        self.name = f"Guild-{guild_id}"
        self.text_channels = text_channels

    def get_channel(self, channel_id: int):
        for channel in self.text_channels:
            if getattr(channel, "id", None) == channel_id:
                return channel
        return None


class DummyConsoleChannel(DummyChannel):
    def __init__(self, channel_id: int, name: str = "console") -> None:
        super().__init__(name)
        self.id = channel_id
        self.sent_payloads = []
        self.snapshots = {}

    async def pins(self):
        return []

    async def send(self, content: str, file=None):
        self.sent_payloads.append({"content": content, "file": file})
        self.messages.append(content)
        message = DummyConsoleSnapshot(content=content, message_id=len(self.sent_payloads))
        self.snapshots[message.id] = message
        return message

    async def fetch_message(self, message_id):
        return self.snapshots[message_id]


@pytest.mark.asyncio
async def test_on_member_remove_persists_and_notifies(monkeypatch):
    bot = MagicMock()
    cog = players.PlayersCog(bot)
    cog.initialized = True
    cog.persos_data = {
        "123": {"discord_name": "TestRecruit", "main": "", "mules": []}
    }
    cog.dump_data_to_console = AsyncMock()

    channel = DummyChannel("📌 Recrutement 📌")
    guild = SimpleNamespace(text_channels=[channel])
    member = SimpleNamespace(id=123, guild=guild, display_name="TestRecruit")

    await cog.on_member_remove(member)

    assert "123" not in cog.persos_data
    cog.dump_data_to_console.assert_awaited_once_with(guild=guild, data={})
    assert channel.messages == [
        "Le membre **TestRecruit** a quitté le serveur. Sa fiche a été supprimée."
    ]


@pytest.mark.asyncio
async def test_on_member_remove_persists_to_member_guild_console(monkeypatch):
    monkeypatch.setattr(players, "sauvegarder_donnees", lambda _data: None)

    console_a = DummyConsoleChannel(channel_id=101)
    recruitment_a = DummyChannel("📌 Recrutement 📌")
    guild_a = DummyGuild(guild_id=1, text_channels=[console_a, recruitment_a])

    console_b = DummyConsoleChannel(channel_id=202)
    recruitment_b = DummyChannel("📌 Recrutement 📌")
    guild_b = DummyGuild(guild_id=2, text_channels=[console_b, recruitment_b])

    bot = MagicMock()
    bot.guilds = [guild_a, guild_b]
    bot.get_channel.return_value = None
    bot.fetch_channel = AsyncMock(return_value=None)

    cog = players.PlayersCog(bot)
    cog.initialized = True
    cog.persos_data = {
        "456": {"discord_name": "RecruitB", "main": "", "mules": []}
    }
    cog._get_console_snapshot = AsyncMock(return_value=None)

    member = SimpleNamespace(id=456, guild=guild_b, display_name="RecruitB")

    await cog.on_member_remove(member)

    assert "456" not in cog.persos_data
    assert len(console_b.sent_payloads) == 1
    assert console_a.sent_payloads == []
    assert recruitment_b.messages == [
        "Le membre **RecruitB** a quitté le serveur. Sa fiche a été supprimée."
    ]


@pytest.mark.asyncio
async def test_auto_register_member_merges_placeholder(monkeypatch):
    bot = MagicMock()
    cog = players.PlayersCog(bot)
    cog.initialized = True
    placeholder_id = "recrue_newbie"
    cog.persos_data = {
        placeholder_id: {
            "discord_name": "Newbie",
            "main": "",
            "mules": ["CraMule"],
        }
    }
    cog.dump_data_to_console = AsyncMock()

    await cog.auto_register_member(
        discord_id=42,
        discord_display_name="Newbie-Alpha",
        dofus_pseudo="Newbie-Alpha",
    )

    assert placeholder_id not in cog.persos_data
    assert "42" in cog.persos_data
    record = cog.persos_data["42"]
    assert record["discord_name"] == "Newbie-Alpha"
    assert record["main"] == "Newbie-Alpha"
    assert record["mules"] == ["CraMule"]
    cog.dump_data_to_console.assert_awaited_once()


def test_extract_json_from_message_handles_empty_json_block():
    cog = players.PlayersCog(MagicMock())

    result = cog._extract_json_from_message("===PLAYERSDATA===\n```json\n\n```")

    assert result is None


def test_extract_json_from_message_handles_incomplete_json_block():
    cog = players.PlayersCog(MagicMock())

    result = cog._extract_json_from_message("===PLAYERSDATA===\n```json\n{\"a\": 1")

    assert result is None


def test_extract_json_from_message_parses_valid_json_block():
    cog = players.PlayersCog(MagicMock())

    result = cog._extract_json_from_message(
        "===PLAYERSDATA===\n```json\n{\"123\": {\"discord_name\": \"Alice\", \"main\": \"Iop\", \"mules\": []}}\n```"
    )

    assert result == {"123": {"discord_name": "Alice", "main": "Iop", "mules": []}}


def stored_player(name):
    return {"discord_name": name, "main": name, "mules": []}


def player_snapshot(bot, identifier, payload):
    return SimpleNamespace(
        id=identifier, created_at=datetime.fromtimestamp(identifier, tz=timezone.utc),
        content=f"{players.PLAYERS_MARKER}\n```json\n{json.dumps(payload)}\n```",
        author=bot.user, attachments=[], pinned=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("older_message", [False, True], ids=["cache-local", "historique-console"])
async def test_empty_snapshot_wins_after_last_player_leaves(monkeypatch, older_message):
    bot = SimpleNamespace(user=object(), wait_until_ready=AsyncMock())
    old = {"41": stored_player("Ancien")}
    players.sauvegarder_donnees(old)
    latest = player_snapshot(bot, 11, {})
    messages = [latest, player_snapshot(bot, 10, old)] if older_message else [latest]
    channel = SimpleNamespace(id=21, pins=AsyncMock(return_value=messages))
    monkeypatch.setattr(players, "fetch_channel_history", AsyncMock(return_value=messages))
    cog = players.PlayersCog(bot)
    monkeypatch.setattr(cog, "_resolve_console_channel", AsyncMock(return_value=channel))
    await cog.initialize_data()
    assert (cog.persos_data, cog.console_message_id) == ({}, latest.id)


@pytest.mark.asyncio
async def test_registration_preserves_existing_discord_owner():
    cog = players.PlayersCog(MagicMock())
    cog.initialized = True
    cog.persos_data = {"41": {**stored_player("Alice"), "mules": ["Soin"]}}
    cog.dump_data_to_console = AsyncMock()
    await cog.auto_register_member(42, "Alice-Retro", "Iop")
    assert cog.persos_data.get("41") == {**stored_player("Alice"), "mules": ["Soin"]}
    assert cog.persos_data["42"]["mules"] == []


@pytest.mark.asyncio
async def test_mule_command_reports_unavailable_console():
    cog = players.PlayersCog(SimpleNamespace(guilds=[]))
    cog.initialized = True
    cog._resolve_console_channel = AsyncMock(return_value=None)
    ctx = SimpleNamespace(author=SimpleNamespace(id=42, display_name="Ari"), guild=None, send=AsyncMock())
    await cog.membre_addmule.callback(cog, ctx, nom_mule="Soin")
    responses = [call.args[0].casefold() for call in ctx.send.await_args_list]
    assert any("console" in text or "sauvegarde" in text or "impossible" in text for text in responses)
    assert all("a été ajoutée" not in text for text in responses)


@pytest.mark.asyncio
async def test_failed_player_attachment_preserves_restart_snapshot(monkeypatch):
    bot = SimpleNamespace(user=object(), wait_until_ready=AsyncMock())
    old = {"41": stored_player("Avant")}
    previous = player_snapshot(bot, 10, old)
    history = [previous]

    async def delete_previous():
        history.remove(previous)

    previous.delete = delete_previous
    previous.edit = AsyncMock(side_effect=OSError("édition refusée"))
    channel = SimpleNamespace(id=21, pins=AsyncMock(return_value=history), send=AsyncMock(side_effect=OSError("envoi refusé")))
    monkeypatch.setattr(players, "fetch_channel_history", AsyncMock(return_value=history))
    cog = players.PlayersCog(bot)
    cog._resolve_console_channel = AsyncMock(return_value=channel)
    cog._get_console_snapshot = AsyncMock(return_value=previous)
    channel.fetch_message = AsyncMock(return_value=previous)
    cog.persos_data = {str(i): stored_player(f"Profil-{i}") for i in range(50)}
    try:
        await cog.dump_data_to_console()
    except players.PlayerPersistenceError:
        pass
    restarted = players.PlayersCog(bot)
    restarted._resolve_console_channel = AsyncMock(return_value=channel)
    await restarted.initialize_data()
    assert restarted.persos_data == old

@pytest.mark.asyncio
async def test_refused_history_never_bootstraps_from_local_cache(monkeypatch):
    old = {"41": stored_player("Local")}
    players.sauvegarder_donnees(old)
    channel = SimpleNamespace(id=20, pins=AsyncMock(return_value=[]), send=AsyncMock())
    cog = players.PlayersCog(SimpleNamespace(wait_until_ready=AsyncMock(), user=object()))
    cog._resolve_console_channel = AsyncMock(return_value=channel)
    monkeypatch.setattr(players, "fetch_channel_history", AsyncMock(side_effect=OSError("lecture refusée")))
    with pytest.raises(players.PlayerPersistenceError):
        await cog.change_mule(42, "Ari", "Soin", add=True)
    assert not cog.initialized
    assert not cog.persos_data
    channel.send.assert_not_awaited()
    assert players.charger_donnees() == old


@pytest.mark.asyncio
async def test_ambiguous_recruits_remain_unassigned():
    cog = players.PlayersCog(MagicMock())
    cog.initialized = True
    cog.persos_data = {"recrue_lune": stored_player("Lune"), "recrue_rouge": stored_player("Rouge")}
    cog.dump_data_to_console = AsyncMock()
    await cog.auto_register_member(42, "Lune-Rouge", "Cra")
    assert set(cog.persos_data) == {"42", "recrue_lune", "recrue_rouge"}


@pytest.mark.asyncio
async def test_concurrent_mules_visible_only_after_commit():
    cog = players.PlayersCog(MagicMock())
    cog.initialized = True
    entered, resume = asyncio.Event(), asyncio.Event()

    async def write(**kwargs):
        entered.set()
        await resume.wait()

    cog.dump_data_to_console = write
    first = asyncio.create_task(cog.change_mule(42, "Ari", "Soin", add=True))
    await asyncio.wait_for(entered.wait(), 2)
    second = asyncio.create_task(cog.change_mule(42, "Ari", "Tank", add=True))
    assert not cog.persos_data
    resume.set()
    assert await asyncio.gather(first, second) == [True, True]
    assert cog.persos_data["42"]["mules"] == ["Soin", "Tank"]
