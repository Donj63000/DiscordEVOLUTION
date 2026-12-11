import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

import event_conversation
from event_conversation import EventConversationCog, EventDraft, RSVPView
from models import EventData
from utils.storage import EventStore
from utils.console_store import ConsoleStore


START = datetime(2035, 1, 15, 17, tzinfo=timezone.utc)


def make_event():
    return EventData(
        guild_id=1,
        channel_id=2,
        title="Soirée",
        description="Sortie de guilde",
        starts_at=START,
        ends_at=START + timedelta(hours=1),
        going=[42],
        max_participants=8,
    )


class Console:
    def __init__(self, author):
        self.id = 31
        self.author = author
        self.messages = []

    async def send(self, content, *, file=None, allowed_mentions=None):
        def capture(files):
            return [SimpleNamespace(filename=f.filename, read=AsyncMock(return_value=f.fp.read())) for f in files]
        message = SimpleNamespace(
            id=len(self.messages) + 1, author=self.author, content=content,
            attachments=capture([file] if file else []), pinned=False,
        )
        async def edit(*, content, attachments, allowed_mentions=None):
            message.content = content
            message.attachments = capture(attachments)
            return message
        async def pin(*, reason):
            message.pinned = True
        message.edit = edit
        message.pin = pin
        self.messages.insert(0, message)
        return message

    async def history(self, *, limit):
        for message in self.messages[:limit]:
            yield message


@pytest.mark.asyncio
@pytest.mark.parametrize("text_size", [10, 2500], ids=["texte", "piece-jointe"])
async def test_console_restores_event_and_transcript_after_restart(text_size, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bot = SimpleNamespace(user=object())
    channel = Console(bot.user)
    original = EventStore(bot)
    original.console_channel = channel
    transcript = ["a" * text_size]
    await original.save_conversation("42", transcript)
    await original.save_event("7", make_event())

    restarted = EventStore(bot)
    restarted.console_channel = channel
    loaded = await restarted.load()
    assert loaded["events"]["7"] == make_event()
    assert loaded["conversations"]["42"] == transcript


@pytest.mark.asyncio
async def test_console_stores_and_removes_transcript_without_events():
    bot = SimpleNamespace(user=object())
    store = EventStore(bot)
    store.console_channel = Console(bot.user)
    await store.save_conversation("42", ["premier", "deuxième"])
    assert (await store.load())["conversations"] == {"42": ["premier", "deuxième"]}
    await store.save_conversation("42", None)
    assert (await store.load())["conversations"] == {}


@pytest.mark.asyncio
async def test_failed_console_edit_keeps_last_pinned_event_and_reloads_before_retry():
    bot = SimpleNamespace(user=object())
    store = EventStore(bot)
    store.console_channel = Console(bot.user)
    await store.save_event("7", make_event())
    snapshot = store.console_channel.messages[0]
    original_edit = snapshot.edit
    snapshot.edit = AsyncMock(side_effect=discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), "Mise à jour refusée",
    ))
    with pytest.raises(discord.Forbidden):
        await store.delete_event("7")
    assert snapshot.pinned and store.console_channel.messages == [snapshot]
    assert set(store.events) == {"7"}
    snapshot.edit = original_edit
    await store.save_conversation("42", ["reprise"])
    assert set((await store.load())["events"]) == {"7"}


class TextJsonbPool:
    """Représente le codec JSONB texte par défaut utilisé par asyncpg."""

    def __init__(self):
        self.events = {}
        self.conversations = {}

    async def execute(self, query, record_id, data):
        if not isinstance(data, str):
            raise TypeError("Le codec JSONB texte exige une chaîne.")
        json.loads(data)
        table = self.conversations if "INTO conversations" in query else self.events
        table[record_id] = data

    async def fetch(self, query):
        if "FROM event_store_metadata" in query:
            return []
        table = self.conversations if "FROM conversations" in query else self.events
        return [{"id": key, "data": value} for key, value in table.items()]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["evenement", "conversation"])
async def test_postgres_writes_jsonb(kind):
    store = EventStore(SimpleNamespace())
    store.backend = "postgres"
    store.db = TextJsonbPool()
    if kind == "evenement":
        await store.save_event("7", make_event())
        assert EventData.model_validate_json(store.db.events["7"]) == make_event()
    else:
        await store.save_conversation("42", ["premier", "second"])
        assert json.loads(store.db.conversations["42"]) == ["premier", "second"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["evenement", "conversation"])
