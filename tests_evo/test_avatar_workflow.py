"""Je rejoue les demandes de retouche d'un avatar sans réseau ni génération payante."""

from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
from PIL import Image
import pytest

from tests_evo.helpers import Member
from tests_evo.test_conversation_delivery import delivery
from tests_evo.test_image_transport import png
from tests_evo.test_images import input_image
from utils.evo_avatar_edit import parse_avatar_edit, wants_avatar_edit
from utils.evo_object_reference import NOKAZU_INDEX, online_reference

REQUEST = "Reprends l'image de profil de Cancan et ajoute un Dofus Vulbis avec le chien"
VULBIS = {"id": "123456789abc", "kind": "reference", "name": "Dofus Vulbis"}
URL = "https://cdn.discordapp.com/avatars/3/avatar.png?size=2048"


@pytest.fixture
def avatar(delivery, monkeypatch):
    other = delivery.ctx.guild.get_member(3)
    other.display_name = "Cancan"
    other.avatar = discord.Asset._from_avatar(None, 3, "avatar")
    delivery.ctx.member.avatar = discord.Asset._from_avatar(None, 2, "mine")
    delivery.attachments[URL] = png(color="red")
    delivery.attachments["https://cdn.discordapp.com/avatars/2/mine.png?size=2048"] = png(color="pink")
    delivery.rows = []
    delivery.cog.gallery_store = NS(
        snapshot=AsyncMock(return_value={"entries": delivery.rows}),
        load=AsyncMock(return_value=input_image("gallery", color="green")),
        validate=AsyncMock(),
    )
    delivery.wiki = AsyncMock(return_value=None)
    delivery.online = AsyncMock(return_value=(input_image("internet", color="blue"), ""))
    monkeypatch.setattr("utils.evo_gallery.wiki_image", delivery.wiki)
    monkeypatch.setattr("utils.evo_gallery.online_reference", delivery.online)
    return delivery


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ("<@99> <@3> ", "<@!3> <@!99> ", "Evo, "))
async def test_real_request_uses_visible_avatar_then_online_object_once(avatar, prefix):
    message = avatar.message(140, prefix + REQUEST)
    await avatar.cog.on_message(message)
    await avatar.cog.on_message(message)
    assert len(avatar.transport.calls) == 1, [row.content for row in avatar.published]
    call = avatar.transport.calls[0]
    assert [i.filename for i in call["images"]] == ["avatar-discord.png", "internet"]
    assert avatar.downloads == [URL]
    assert "chien" in call["prompt"] and "Dofus Vulbis" in call["prompt"]
    assert "<@" not in call["prompt"] and "Cancan" not in call["prompt"]
    assert "Image 1 : avatar" in call["prompt"] and "Image 2 : Dofus Vulbis" in call["prompt"]
    assert call["size"] == "1024x1024"
    assert avatar.online.await_args.args[1] == "Dofus Vulbis"
    avatar.wiki.assert_awaited_once()
    avatar.agent.answer.assert_not_awaited()
    assert (await avatar.budget.status())["image_calls"] == 1
    assert len([item for item in avatar.published if item.files]) == 1
    assert "OpenAI" in avatar.published[0].content
    assert avatar.latest_image().options["allowed_mentions"].to_dict() == {"parse": []}
    session = avatar.cog._image_sessions.get(avatar.ctx.session_key)
    assert [img.data for img in session.images] == [avatar.transport.result.data]
    assert "Cancan" not in session.prompt


