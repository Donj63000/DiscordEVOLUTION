"""Je conserve le dernier profil lisible tant que son remplacement a échoué."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from cogs.profil import ConsoleProfileStore, Profile, PROFILES_FILENAME, PROFILES_MARKER


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["send_failure", "unreadable", "success", "lost_edit", "lost_send"])
async def test_last_profile_snapshot_survives_until_replacement_is_verified(monkeypatch, outcome):
    profile = Profile(1, 7, "Joueur", "joueur", 50, "Iop", "Bonta", {}, 10, 6, 3,
                      "2026-09-10", "2026-09-10")
    author = object()
    store = ConsoleProfileStore(SimpleNamespace(user=author))
    payload = json.dumps({"profiles": [profile.to_json()]}).encode()
    attachment = SimpleNamespace(filename=PROFILES_FILENAME, read=AsyncMock(return_value=payload))
    response = SimpleNamespace(status=503, reason="Indisponible")
    transport_error = discord.HTTPException(response, "Service indisponible")
    last = SimpleNamespace(id=28, content=PROFILES_MARKER, author=author, attachments=[attachment],
                           edit=AsyncMock(side_effect=transport_error))
    if outcome == "lost_edit":
        async def edit(*, content, attachments):
            last.content = content
            raw = attachments[0].fp.read()
            last.attachments = [SimpleNamespace(filename=PROFILES_FILENAME, read=AsyncMock(return_value=raw))]
            raise transport_error
        last.edit = AsyncMock(side_effect=edit)
    messages = [last]
    last.delete = AsyncMock(side_effect=lambda: messages.remove(last))

    async def history(**kwargs):
        for message in messages:
            yield message

    async def send(*, content, file):
        if outcome == "send_failure":
            raise transport_error
        data = file.fp.read()
        stored = SimpleNamespace(filename=file.filename, read=AsyncMock(return_value=data))
        created = SimpleNamespace(id=42, content=content, author=author, attachments=[stored])
        messages.insert(0, created)
        if outcome == "lost_send":
            raise transport_error
        return created

    async def fetch(identifier):
        if outcome == "unreadable" and identifier == 42:
            raise transport_error
        return next(row for row in messages if getattr(row, "id", None) == identifier)

    channel = SimpleNamespace(history=history, send=AsyncMock(side_effect=send), fetch_message=fetch)
    monkeypatch.setattr(store, "_get_console_channel", AsyncMock(return_value=channel))
    changed = Profile.from_json({**profile.to_json(), "level": 51})
    if outcome == "lost_edit":
        await store.upsert(changed)
        channel.send.assert_not_awaited()
        assert await store.get_by_owner(1, 7) == changed
    elif outcome in {"success", "lost_send"}:
        await store.upsert(changed)
        last.delete.assert_awaited_once()
        assert await store.get_by_owner(1, 7) == changed
    else:
        with pytest.raises(discord.HTTPException):
            await store.upsert(changed)
        last.delete.assert_not_awaited()
        assert last in messages
        if outcome == "send_failure":
            assert await store.get_by_owner(1, 7) == profile
    last.edit.assert_awaited_once()