async def test_postgres_reads_existing_jsonb(kind):
    store = EventStore(SimpleNamespace())
    store.backend = "postgres"
    store.db = TextJsonbPool()
    if kind == "evenement":
        store.db.events["7"] = make_event().model_dump_json()
        assert (await store.load())["events"]["7"] == make_event()
    else:
        store.db.conversations["42"] = json.dumps(["premier", "second"])
        assert (await store.load())["conversations"]["42"] == ["premier", "second"]


@pytest.mark.asyncio
async def test_cold_start_restores_event_after_guild_cache_is_ready(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    ready = asyncio.Event()
    bot = SimpleNamespace(guilds=[], user=object(), wait_until_ready=ready.wait)
    channel = Console(bot.user)
    payload = {"events": {"7": json.loads(make_event().model_dump_json())}, "conversations": {}}
    await channel.send(f"{EventStore.MARKER}\n```json\n{json.dumps(payload)}\n```")
    monkeypatch.setattr("utils.storage.resolve_text_channel", lambda guild, **kwargs: channel)
    cog = EventConversationCog(bot)
    restore_view = AsyncMock()
    monkeypatch.setattr(cog, "_restore_view", restore_view)

    await cog.cog_load()
    bot.guilds.append(SimpleNamespace(id=1))
    ready.set()
    for event_name, listener in cog.get_listeners():
        if event_name == "on_ready":
            await listener()
    for _ in range(3):
        await asyncio.sleep(0)
    assert [call.args[0]["event_id"] for call in restore_view.await_args_list] == [7]
    await cog.on_ready()
    restore_view.assert_awaited_once()
    await cog.cog_unload()


@pytest.mark.asyncio
async def test_legacy_import_preserves_canonical_records_and_remembers_deletions(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    bot = SimpleNamespace(user=object(), guilds=[SimpleNamespace(id=1)])
    channel = Console(bot.user)
    monkeypatch.setattr("utils.storage.resolve_text_channel", lambda *args, **kwargs: channel)
    current = EventStore(bot)
    await current.save_event("7", make_event())
    for event_id in (7, 8):
        record = {"event_id": event_id, "guild_id": 1, "channel_id": 2, "role_id": 9,
                  "starts_at": START.isoformat(), "title": "Ancien événement", "max_slots": 0}
        await channel.send(f"```event\n{json.dumps(record)}\n```")
    ignored = await channel.send('```event\n{"event_id":99,"role_id":9}\n```')
    ignored.author = object()
    for _ in range(220):
        await channel.send("Autre activité")

    async def restore():
        cog = EventConversationCog(bot)
        cog.console = ConsoleStore(bot)
        cog._restore_view = AsyncMock()
        await cog._restore_once()
        return cog

    cog = await restore()
    assert cog.store.events["7"].title == "Soirée"
    assert cog.store.events["8"].starts_at == START
    assert cog.store.events["8"].max_participants is None
    assert set(cog.store.events) == {"7", "8"}
    await cog.store.delete_event("8")
    restarted = await restore()
    assert set(restarted.store.events) == {"7"}
    assert restarted.store.metadata["legacy_imported"] is True


@pytest.mark.asyncio
async def test_failed_inventory_keeps_source_and_can_be_retried(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    bot = SimpleNamespace(user=object(), guilds=[SimpleNamespace(id=1)])
    channel = Console(bot.user)
    monkeypatch.setattr("utils.storage.resolve_text_channel", lambda *args, **kwargs: channel)
    store = EventStore(bot)
    await store.save_event("7", make_event())
    cog = EventConversationCog(bot)
    cog.console = ConsoleStore(bot)
    cog._restore_view = AsyncMock()
    with monkeypatch.context() as failed:
        failed.setattr(cog.console, "load_all", AsyncMock(side_effect=RuntimeError("Lecture refusée")))
        with pytest.raises(RuntimeError, match="Lecture refusée"):
            await cog._restore_once()
    assert not cog._restored
    assert "legacy_imported" not in store.metadata
    await cog._restore_once()
    assert list(cog.store.events) == ["7"]
    cog._restore_view.assert_awaited_once()


@pytest.mark.asyncio
async def test_cleanup_preserves_historically_shared_ids_and_finishes_after_missing_announcement():
    role = SimpleNamespace(id=8, delete=AsyncMock())
    channel = SimpleNamespace(id=9, delete=AsyncMock())
    guild = SimpleNamespace(id=1, get_role=lambda key: role, get_channel=lambda key: channel)
    not_found = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Annonce disparue")
    bot = SimpleNamespace(get_guild=lambda key: guild, fetch_channel=AsyncMock(side_effect=not_found))
    cog = EventConversationCog(bot)
    shared = make_event().model_copy(update={"temp_role_id": 8, "event_channel_id": 9})
    events = {"1": shared, "2": shared}
    cog.store = SimpleNamespace(events=events, delete_event=AsyncMock(side_effect=lambda key: events.pop(key)))
    record = cog._event_data_to_store_data("1", shared)
    record["ends_at"] = "2001-01-01T00:00:00Z"
    await cog._restore_view(record)
    await cog._cleanups[1]
    assert list(events) == ["2"]
    role.delete.assert_not_awaited()
    channel.delete.assert_not_awaited()
    record["event_id"] = 2
    await cog._restore_view(record)
    await cog._cleanups[2]
    role.delete.assert_awaited_once()
    channel.delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_unreadable_announcement_does_not_prevent_scheduling_cleanup():
    role = SimpleNamespace(id=8)
    private = SimpleNamespace(id=9)
    guild = SimpleNamespace(id=1, get_role=lambda key: role, get_channel=lambda key: private)
    denied = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Lecture refusée")
    bot = SimpleNamespace(get_guild=lambda key: guild, fetch_channel=AsyncMock(side_effect=denied))
    cog = EventConversationCog(bot)
    cog._track_cleanup = Mock()
    stored = make_event().model_copy(update={"temp_role_id": 8, "event_channel_id": 9})
    with pytest.raises(discord.Forbidden):
        await cog._restore_view(cog._event_data_to_store_data("7", stored))
    cog._track_cleanup.assert_called_once_with(role, private, stored.ends_at, 7)


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [True, False])
async def test_creation_journal_recovery_uses_canonical_result(committed):
    role = SimpleNamespace(id=8, delete=AsyncMock())
    guild = SimpleNamespace(fetch_roles=AsyncMock(return_value=[role]))
    cog = EventConversationCog(SimpleNamespace(get_guild=lambda key: guild))
    cog.store = SimpleNamespace(events={"2": make_event()} if committed else {}, save_operation=AsyncMock())
    await cog._recover_creation("interrompue", {"guild_id": 1, "role_id": 8, "event_id": 2}
                                if committed else {"guild_id": 1, "role_id": 8})
    assert role.delete.await_count == int(not committed)
    cog.store.save_operation.assert_awaited_once_with("interrompue", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["role_id", "event_channel_id", "event_id", "message_id"])
async def test_restart_recovers_discord_creation_before_id_was_checkpointed(stage):
    user = object()
    created = SimpleNamespace(id=30, delete=AsyncMock())
    identifier = "interrompue"
    operation = {"guild_id": 1, "channel_id": 2, "next": stage, "started_at": "2020-01-01T00:00:00+00:00"}
    async def audit(**kwargs):
        assert kwargs["user"] is user
        yield SimpleNamespace(reason="Action étrangère", target=SimpleNamespace(id=55))
        yield SimpleNamespace(reason=f"Événement Evolution {identifier}", target=created)
    if stage == "message_id":
        operation["event_id"] = 31
    async def history(**kwargs):
        yield SimpleNamespace(author=user, id=30, embeds=[SimpleNamespace(url="https://discord.com/events/1/31")])
    announcement_channel = SimpleNamespace(history=history, fetch_message=AsyncMock(return_value=created))
    guild = SimpleNamespace(
        id=1, audit_logs=audit, fetch_roles=AsyncMock(return_value=[created]),
        fetch_channel=AsyncMock(side_effect=lambda cid: announcement_channel if cid == 2 else created),
        fetch_scheduled_event=AsyncMock(side_effect=lambda eid: created if eid == 30 else SimpleNamespace(delete=AsyncMock())),
    )
    cog = EventConversationCog(SimpleNamespace(user=user, get_guild=lambda gid: guild))
    cog.store = SimpleNamespace(events={}, save_operation=AsyncMock())
    await cog._recover_creation(identifier, operation)
    created.delete.assert_awaited_once()
    cog.store.save_operation.assert_awaited_once_with(identifier, None)


def interaction(user_id):
    user = SimpleNamespace(id=user_id, add_roles=AsyncMock(), remove_roles=AsyncMock())
    return SimpleNamespace(user=user, response=SimpleNamespace(defer=AsyncMock()), edit_original_response=AsyncMock())


def rsvp(max_slots=1, going=()):
    parent = SimpleNamespace(console=None, _persist_store_data=AsyncMock())
    data = {"going": list(going)}
    return RSVPView(object(), max_slots, parent_cog=parent, store_data=data)


@pytest.mark.asyncio
async def test_rsvp_sequential_keeps_last_slot_for_first_member():
    view = rsvp()
    first, second = interaction(40), interaction(41)
    await view.rsvp_yes.callback(first)
    await view.rsvp_yes.callback(second)
    assert view.store_data["going"] == [40]
    second.user.add_roles.assert_not_awaited()


@pytest.mark.asyncio
async def test_rsvp_simultaneous_last_slot():
    view = rsvp()
    first, second = interaction(40), interaction(41)
    first_started = asyncio.Event()
    release = asyncio.Event()

    async def delayed_role(*args, **kwargs):
        first_started.set()
        await release.wait()

    first.user.add_roles.side_effect = delayed_role
    first_request = asyncio.create_task(view.rsvp_yes.callback(first))
    await asyncio.wait_for(first_started.wait(), timeout=1)
    second_request = asyncio.create_task(view.rsvp_yes.callback(second))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first_request, second_request)
    assert view.store_data["going"] == [40]
    second.user.add_roles.assert_not_awaited()


@pytest.mark.asyncio
async def test_rsvp_retains_participant_when_discord_refuses_role_removal():
    view = rsvp(going=[40])
    member = interaction(40)
    member.user.remove_roles.side_effect = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), "Permission refusée",
    )
    await view.rsvp_no.callback(member)
    assert view.store_data["going"] == [40]
    view.parent._persist_store_data.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", [True, False])