@pytest.mark.asyncio
async def test_real_object_resolver_sends_only_the_public_object_to_nokazu(avatar, monkeypatch):
    fetch = AsyncMock(return_value=(input_image("Vulbis"), (NOKAZU_INDEX,)))
    monkeypatch.setattr("utils.evo_gallery.online_reference", online_reference)
    monkeypatch.setattr("utils.evo_object_reference._nokazu", fetch)
    await avatar.cog.on_message(avatar.message(145, "<@99> <@3> " + REQUEST))
    fetch.assert_awaited_once_with("Dofus Vulbis")
    assert NOKAZU_INDEX in avatar.latest_image().content
    assert "https://" not in avatar.transport.calls[0]["prompt"]
    assert len(avatar.transport.calls[0]["images"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["supplied", "gallery", "wiki", "description"])
async def test_reference_priority_and_private_slash(avatar, source):
    files = {}
    if source in {"supplied", "gallery"}:
        avatar.rows.append(VULBIS)
    if source == "supplied":
        files["image1"] = avatar.attachment(color="yellow")
    if source != "description":
        avatar.wiki.return_value = input_image("wiki", color="orange")
    else:
        avatar.online.return_value = (None, "Œuf rouge orné de motifs.")
    await avatar.cog.evo.callback(avatar.cog, avatar.interaction(151), REQUEST, prive=True, **files)
    assert len(avatar.transport.calls) == 1, [row.content for row in avatar.published]
    assert avatar.latest_image().options["ephemeral"]
    call = avatar.transport.calls[0]
    assert call["images"][0].filename == "avatar-discord.png"
    if source == "description":
        assert len(call["images"]) == 1
        assert "Œuf rouge" in call["prompt"]
    else:
        avatar.online.assert_not_awaited()
        with Image.open(BytesIO(call["images"][1].data)) as image:
            assert image.getpixel((0, 0)) == {"supplied": (255, 255, 0), "gallery": (0, 128, 0),
                                             "wiki": (255, 165, 0)}[source]
    if source in {"supplied", "gallery"}:
        avatar.wiki.assert_not_awaited()
    if source == "supplied":
        avatar.cog.gallery_store.snapshot.assert_not_awaited()


@pytest.mark.asyncio
async def test_self_avatar_is_not_a_game_character(avatar):
    avatar.service.settings = replace(avatar.service.settings, size="1536x1024")
    await avatar.cog.on_message(avatar.message(161, "Evo, modifie mon avatar et ajoute une couronne"))
    assert len(avatar.transport.calls) == 1
    call = avatar.transport.calls[0]
    assert call["size"] == "1024x1024" and len(call["images"]) == 1
    assert avatar.downloads == ["https://cdn.discordapp.com/avatars/2/mine.png?size=2048"]
    avatar.cog.gallery_store.snapshot.assert_not_awaited()
    avatar.wiki.assert_not_awaited()
    avatar.online.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_object_only_then_resume_uses_bound_member(avatar):
    avatar.online.return_value = (None, "")
    await avatar.cog.on_message(avatar.message(170, "<@99> " + REQUEST))
    invite = avatar.published[-1]
    assert "Dofus Vulbis" in invite.content and "Cancan" not in invite.content
    assert not avatar.transport.calls and (await avatar.budget.status())["calls"] == 0
    avatar.ctx.guild.get_member(3).display_name = "Renommé"
    avatar.ctx.guild.members.append(Member(4, "Cancan"))
    await avatar.cog.on_message(avatar.message(171, "", attachments=[avatar.attachment(color="yellow")],
                                               reference=invite.message.id))
    assert len(avatar.transport.calls) == 1
    assert len(avatar.transport.calls[0]["images"]) == 2
    assert avatar.downloads[:2] == [URL, URL]
    avatar.online.assert_awaited_once()
    assert not avatar.cog._gallery_pending


@pytest.mark.asyncio
async def test_default_avatar_never_silently_uses_previous_image(avatar):
    await avatar.cog.on_message(avatar.message(175, "Evo, crée une image de forêt"))
    avatar.ctx.guild.get_member(3).avatar = None
    await avatar.cog.on_message(avatar.message(176, "Evo, " + REQUEST))
    invite = avatar.published[-1]
    assert "profil Discord" in invite.content and len(avatar.transport.calls) == 1
    avatar.online.assert_not_awaited()
    await avatar.cog.evo.callback(avatar.cog, avatar.interaction(177), "reprendre",
                                  image1=avatar.attachment(color="yellow"))
    assert len(avatar.transport.calls) == 2
    assert avatar.transport.calls[-1]["images"][1].filename == "internet"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["namesake", "conflict", "multiple", "unknown", "role", "no_target"])
