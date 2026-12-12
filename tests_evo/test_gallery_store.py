import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from tests_evo.budget_helpers import FakeConsole, FakeMessage, missing_message
from tests_evo.helpers import config, context
from tests_evo.test_image_transport import png
from utils.evo_config import EvoError
from utils.evo_gallery_store import ARCHIVE_MARKER, INDEX_MARKER, GalleryStore, gallery_channel
from utils.evo_image_transport import normalize_image


pytestmark = pytest.mark.asyncio


class Console(FakeConsole):
    def permissions_for(self, member):
        perms = super().permissions_for(member)
        perms.attach_files = True
        return perms

    async def pins(self, *, limit):
        assert limit is None
        for message in await super().pins():
            yield message


@pytest.fixture
def gallery(monkeypatch):
    for key in ("CHANNEL_CONSOLE_ID", "CHANNEL_CONSOLE", "EVO_STAFF_ROLE_IDS", "IASTAFF_ROLE",
                "STAFF_ROLE_NAME", "DEFENDER_LOG_CHANNEL_NAMES"):
        monkeypatch.delenv(key, raising=False)
    ctx = context(config(channel_ids=frozenset()))
    ctx.bot.user = ctx.guild.me
    ctx.bot.ensure_evo_leadership = AsyncMock()
    ctx.guild.filesize_limit = 8 * 1024 ** 2
    console = Console(ctx.bot, ctx.guild)
    ctx.guild.text_channels.append(console)
    staff = replace(ctx, member=ctx.guild.get_member(3))
    staff.member.roles = ctx.guild.roles = [NS(id=55, name="Staff", managed=False)]

    async def prepare(item):
        return await normalize_image(item.data)

    download = AsyncMock(side_effect=prepare)
    monkeypatch.setattr("utils.evo_gallery_store.prepare_attachment", download)
    image = png()
    attachment = NS(id=987, data=image, size=len(image),
                    url="https://cdn.discordapp.com/attachments/10/987/image.png?signature=privee")
    channel = ctx.guild.get_channel(30)
    source = NS(channel=channel, id=90, attachments=[attachment])
    channel.fetch_message = AsyncMock(return_value=source)
    return NS(ctx=ctx, staff=staff, source=source, channel=channel, console=console,
              attachment=attachment, download=download, store=GalleryStore(ctx.bot))


async def share(gallery, name="Pandi", *, store=None):
    ctx = gallery.ctx
    return await (store or gallery.store).add(
        ctx, kind="personnage", name=name, attachment=gallery.attachment, owner_id=ctx.member.id,
    )


async def classify(gallery, *, ctx=None):
    return await gallery.store.add(
        ctx or gallery.staff, kind="reference", name="Tabi", attachment=gallery.attachment,
        source_message=gallery.source,
    )


async def test_archive_survives_restart_and_owner_removal_revokes_previous_selection(gallery):
    from job import CONSOLE_PRESERVE_MARKERS

    assert {ARCHIVE_MARKER, INDEX_MARKER} <= set(CONSOLE_PRESERVE_MARKERS)
    entry = await share(gallery)
    assert entry == await share(gallery, " pandi ")
    assert len(gallery.console.messages) == 2 and all(m.pinned for m in gallery.console.messages)
    restart = GalleryStore(gallery.ctx.bot)
    snapshot = await restart.snapshot(gallery.staff)
    assert snapshot == {"channel_id": None, "entries": [entry]}
    assert "signature" not in json.dumps(snapshot)
    image = await restart.load(gallery.staff, entry)
    assert image.data == gallery.attachment.data and gallery.download.await_count == 2
    await restart.validate(gallery.staff, [entry])
    assert await restart.remove(gallery.ctx, entry["id"]) == entry
    assert len(gallery.console.messages) == 1
    assert (await gallery.store.snapshot(gallery.ctx))["entries"] == []
    with pytest.raises(EvoError, match="retirée"):
        await gallery.store.validate(gallery.staff, [entry])
    with pytest.raises(EvoError, match="retirée"):
        await gallery.store.load(gallery.ctx, entry)


