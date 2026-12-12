"""Classement de l’historique par le parcours Discord, sans accès réseau."""

from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest

from tests_evo.test_conversation_delivery import delivery, make_staff
from tests_evo.test_image_transport import png
from utils.evo_gallery_ui import ConfirmGallery, OwnerRequest
from utils.evo_image_transport import MAX_IMAGE_BYTES, normalize_image
from utils.evo_messages import utf16_length


pytestmark = pytest.mark.asyncio


@pytest.fixture
def library(delivery):
    make_staff(delivery)
    cog = delivery.cog
    delivery.ctx.guild.filesize_limit = 8 * 1024 ** 2
    cog.config = replace(delivery.settings, channel_ids=frozenset({10, 30}))
    source = delivery.ctx.guild.get_channel(30)
    cog.gallery_store.snapshot = AsyncMock(return_value={"channel_id": 30, "entries": []})
    cog.gallery_store.add = AsyncMock(return_value={"name": "Tabi", "id": "a" * 12})
    records, reads = {}, []

    def message(identifier, *names):
        attachments = [
            NS(id=identifier * 100 + i, filename=name, size=300,
               url="https://cdn.discordapp.com/attachments/30/50/image.png?signature=privee")
            for i, name in enumerate(names)
        ]
        records[identifier] = NS(id=identifier, channel=source, attachments=attachments,
                                 content="ne pas reprendre la conversation")
        return records[identifier]

    async def history(*, limit, before=None):
        reads.append((limit, before.id if before else None))
        ordered = [i for i in sorted(records, reverse=True) if before is None or i < before.id]
        for identifier in ordered[:limit]:
            yield records[identifier]

    def click(identifier, *, author=None):
        interaction = delivery.interaction(identifier, author=author)
        interaction.channel_id = delivery.channel.id
        interaction.followup.send = AsyncMock()
        return interaction

    source.history = history
    source.fetch_message = AsyncMock(side_effect=lambda identifier: records[identifier])

    async def start(identifier=None):
        interaction = click(1000)
        await cog.import_gallery.callback(cog, interaction, str(identifier) if identifier else None)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return delivery.published[-1].options.get("view")

    return NS(cog=cog, source=source, reads=reads, click=click, message=message, start=start,
              published=delivery.published, guild=delivery.ctx.guild, member=delivery.ctx.member)


async def choose(library, view, kind="style", name="Tabi", owner=None):
    selection = library.click(1101)
    view.selector._values = [view.selector.options[0].value]
    await view.selector.callback(selection)
    selection.response.send_modal.assert_awaited_once()
    modal = selection.response.send_modal.await_args.args[0]
    assert [row["type"] for row in modal.to_components()] == [18, 18, 18]
    modal.category._values = [kind]
    modal.name_input._value = name
    modal.owner._values = [owner] if owner is not None else []
    return modal


async def test_history_pages_are_bounded_and_do_not_download_or_echo_content(library, delivery):
    for i in range(1, 102):
        library.message(i, "Tabi](@everyone)_" + "é" * 70 + ".png")
    first = await library.start()
    assert library.reads == [(100, None)]
    assert len(first.selector.options) == 10 and first.previous.disabled and not first.older.disabled
    reply = library.published[-1]
    assert "Page 1/10" in reply.content and "discord.com/channels/1/30/101" in reply.content
    assert reply.content.count("https://discord.com/channels/") == 10
    assert all(value not in reply.content for value in ("conversation", "signature", "@", "cdn."))
    assert utf16_length(reply.content) < 1900
    assert reply.options["allowed_mentions"].to_dict() == {"parse": []}
    await first.following.callback(library.click(1001))
    second = library.published[-1].options["view"]
    assert "Page 2/10" in library.published[-1].content
    assert not second.previous.disabled and first.is_finished()
    await second.previous.callback(library.click(1002))
    again = library.published[-1].options["view"]
    assert library.reads == [(100, None)] and again.session.expires == first.session.expires
    await again.older.callback(library.click(1003))
    last = library.published[-1].options["view"]
    assert library.reads == [(100, None), (100, 2)]
    assert len(last.selector.options) == 1 and last.older.disabled and last.following.disabled
    assert not delivery.downloads and not delivery.transport.calls
    library.cog.gallery_store.add.assert_not_awaited()


async def test_no_candidate_batch_can_continue_and_filter_unusable_files(library):
    for i in range(2, 102):
        library.message(i, "journal.txt")
    record = library.message(1, "trop-lourd.png", "photo.JPG", "image.webp", "vide.png", "binaire")
    record.attachments[0].size = MAX_IMAGE_BYTES + 1
    record.attachments[3].size = 0
    record.attachments[4].content_type = "image/png"
    first = await library.start()
    assert not first.older.disabled and not first.visible
    await first.older.callback(library.click(1001))
    last = library.published[-1].options["view"]
    assert [item.filename for item in last.visible] == ["photo.JPG", "image.webp", "binaire"]