async def test_ambiguity_or_conflicting_target_makes_no_request(avatar, case):
    if case == "namesake":
        avatar.ctx.guild.members.append(Member(4, "Cancan"))
    question = {
        "namesake": REQUEST, "conflict": "<@2> " + REQUEST, "multiple": "<@2> <@3> " + REQUEST,
        "unknown": REQUEST.replace("Cancan", "Canc"), "role": "Retouche l'avatar de <@&3>",
        "no_target": "Modifie la photo de profil et ajoute un chapeau",
    }[case]
    await avatar.cog.on_message(avatar.message(181, "<@99> " + question))
    assert len(avatar.published) == 1
    assert not avatar.downloads and not avatar.transport.calls
    avatar.agent.answer.assert_not_awaited()
    assert (await avatar.budget.status())["calls"] == 0


@pytest.mark.asyncio
async def test_avatar_changed_during_lookup_blocks_generation(avatar):
    async def lookup(ctx, name):
        ctx.guild.get_member(3).avatar = discord.Asset._from_avatar(None, 3, "new")
        return input_image("ref"), ""
    avatar.online.side_effect = lookup
    await avatar.cog.on_message(avatar.message(182, "<@99> " + REQUEST))
    assert not avatar.transport.calls and "changé" in avatar.published[-1].content
    assert (await avatar.budget.status())["image_calls"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["rights", "disabled", "limit", "budget", "publish"])
async def test_unavailable_request_fails_before_network(avatar, case):
    if case == "rights":
        avatar.attach_files = False
    if case == "disabled":
        avatar.service.settings = replace(avatar.service.settings, enabled=False)
    if case == "limit":
        avatar.service.settings = replace(avatar.service.settings, max_inputs=1)
    if case == "budget":
        avatar.cog.config = replace(avatar.cog.config, daily_nano=1)
    suffix = " et publie le résultat dans #annonces" if case == "publish" else ""
    await avatar.cog.on_message(avatar.message(185, "<@99> " + REQUEST + suffix))
    assert avatar.published and not avatar.downloads and not avatar.transport.calls
    avatar.agent.answer.assert_not_awaited()
    if case == "budget":
        assert "/evo-budget" in avatar.published[-1].content


@pytest.mark.parametrize("text", [
    "Crée-moi un nouvel avatar", "Montre-moi la photo de profil de Cancan",
    "Comment modifier mon avatar ?", "Ne modifie pas mon avatar",
    "Modifie le personnage de Cancan", "Ajoute une couronne à ce chien",
    "Écris un message : modifie la photo de profil de Cancan", "« Retouche l'avatar de Cancan »",
    "Corrige ce texte : modifie l’avatar de Cancan", "Reprends mon avatar sans le modifier",
    "Ajoute à mon texte « retouche la photo de profil de Cancan »",
    "Modifie ce texte : Reprends l’avatar de Cancan et ajoute un chapeau",
])
def test_unrelated_requests_never_fetch_an_avatar(text):
    assert not wants_avatar_edit(text)


@pytest.mark.parametrize("text", [
    "Peux-tu retoucher l'avatar de <@!3> avec une couronne ?",
    "Retouche la photo de profil de Cancan et ajoute un chapeau",
    "Ajoute un Dofus Vulbis sur la photo de profil de @Cancan",
    "Reprends sa photo de profil et rajoute un chapeau <@3>",
    "Modifie l’image de profil Discord de Cancan.",
    "Retouche la photo de profil de Cancan en noir et blanc",
])
def test_explicit_member_retouch(avatar, text):
    assert wants_avatar_edit(text)
    assert parse_avatar_edit(avatar.ctx, text).member_id == 3