async def test_permissions_precede_upload_and_unrelated_members_cannot_remove(gallery):
    with pytest.raises(EvoError, match="Staff"):
        await gallery.store.configure(gallery.ctx, gallery.channel)
    with pytest.raises(EvoError, match="Staff"):
        await gallery.store.add(gallery.ctx, kind="style", name="Bannière", attachment=gallery.attachment)
    with pytest.raises(EvoError, match="propriétaire"):
        await gallery.store.add(gallery.staff, kind="personnage", name="Pandi",
                                owner_id=gallery.ctx.member.id, attachment=gallery.attachment)
    gallery.download.assert_not_awaited()
    entry = await share(gallery)
    gallery.staff.member.roles = []
    with pytest.raises(EvoError, match="non autorisé"):
        await gallery.store.remove(gallery.staff, entry["id"])
    gallery.staff.member.roles = gallery.ctx.guild.roles
    await gallery.store.remove(gallery.staff, entry["id"])
    assert not (await gallery.store.snapshot(gallery.ctx))["entries"]


async def test_concurrent_additions_and_attached_index_round_trip(gallery):
    items = await asyncio.gather(*(
        share(gallery, f"Personnage {i}", store=GalleryStore(gallery.ctx.bot)) for i in range(7)
    ))
    index, = [m for m in gallery.console.messages if m.content.startswith(INDEX_MARKER)]
    assert index.attachments and b"signature" not in index.attachments[0].raw
    snapshot = await gallery.store.snapshot(gallery.ctx)
    assert snapshot["entries"] == items
    await gallery.store.validate(gallery.ctx, items)
    gallery.ctx.guild.members.remove(gallery.ctx.member)
    assert not (await gallery.store.snapshot(gallery.staff))["entries"]
    with pytest.raises(EvoError, match="retirée"):
        await gallery.store.validate(gallery.staff, items)


async def test_local_image_input_only_for_a_staff_style_without_history(gallery):
    kwargs = {"kind": "style", "name": "Bannière", "attachment": await normalize_image(png())}
    with pytest.raises(EvoError, match="Staff"):
        await gallery.store.add(gallery.ctx, **kwargs)
    with pytest.raises(EvoError, match="intégrée"):
        await gallery.store.add(gallery.staff, **kwargs, source_message=gallery.source)
    with pytest.raises(EvoError, match="intégrée"):
        await gallery.store.add(gallery.staff, **dict(kwargs, kind="reference"))
    entry = await gallery.store.add(gallery.staff, **kwargs)
    assert entry["kind"] == "style" and entry["source_channel_id"] is None
    assert (await gallery.store.load(gallery.ctx, entry)).data == kwargs["attachment"].data
    gallery.download.assert_not_awaited()


async def test_history_reloads_current_message_instead_of_trusting_old_url(gallery):
    with pytest.raises(EvoError, match="configuré"):
        await classify(gallery)
    await gallery.store.configure(gallery.staff, gallery.channel)
    current = NS(id=gallery.attachment.id, size=gallery.attachment.size, data=gallery.attachment.data)
    gallery.source.attachments = [current]
    entry = await classify(gallery)
    gallery.download.assert_awaited_once_with(current)
    assert entry["source_channel_id"] == gallery.channel.id and entry["archive_message_id"] is None
    assert len(gallery.console.messages) == 1
    assert (await gallery.store.load(gallery.ctx, entry)).data == current.data
    await gallery.store.validate(gallery.ctx, [entry])
    assert gallery.channel.fetch_message.await_count == 3
    gallery.source.attachments = []
    with pytest.raises(EvoError, match="origine"):
        await gallery.store.validate(gallery.ctx, (entry,))
    gallery.channel.fetch_message.side_effect = missing_message()
    with pytest.raises(EvoError):
        await gallery.store.load(gallery.ctx, entry)
    await gallery.store.remove(gallery.staff, entry["id"])
    assert gallery.channel.fetch_message.await_count == 5


@pytest.mark.parametrize("reason", ["member", "bot", "history", "internal", "nsfw", "scope", "intent"])
async def test_history_controls_checked_before_loading_a_saved_image(gallery, reason):
    ctx, channel = gallery.ctx, gallery.channel
    await gallery.store.configure(gallery.staff, channel)
    entry = await classify(gallery)
    if reason in {"member", "bot"}:
        channel.denied.add(ctx.member.id if reason == "member" else ctx.guild.me.id)
    elif reason == "history":
        channel.history_allowed = False
    elif reason == "internal":
        channel.name = "mod-logs"
    elif reason == "nsfw":
        channel.is_nsfw = lambda: True
    elif reason == "scope":
        ctx.config = replace(ctx.config, history_channels=frozenset({10}))
    else:
        ctx.bot.intents = NS(message_content=False)
    with pytest.raises(EvoError):
        gallery_channel(ctx, gallery.console.id)
    assert await gallery.store.snapshot(ctx) == {"channel_id": None, "entries": []}
    with pytest.raises(EvoError, match="inaccessible"):
        await gallery.store.validate(ctx, [entry])
    with pytest.raises(EvoError, match="inaccessible"):
        await gallery.store.load(ctx, entry)
    gallery.channel.fetch_message.assert_awaited_once()


