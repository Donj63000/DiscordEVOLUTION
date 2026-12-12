"""J'exerce les callbacks Discord de la galerie avec la vraie persistance et sans réseau."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import discord
from discord.ext import commands
import pytest

from evo import EvoCog
from tests_evo.test_gallery_store import gallery
from utils.evo_gallery_ui import ConfirmGallery, OwnerRequest, SAMPLES


pytestmark = pytest.mark.asyncio


@pytest.fixture
def ui(gallery, monkeypatch):
    monkeypatch.setenv("EVO_ENABLED", "1")
    monkeypatch.setattr("utils.evo_gallery_ui.prepare_attachment", gallery.download)
    ctx = gallery.ctx
    channel = MagicMock(spec=discord.TextChannel)
    channel.id, channel.name, channel.guild = ctx.channel.id, ctx.channel.name, ctx.guild
    channel.permissions_for.side_effect = ctx.channel.permissions_for
    channel.send = AsyncMock()
    ctx.guild.text_channels[0] = channel
    ctx.channel = gallery.staff.channel = channel
    cog = EvoCog(ctx.bot)
    cog.config = ctx.config
    views = []

    def interaction(member=None, *, salon=channel):
        user = member or ctx.member
        interaction = NS(guild=ctx.guild, guild_id=ctx.guild.id, user=user, channel=salon,
                         channel_id=salon.id, content="", view=None, files=[],
                         response=NS(defer=AsyncMock(), send_message=AsyncMock(), edit_message=AsyncMock()))

        async def edit_original_response(**payload):
            assert not payload["allowed_mentions"].everyone
            interaction.content = payload["content"]
            interaction.view = payload.get("view")
            if interaction.view:
                views.append(interaction.view)
            for file in payload.get("attachments", []):
                interaction.files.append((file.filename, file.fp.read()))

        interaction.edit_original_response = AsyncMock(side_effect=edit_original_response)
        return interaction

    async def invoke(action, actor=None, **options):
        command = cog.gallery.get_command(action)
        assert command.binding is cog
        call = interaction(actor)
        await command.callback(command.binding, call, **options)
        call.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return call

    async def click(view, action, actor=None):
        call = interaction(actor)
        assert await view.interaction_check(call)
        await getattr(view, action).callback(call)
        return call

    yield NS(**vars(gallery), owner=ctx.member, admin=gallery.staff.member,
             cog=cog, invoke=invoke, click=click, interaction=interaction)
    for view in views:
        view.stop()
    for call in channel.send.await_args_list:
        call.kwargs["view"].stop()


async def test_gallery_callbacks_bound_in_real_discord_tree():
    bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
    try:
        cog = EvoCog(bot)
        await bot.add_cog(cog)
        group = bot.tree.get_command("evo-galerie")
        assert group.guild_only and {cmd.name for cmd in group.commands} == {
            "configurer", "importer", "personnage", "reference", "style", "liste", "voir", "supprimer",
        }
        assert all(command.binding is cog for command in group.commands)
        assert [p.name for p in group.get_command("personnage").parameters] == ["nom", "image", "joueur"]
        model = next(p for p in group.get_command("style").parameters if p.name == "modele")
        assert {choice.value for choice in model.choices} == set(SAMPLES)
    finally:
        await bot.close()


@pytest.mark.parametrize("name", ["Val", "Pandi", "Mule-Pandi", "Ancien-Pandi"])
async def test_confirmation_accepts_own_alias_main_mule_or_profile(ui, name):
    ui.ctx.bot.cogs["PlayersCog"] = NS(initialized=True, persos_data={
        str(ui.owner.id): {"main": "Pandi", "mules": ["Mule-Pandi"]},
    })
    profile = NS(guild_id=ui.ctx.guild.id, owner_id=ui.owner.id, player_name="Ancien-Pandi")
    search = AsyncMock(return_value=[profile])
    ui.ctx.bot.cogs["ProfilCog"] = NS(store=NS(search=search))
    preview = await ui.invoke("personnage", nom=name, image=ui.attachment)
    assert isinstance(preview.view, ConfirmGallery)
    assert "OpenAI" in preview.content and "/evo-galerie supprimer" in preview.content
    assert preview.files == [("apercu.png", ui.attachment.data)]
    assert not ui.console.messages
    accepted = await ui.click(preview.view, "confirm")
    assert "partagée" in accepted.content and preview.view.is_finished()
    assert not await preview.view.interaction_check(ui.interaction())
    entry, = (await ui.store.snapshot(ui.ctx))["entries"]
    assert (entry["name"], entry["owner_id"]) == (name, ui.owner.id)
    assert search.await_count == (2 if name == "Ancien-Pandi" else 0)
    ui.ctx.channel.send.assert_not_awaited()


async def test_character_validation_rejects_unrelated_or_cross_guild_records(ui):
    ui.ctx.bot.guilds.append(NS(id=987))
    ui.ctx.bot.cogs["PlayersCog"] = NS(initialized=True, persos_data={str(ui.owner.id): {"main": "Pandi"}})
    profiles = [
        NS(guild_id=987, owner_id=ui.owner.id, player_name="Pandi"),
        NS(guild_id=ui.ctx.guild.id, owner_id=ui.admin.id, player_name="Pandi"),
        NS(guild_id=ui.ctx.guild.id, owner_id=ui.owner.id, player_name="Pandi-bis"),
    ]
    ui.ctx.bot.cogs["ProfilCog"] = NS(store=NS(search=AsyncMock(return_value=profiles)))
    missing = await ui.invoke("personnage", nom="Pandi", image=ui.attachment)
    assert "/membre principal" in missing.content and "/membre ajouter-mule" in missing.content
    other = await ui.invoke("personnage", nom=ui.admin.name, image=ui.attachment, joueur=ui.admin)
    assert "propres captures" in other.content
    invalid = await ui.invoke("personnage", nom="@everyone", image=ui.attachment)
    assert "sans mention" in invalid.content
    ui.download.assert_not_awaited()
    ui.ctx.channel.send.assert_not_awaited()
    assert not ui.console.messages


async def test_staff_suggestion_only_owner_can_review_and_consent(ui):
    proposed = await ui.invoke("personnage", ui.admin, nom=ui.owner.name,
                               image=ui.attachment, joueur=ui.owner)
    assert "validation du propriétaire" in proposed.content and not proposed.files
    notice = ui.ctx.channel.send.await_args
    request = notice.kwargs["view"]
    assert isinstance(request, OwnerRequest) and not notice.kwargs["allowed_mentions"].users
    assert "file" not in notice.kwargs and "attachments" not in notice.kwargs
    ui.download.assert_not_awaited()
    for stranger in (ui.interaction(ui.admin), ui.interaction(salon=ui.channel)):
        assert not await request.interaction_check(stranger)
        assert stranger.response.send_message.await_args.kwargs["ephemeral"]
    preview = await ui.click(request, "review")
    preview.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    assert preview.files and "OpenAI" in preview.content and not ui.console.messages
    assert not await preview.view.interaction_check(ui.interaction(ui.admin))
    await ui.click(preview.view, "confirm")
    row, = (await ui.store.snapshot(ui.staff))["entries"]
    assert row["owner_id"] == ui.owner.id


async def test_role_and_character_are_rechecked_before_acceptance(ui):
    await ui.invoke("personnage", ui.admin, nom=ui.owner.name, image=ui.attachment, joueur=ui.owner)
    request = ui.ctx.channel.send.await_args.kwargs["view"]
    ui.admin.roles = []
    refused = await ui.click(request, "review")
    assert "ne peut plus" in refused.content and not refused.files
    record = {"main": "Pandi"}
    ui.ctx.bot.cogs["PlayersCog"] = NS(initialized=True, persos_data={str(ui.owner.id): record})
    preview = await ui.invoke("personnage", nom="Pandi", image=ui.attachment)
    record.clear()
    refused = await ui.click(preview.view, "confirm")
    assert "/membre principal" in refused.content and not ui.console.messages


async def test_staff_configures_and_approves_style_and_game_reference(ui):
    configured = await ui.invoke("configurer", ui.admin, salon=ui.channel)
    assert "enregistré" in configured.content
    assert (await ui.store.snapshot(ui.ctx))["channel_id"] == ui.channel.id
    preview = await ui.invoke("style", ui.admin, nom="Évolution", modele="activite.png")
    assert preview.files[0][1].startswith(b"\x89PNG") and "Style de guilde" in preview.content
    assert not (await ui.store.snapshot(ui.ctx))["entries"]
    await ui.click(preview.view, "confirm", ui.admin)
    ui.download.assert_not_awaited()
    reference = await ui.invoke("reference", ui.admin, nom="Tabi", image=ui.attachment)
    assert "Référence de jeu" in reference.content
    await ui.click(reference.view, "confirm", ui.admin)
    rows = (await ui.store.snapshot(ui.ctx))["entries"]
    assert [row["kind"] for row in rows] == ["style", "reference"]
    ui.ctx.channel.send.assert_not_awaited()


async def test_staff_only_callbacks_and_revoked_permission(ui):
    for command, args in (
        ("configurer", {"salon": ui.channel}), ("importer", {}),
        ("style", {"nom": "Évolution", "modele": "activite.png"}),
        ("reference", {"nom": "Tabi", "image": ui.attachment}),
    ):
        denied = await ui.invoke(command, **args)
        assert "Staff" in denied.content and not denied.files
    ui.download.assert_not_awaited()
    preview = await ui.invoke("style", ui.admin, nom="Emblème", image=ui.attachment)
    ui.admin.roles = []
    denied = await ui.click(preview.view, "confirm", ui.admin)
    assert "Staff" in denied.content and not ui.console.messages


async def test_style_whitelist_file_size_and_stale_buttons(ui):
    for options in ({}, {"modele": "entree.png", "image": ui.attachment}, {"modele": "../inconnu.png"}):
        invalid = await ui.invoke("style", ui.admin, nom="Évolution", **options)
        assert invalid.content and not invalid.files and not invalid.view
    preview = await ui.invoke("personnage", nom=ui.owner.name, image=ui.attachment)
    ui.cog._state_version += 1
    assert not await preview.view.interaction_check(ui.interaction())
    ui.ctx.guild.filesize_limit = 5
    oversized = await ui.invoke("personnage", nom=ui.owner.name, image=ui.attachment)
    assert "taille" in oversized.content and not oversized.files
    assert not ui.console.messages


async def test_private_browsing_then_cancel_and_confirm_removal(ui):
    empty = await ui.invoke("liste")
    assert "Aucune référence" in empty.content
    entry = await ui.store.add(ui.ctx, kind="personnage", name="Pandi", attachment=ui.attachment,
                               owner_id=ui.owner.id)
    listed = await ui.invoke("liste")
    assert "Pandi" in listed.content and entry["id"] in listed.content
    for query in ("pandi", entry["id"]):
        preview = await ui.invoke("voir", ui.admin, nom=query)
        assert preview.files == [("apercu.png", ui.attachment.data)] and not preview.view
    ui.admin.roles = []
    denied = await ui.invoke("supprimer", ui.admin, code=entry["id"])
    assert "non autorisé" in denied.content and not denied.view
    removal = await ui.invoke("supprimer", code=entry["id"])
    cancelled = await ui.click(removal.view, "cancel")
    assert cancelled.response.edit_message.await_args.kwargs["view"] is None
    assert (await ui.store.snapshot(ui.ctx))["entries"] == [entry]
    removal = await ui.invoke("supprimer", code=entry["id"])
    assert not await removal.view.interaction_check(ui.interaction(ui.admin))
    done = await ui.click(removal.view, "confirm")
    assert "retirée" in done.content and not (await ui.store.snapshot(ui.ctx))["entries"]
    missing = await ui.invoke("voir", nom=entry["id"])
    assert "Aucune référence" in missing.content and not missing.files
    ui.ctx.channel.send.assert_not_awaited()


async def test_list_paginates_and_ambiguous_names_need_a_code(ui):
    rows = [{"kind": "personnage", "name": "Pandi", "id": f"{i:012x}"} for i in range(11)]
    ui.cog.gallery_store.snapshot = AsyncMock(return_value={"entries": rows})
    first = await ui.invoke("liste")
    second = await ui.invoke("liste", page=2)
    assert "1/2" in first.content and rows[0]["id"] not in first.content
    assert "2/2" in second.content and rows[0]["id"] in second.content
    outside = await ui.invoke("liste", page=3)
    assert "entre 1 et 2" in outside.content
    ambiguous = await ui.invoke("voir", nom="Pandi")
    assert "Plusieurs" in ambiguous.content and not ambiguous.files
    assert not ui.console.messages
