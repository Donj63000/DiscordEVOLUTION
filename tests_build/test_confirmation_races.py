"""Je vérifie que les boutons annoncent le résultat réel de l'opération en cours."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from utils.build.models import NotFound
from utils.build.views import ActionConfirm, ConfirmView


def interaction_for(actor):
    return SimpleNamespace(
        guild_id=actor.guild_id, user=SimpleNamespace(id=actor.user_id),
        response=SimpleNamespace(defer=AsyncMock(), edit_message=AsyncMock(), send_message=AsyncMock()),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["rename", "delete"])
@pytest.mark.parametrize("cancel_first", [True, False])
async def test_cancellation_matches_saved_state(service, actor, profile, operation, cancel_first):
    original, _, _ = await service.new(actor, "Premier nom", profile, operation="create")
    started, release = asyncio.Event(), asyncio.Event()
    cog = SimpleNamespace(
        track=Mock(), untrack=Mock(), actor=lambda interaction, guild_id: actor,
        ensure_ready=Mock(), show=AsyncMock(),
    )
    if operation == "rename":
        preview = await service.rename(actor, original.id, original.revision, "Nouveau nom")

        async def apply(*args):
            started.set()
            await release.wait()
            return await service.apply(*args)

        cog.service = SimpleNamespace(apply=apply)
        view = ConfirmView(cog, actor, preview)
    else:
        async def delete(interaction, request_id):
            started.set()
            await release.wait()
            await service.delete(actor, original.id, original.revision, request_id)

        view = ActionConfirm(cog, actor, delete)

    cancel, confirm = interaction_for(actor), interaction_for(actor)
    if cancel_first:
        assert await view.interaction_check(cancel)
        await view.cancel.callback(cancel)
        assert not await view.interaction_check(confirm)
        assert not started.is_set()
        assert await service.repository.get(actor, original.id) == original
        cancel.response.edit_message.assert_awaited_once()
        return

    assert await view.interaction_check(confirm)
    confirmation = asyncio.create_task(view.confirm.callback(confirm))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        if await view.interaction_check(cancel):
            await view.cancel.callback(cancel)
    finally:
        release.set()
        await confirmation
    if operation == "rename":
        assert (await service.repository.get(actor, original.id)).name == "Nouveau nom"
    else:
        with pytest.raises(NotFound):
            await service.repository.get(actor, original.id)
    cancel.response.edit_message.assert_not_awaited()
    cancel.response.send_message.assert_awaited_once()
    assert cancel.response.send_message.await_args.kwargs.get("ephemeral") is True