async def test_rsvp_checks_uncertain_write_before_confirming_or_restoring_role(saved):
    view = rsvp()
    view.store_data["event_id"] = 7
    going = [42] if saved else []
    view.parent._persist_store_data.side_effect = TimeoutError()
    view.parent.store = SimpleNamespace(load=AsyncMock(return_value={
        "events": {"7": make_event().model_copy(update={"going": going})},
    }))
    member = interaction(42)
    await view.rsvp_yes.callback(member)
    view.parent.store.load.assert_awaited_once()
    assert view.store_data["going"] == going
    assert member.user.remove_roles.await_count == int(not saved)
    member.edit_original_response.assert_awaited_once()


@pytest.mark.parametrize("requested", [6, 10])
def test_draft_capacity_survives_reload(requested):
    draft = EventDraft.from_json({"start_time": START, "max_slots": requested})
    record = make_event().model_copy(update={"max_participants": draft.max_slots})
    restored = EventData.model_validate_json(record.model_dump_json())
    preview = next(field for field in draft.to_preview_embed().fields if field.name == "Places dispo")
    assert int(preview.value) == restored.max_participants == min(requested, 8)


@pytest.mark.asyncio
@pytest.mark.parametrize("resource", ["role", "salon"])
async def test_homonymous_events_survive_first_event_cleanup(resource):
    class Resource:
        def __init__(self, name, registry):
            self.name = name
            self.registry = registry
            self.registry.append(self)

        async def delete(self, *, reason):
            self.registry.remove(self)

        def check_exists(self):
            if self not in self.registry:
                raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), self.name)

        async def send(self, content):
            self.check_exists()
            return content

    category = SimpleNamespace(name=event_conversation.EVENT_CAT_NAME, text_channels=[])
    guild = SimpleNamespace(default_role=object(), roles=[], categories=[category])
    guild.create_role = AsyncMock(side_effect=lambda name, **kwargs: Resource(name, guild.roles))
    guild.create_text_channel = AsyncMock(side_effect=lambda name, **kwargs: Resource(name, category.text_channels))
    cog = EventConversationCog(SimpleNamespace())
    cog.store = AsyncMock()
    cog.store.events = {}
    draft = EventDraft.from_json({"name": "Raid", "start_time": START})
    first_role = await cog._create_event_role(guild, draft)
    first_channel = await cog._create_event_channel(guild, draft, first_role)
    second_role = await cog._create_event_role(guild, draft)
    second_channel = await cog._create_event_channel(guild, draft, second_role)
    await cog._schedule_cleanup(first_role, first_channel, datetime(2000, 1, 1, tzinfo=timezone.utc), 1)
    assert first_role not in guild.roles
    assert first_channel not in category.text_channels
    cog.store.delete_event.assert_awaited_once_with("1")
    if resource == "role":
        member = interaction(42)
        member.user.add_roles.side_effect = lambda role, **kwargs: role.check_exists()
        data = {"going": []}
        parent = SimpleNamespace(console=None, _persist_store_data=AsyncMock())
        view = RSVPView(second_role, 1, parent_cog=parent, store_data=data)
        await view.rsvp_yes.callback(member)
        assert data["going"] == [42]
    else:
        assert await second_channel.send("Le second événement continue.") == "Le second événement continue."


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    pytest.param(None, id="succes"),
    pytest.param("annonce", id="annonce-refusee"),
    pytest.param("sauvegarde", id="sauvegarde-refusee"),
    pytest.param("accuse-perdu", id="sauvegarde-confirmee-apres-timeout"),
])
async def test_event_command_manages_created_resources(failure, monkeypatch):
    def resource(identifier):
        return SimpleNamespace(id=identifier, delete=AsyncMock(), jump_url="https://discord.invalid/")

    role, private_channel, scheduled, announcement = [resource(i) for i in range(10, 14)]
    announce_channel = SimpleNamespace(id=14, send=AsyncMock(return_value=announcement))
    guild = SimpleNamespace(id=1, create_scheduled_event=AsyncMock(return_value=scheduled))
    response = {"name": "Raid", "start_time": "15/01/2035 18:00"}
    ai = SimpleNamespace(generate_content_with_fallback_async=AsyncMock(return_value=(json.dumps(response), None)))
    bot = SimpleNamespace(
        loop=asyncio.get_running_loop(), get_cog=lambda name: ai,
        wait_for=AsyncMock(return_value=SimpleNamespace(content="terminé")),
    )
    cog = EventConversationCog(bot)
    cog.console = AsyncMock()
    cog.store = AsyncMock()
    dm = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(edit=AsyncMock())))
    ctx = SimpleNamespace(guild=guild, author=SimpleNamespace(id=42, create_dm=AsyncMock(return_value=dm)))
    monkeypatch.setattr(event_conversation, "ConfirmView", lambda: SimpleNamespace(value=True, wait=AsyncMock()))
    monkeypatch.setattr(discord.utils, "utcnow", lambda: START - timedelta(days=1))
    monkeypatch.setattr(event_conversation, "delete_invocation_message", AsyncMock())
    monkeypatch.setattr(event_conversation, "notify_private_workflow", AsyncMock())
    monkeypatch.setattr(event_conversation, "resolve_text_channel", lambda *args, **kwargs: announce_channel)
    monkeypatch.setattr(cog, "_create_event_role", AsyncMock(return_value=role))
    monkeypatch.setattr(cog, "_create_event_channel", AsyncMock(return_value=private_channel))
    cleanup = AsyncMock()
    monkeypatch.setattr(cog, "_schedule_cleanup", cleanup)
    if failure == "accuse-perdu":
        canonical = {}
        async def save_then_timeout(key, value):
            canonical[key] = value
            raise TimeoutError("Accusé perdu")
        cog.store.save_event.side_effect = save_then_timeout
        cog.store.load.return_value = {"events": canonical}
    elif failure:
        failing_call = announce_channel.send if failure == "annonce" else cog.store.save_event
        failing_call.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), "Permission refusée",
        )
    try:
        await cog.cmd_event.callback(cog, ctx)
    except discord.Forbidden:
        if not failure:
            raise
    await asyncio.sleep(0)
    confirmations = [
        call for call in dm.send.await_args_list
        if call.args and "Événement créé" in str(call.args[0])
    ]
    if failure in ("sauvegarde", "annonce"):
        assert not confirmations
        role.delete.assert_awaited_once()
        private_channel.delete.assert_awaited_once()
        scheduled.delete.assert_awaited_once()
        if failure == "sauvegarde":
            announcement.delete.assert_awaited_once()
        cleanup.assert_not_awaited()
    else:
        assert len(confirmations) == 1
        cog.store.save_event.assert_awaited_once()
        cleanup.assert_awaited_once()
        role.delete.assert_not_awaited()
    cog.store.save_conversation.assert_any_await("42", None)