async def test_precise_message_is_fetched_anew_and_preview_must_be_confirmed(library, monkeypatch):
    record = library.message(60, "style.jpg", "tabi.png")
    view = await library.start(60)
    assert library.reads == [] and len(view.selector.options) == 2
    library.source.fetch_message.assert_awaited_once_with(60)
    modal = await choose(library, view, kind="reference")
    fresh = library.message(60, "style.jpg", "tabi.png")
    assert fresh is not record
    preview = AsyncMock(return_value=await normalize_image(png()))
    monkeypatch.setattr("utils.evo_gallery_ui.prepare_attachment", preview)
    submit = library.click(1110)
    await modal.on_submit(submit)
    submit.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
    assert preview.await_args.args[0] is fresh.attachments[0]
    proposal = library.published[-1].options["view"]
    assert isinstance(proposal, ConfirmGallery)
    assert proposal.addition["source_message"] is fresh and proposal.addition["owner_id"] is None
    assert proposal.addition["kind"] == "reference" and proposal.addition["name"] == "Tabi"
    library.cog.gallery_store.add.assert_not_awaited()
    await proposal.confirm.callback(library.click(1111))
    library.cog.gallery_store.add.assert_awaited_once()


async def test_personal_character_goes_to_its_owner_without_auto_share(library):
    library.message(61, "Pandi.png")
    owner = library.guild.get_member(3)
    modal = await choose(library, await library.start(), kind="personnage", name="Pandi", owner=owner)
    channel = library.guild.get_channel(10)
    channel.send = AsyncMock()
    await modal.on_submit(library.click(1111))
    channel.send.assert_awaited_once()
    request = channel.send.await_args.kwargs["view"]
    assert isinstance(request, OwnerRequest) and request.scope == (1, 10, owner.id)
    assert request.addition["owner_id"] == owner.id
    assert channel.send.await_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}
    library.cog.gallery_store.add.assert_not_awaited()
    request.stop()


@pytest.mark.parametrize(("kind", "name", "owner_id"), [
    ("personnage", "Pandi", None), ("personnage", "Pandi", 99), ("style", "Bannière", 3),
    ("reference", "<@3>", None), ("inconnu", "Tabi", None), ("style", " ", None),
])
async def test_invalid_classification_never_reaches_the_preview(library, kind, name, owner_id):
    library.message(70, "image.webp")
    library.cog._offer_gallery = AsyncMock()
    modal = await choose(library, await library.start(), kind, name, library.guild.get_member(owner_id))
    await modal.on_submit(library.click(1200))
    library.source.fetch_message.assert_not_awaited()
    library.cog._offer_gallery.assert_not_awaited()
    library.cog.gallery_store.add.assert_not_awaited()


@pytest.mark.parametrize("reason", ["history", "staff", "channel", "removed", "actor", "expired", "restart"])
async def test_changes_between_selection_and_submit_block_classification(library, reason):
    record = library.message(80, "image.png")
    library.cog._offer_gallery = AsyncMock()
    modal = await choose(library, await library.start())
    submit = library.click(1201)
    if reason == "history":
        library.source.history_allowed = False
    elif reason == "staff":
        library.member.roles = []
    elif reason == "channel":
        library.cog.gallery_store.snapshot.return_value = {"channel_id": 10, "entries": []}
    elif reason == "removed":
        record.attachments.clear()
    elif reason == "actor":
        submit.user = library.guild.get_member(3)
    elif reason == "expired":
        modal.session = replace(modal.session, expires=0)
    else:
        library.cog._state_version += 1
    await modal.on_submit(submit)
    submit.edit_original_response.assert_awaited_once()
    library.cog._offer_gallery.assert_not_awaited()
    library.cog.gallery_store.add.assert_not_awaited()


async def test_alien_user_forged_option_and_changed_channel_are_rejected(library):
    for i in range(11):
        library.message(i + 1, "image.png")
    view = await library.start()
    alien = library.click(1234, author=library.guild.get_member(3))
    assert not await view.interaction_check(alien)
    assert alien.response.send_message.await_args.kwargs["ephemeral"]
    spoofed = library.click(1235)
    view.selector._values = [str(view.items[-1].attachment_id)]
    await view.selector.callback(spoofed)
    spoofed.response.send_modal.assert_not_awaited()
    assert spoofed.response.send_message.await_args.kwargs["ephemeral"]
    library.cog.gallery_store.snapshot.return_value = {"channel_id": None, "entries": []}
    next_page = library.click(1236)
    await view.following.callback(next_page)
    next_page.edit_original_response.assert_not_awaited()
    assert next_page.followup.send.await_args.kwargs["ephemeral"]


async def test_forbidden_source_and_disappearing_message_are_reported_privately(library):
    library.source.public = False
    assert await library.start() is None
    assert library.reads == []
    library.source.public = True
    library.source.fetch_message.side_effect = discord.NotFound(NS(status=404, reason="gone"), "gone")
    assert await library.start(902) is None
    assert "accessible" in library.published[-1].content
    library.cog.gallery_store.add.assert_not_awaited()