async def test_restricted_history_stays_in_its_channel_and_configuration_is_rechecked(gallery):
    gallery.channel.public = False
    staff = replace(gallery.staff, channel=gallery.channel)
    await gallery.store.configure(staff, gallery.channel)
    entry = await classify(gallery, ctx=staff)
    same = replace(gallery.ctx, channel=gallery.channel)
    assert (await gallery.store.snapshot(same))["entries"] == [entry]
    assert (await gallery.store.load(same, entry)).data == gallery.attachment.data
    for ctx in (gallery.ctx, replace(gallery.ctx, ephemeral=True)):
        with pytest.raises(EvoError, match="inaccessible"):
            await gallery.store.validate(ctx, (entry,))
    await gallery.store.configure(staff, None)
    with pytest.raises(EvoError, match="retirée"):
        await gallery.store.validate(same, (entry,))
    assert not (await gallery.store.snapshot(same))["entries"]


async def test_failed_edit_preserves_old_index_and_drops_uncommitted_image(gallery):
    first = await share(gallery)
    gallery.console.ignore_edits = True
    with pytest.raises(EvoError, match="confirmé"):
        await share(gallery, "Autre perso")
    assert (await gallery.store.snapshot(gallery.ctx))["entries"] == [first]
    with pytest.raises(EvoError, match="confirmé"):
        await gallery.store.remove(gallery.ctx, first["id"])
    assert len(gallery.console.messages) == 2
    assert (await gallery.store.load(gallery.ctx, first)).data == gallery.attachment.data


async def test_tampering_is_rejected_without_overwriting_existing_data(gallery):
    entry = await share(gallery)
    archived, index = gallery.console.messages
    with pytest.raises(EvoError, match="retirée"):
        await gallery.store.validate(gallery.ctx, [dict(entry, owner_id=3)])
    archived.attachments[0].raw = png(color="blue")
    with pytest.raises(EvoError, match="correspond"):
        await gallery.store.load(gallery.ctx, entry)
    index.content = index.content.replace('"guild_id": 1', '"guild_id": 2')
    with pytest.raises(EvoError, match="Index"):
        await share(gallery, "Seconde")
    assert gallery.console.sends == 2


async def test_duplicate_roots_fail_closed_and_empty_validation_needs_no_io(gallery):
    await share(gallery)
    original = gallery.console.messages[-1]
    duplicate = FakeMessage(gallery.console, 800, original.content)
    duplicate.pinned = True
    gallery.console.messages.append(duplicate)
    with pytest.raises(EvoError, match="Plusieurs"):
        await gallery.store.snapshot(gallery.ctx)
    gallery.console.read_error = TimeoutError()
    await gallery.store.validate(gallery.ctx, ())
    with pytest.raises(EvoError, match="interrompu"):
        await gallery.store.snapshot(gallery.ctx)


async def test_uncertain_sends_are_recovered_without_duplicate_messages(gallery):
    gallery.console.commit_error = TimeoutError()
    entry = await share(gallery)
    assert gallery.console.sends == 2 and all(m.pinned for m in gallery.console.messages)
    assert (await gallery.store.snapshot(gallery.ctx))["entries"] == [entry]
    await gallery.store.remove(gallery.ctx, entry["id"])
    assert not (await gallery.store.snapshot(gallery.ctx))["entries"]


async def test_failed_pin_cleans_up_and_missing_archive_can_be_shared_again(gallery):
    gallery.console.pin_error = TimeoutError()
    with pytest.raises(EvoError, match="vérifiable"):
        await share(gallery)
    assert not gallery.console.messages
    gallery.console.pin_error = None
    entry = await share(gallery)
    message = await gallery.console.fetch_message(entry["archive_message_id"])
    await message.delete()
    replacement = await share(gallery)
    assert replacement["id"] != entry["id"]
    assert (await gallery.store.snapshot(gallery.ctx))["entries"] == [replacement]
    with pytest.raises(EvoError, match="retirée"):
        await gallery.store.validate(gallery.ctx, (entry,))


async def test_recent_unpinned_index_is_never_silently_overwritten(gallery):
    await share(gallery)
    gallery.console.messages[-1].pinned = False
    with pytest.raises(EvoError, match="Index"):
        await share(gallery, "Autre")
    assert gallery.console.sends == 2
