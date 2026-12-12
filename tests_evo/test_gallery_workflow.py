"""Je rejoue la demande de Cancan par les véritables points d'entrée sans accès réseau."""

from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from PIL import Image
import pytest

from tests_evo.helpers import entry
from tests_evo.test_conversation_delivery import delivery
from tests_evo.test_image_transport import png
from tests_evo.test_images import input_image
from utils.evo_config import EvoError
from utils.evo_gallery import gallery_brief, validate_gallery, wiki_image
from utils.evo_media import standalone_image, media_request
from utils.evo_routing import publication_read_request


QUESTION = ("peux tu me créer une image (inspire toi des images de guilde déjà créé) "
            "et pour annoncer que pandi a enfin son tabi "
            "(donc il faut que tu mettes le perso de pandi avec le tabi)")
PANDI = dict(id="aaaaaaaaaaaa", kind="personnage", name="Pandi", owner_id=3, sha256="red")
TABI = dict(id="bbbbbbbbbbbb", kind="reference", name="Tabi", owner_id=None, sha256="green")
STYLE = dict(id="cccccccccccc", kind="style", name="Évolution", owner_id=None, sha256="blue")
BANNER = dict(id="dddddddddddd", kind="style", name="Accueil", owner_id=None, sha256="gold")


@pytest.fixture
def demo(delivery):
    case = delivery
    case.rows = [PANDI, TABI, STYLE, BANNER]
    case.cog.gallery_store = NS(
        snapshot=AsyncMock(return_value={"entries": case.rows, "channel_id": 10}),
        load=AsyncMock(side_effect=lambda ctx, row: input_image(row["name"], row["sha256"])),
        validate=AsyncMock(),
    )
    case.transport.result = replace(case.transport.result, width=768, height=512,
                                    data=png(size=(768, 512), color="purple"))
    return case


def test_cancan_is_a_single_image_request_without_destination():
    assert standalone_image(QUESTION)
    assert media_request(QUESTION) is None
    brief = gallery_brief(QUESTION)
    assert brief.character == "Pandi" and brief.reference == "Tabi" and brief.style
    assert brief.title == "Pandi a enfin son Tabi !"
    assert standalone_image("Peux-tu me créer une affiche afin de célébrer ce succès ?")
    assert not standalone_image(QUESTION + " et publie-la dans #annonces")
    post = QUESTION + " et publie-la dans #annonces"
    assert media_request(post)["destination"] == "#annonces"
    assert publication_read_request(post) is None
    assert media_request(QUESTION + " « et publie-la dans #annonces »") is None
    summary = "Crée une affiche avec le bilan des dernières sorties"
    assert publication_read_request(summary + " puis publie-la dans #annonces") == summary
    assert not standalone_image("Crée un logo puis cherche les activités")
    assert not standalone_image("Dessine un Iop et liste les membres")


@pytest.mark.asyncio
async def test_exact_discord_request_renders_one_poster_with_ordered_references(demo):
    message = demo.message(122, "<@99> " + QUESTION)
    await demo.cog.on_message(message)
    await demo.cog.on_message(message)
    assert len(demo.transport.calls) == 1, [row.content for row in demo.published]
    call = demo.transport.calls[0]
    assert [i.filename for i in call["images"]] == ["Pandi", "Tabi", "Accueil", "Évolution"]
    assert call["size"] == "1536x1024"
    assert "Image 1 : personnage Pandi" in call["prompt"]
    assert "Image 2 : Tabi" in call["prompt"]
    assert "Image 3 : style graphique" in call["prompt"]
    assert "Image 4 : style graphique" in call["prompt"]
    assert not demo.cog._proposals and not demo.cog._gallery_pending
    demo.agent.answer.assert_not_awaited()
    assert (await demo.budget.status())["image_calls"] == 1
    assert len([item for item in demo.published if item.files]) == 1
    with Image.open(BytesIO(demo.latest_image().files[0][1])) as image:
        assert image.size == (768, 512)
        assert image.getpixel((8, 8))[:3] == (128, 0, 128)
        assert image.getpixel((8, 508))[:3] != (128, 0, 128)


@pytest.mark.asyncio
@pytest.mark.parametrize(("missing", "label"), [(PANDI, "Pandi"), (TABI, "Tabi")])
async def test_missing_one_request_only_that_file_then_use_reply(demo, missing, label):
    demo.rows.remove(missing)
    await demo.cog.on_message(demo.message(101, "Evo, " + QUESTION))
    prompt = demo.published[-1]
    assert label in prompt.content
    assert ("Pandi" if label == "Tabi" else "Tabi") not in prompt.content
    assert not demo.transport.calls and (await demo.budget.status())["calls"] == 0
    assert prompt.options["view"].children[0].label == "Reprendre la création"
    supplied = demo.attachment(color="yellow")
    reply = demo.message(102, "", attachments=[supplied], reference=prompt.message.id)
    await demo.cog.on_message(reply)
    assert len(demo.transport.calls) == 1
    with Image.open(BytesIO(demo.transport.calls[0]["images"][0 if label == "Pandi" else 1].data)) as image:
        assert image.getpixel((0, 0)) == (255, 255, 0)
    assert missing not in demo.rows
    assert not demo.cog._gallery_pending


@pytest.mark.asyncio
async def test_non_original_player_cannot_resume_and_private_slash_stays_private(demo):
    demo.rows.clear()
    await demo.cog.evo.callback(demo.cog, demo.interaction(100), QUESTION, prive=True)
    view = demo.published[-1].options["view"]
    click = demo.interaction(110, author=demo.ctx.guild.get_member(3))
    click.channel_id = demo.channel.id
    assert not await view.interaction_check(click)
    assert not demo.transport.calls
    demo.rows.extend([PANDI, TABI, STYLE])
    owner = demo.interaction(111)
    owner.channel_id = demo.channel.id
    assert await view.interaction_check(owner)
    await view.children[0].callback(owner)
    owner.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
    assert len(demo.transport.calls) == 1
    assert demo.latest_image().options["ephemeral"]
    with pytest.raises(EvoError, match="expiré"):
        await view.children[0].callback(owner)
    assert len(demo.transport.calls) == 1


@pytest.mark.asyncio
async def test_ambiguity_requests_id_and_honours_exact_choice(demo):
    demo.rows.append(dict(PANDI, id="eeeeeeeeeeee", owner_id=2, sha256="pink"))
    await demo.cog.on_message(demo.message(101, "Evo, " + QUESTION))
    invite = demo.published[-1]
    assert PANDI["id"] in invite.content and "eeeeeeeeeeee" in invite.content
    assert not demo.transport.calls
    await demo.cog.on_message(demo.message(102, PANDI["id"], reference=invite.message.id))
    assert demo.transport.calls[0]["images"][0].data == input_image(color="red").data


@pytest.mark.asyncio
async def test_expiry_and_forget_do_not_regenerate(demo):
    demo.rows.remove(PANDI)
    await demo.cog.on_message(demo.message(101, "Evo, " + QUESTION))
    key = demo.ctx.session_key
    demo.cog._gallery_pending[key].expires = 0
    await demo.cog.on_message(demo.message(102, "Evo, reprendre"))
    assert key not in demo.cog._gallery_pending and not demo.transport.calls
    await demo.cog.on_message(demo.message(103, "Evo, " + QUESTION))
    assert key in demo.cog._gallery_pending
    await demo.cog.forget.callback(demo.cog, demo.interaction(104))
    assert key not in demo.cog._gallery_pending and not demo.transport.calls


@pytest.mark.asyncio
async def test_limit_no_silent_removal_and_no_reference_after_revocation(demo):
    demo.service.settings = replace(demo.service.settings, max_inputs=2)
    await demo.cog.on_message(demo.message(101, "Evo, " + QUESTION))
    assert "limite" in demo.published[-1].content
    assert not demo.transport.calls
    demo.service.settings = replace(demo.service.settings, max_inputs=3)
    await demo.cog.on_message(demo.message(102, "Evo, " + QUESTION))
    assert len(demo.transport.calls[0]["images"]) == 3
    demo.cog.gallery_store.validate.side_effect = EvoError("Cette référence a été retirée.")
    await demo.cog.on_message(demo.message(103, "Evo, renvoie la dernière image"))
    assert "retirée" in demo.published[-1].content
    assert len([item for item in demo.published if item.files]) == 1
    assert len(demo.transport.calls) == 1


@pytest.mark.asyncio
async def test_restricted_gallery_reference_cannot_be_exported(demo):
    demo.ctx.gallery_store = demo.cog.gallery_store
    source = dict(PANDI, source_channel_id=20)
    await validate_gallery(demo.ctx, [source], 20)
    with pytest.raises(EvoError, match="réservée"):
        await validate_gallery(demo.ctx, [source], 30)


@pytest.mark.asyncio
async def test_wiki_rejects_certificate_and_uses_verified_image_only(demo):
    wiki = NS(client=NS(items=AsyncMock(), detail=AsyncMock()), image_client=object(),
              resolve_item_image=AsyncMock(return_value=NS(data=png(), stale=False)))
    demo.bot.cogs["DofusWikiCog"] = wiki
    certificate = entry(name="Tabi", category="Certificat")
    wiki.client.items.return_value = [certificate, entry(name="Cadeau Tabi", category="Cadeau")]
    assert await wiki_image(demo.ctx, "Tabi") is None
    wiki.client.detail.assert_not_awaited()
    mount = entry(name="Tabi", category="Monture")
    wiki.client.items.return_value = [certificate, mount]
    assert (await wiki_image(demo.ctx, "tabi")).filename == "reference-jeu.png"
    wiki.client.detail.assert_awaited_once_with(mount)


@pytest.mark.asyncio
async def test_first_attachment_fills_character_and_wiki_still_supplies_mount(demo):
    demo.rows.remove(PANDI)
    demo.rows.remove(TABI)
    wiki = NS(client=NS(items=AsyncMock(return_value=[entry(name="Tabi", category="Monture")]),
                        detail=AsyncMock()), image_client=object(),
              resolve_item_image=AsyncMock(return_value=NS(data=png(), stale=False)))
    demo.bot.cogs["DofusWikiCog"] = wiki
    await demo.cog.on_message(demo.message(101, "Evo, " + QUESTION, attachments=[demo.attachment()]))
    assert len(demo.transport.calls) == 1
    assert demo.transport.calls[0]["images"][1].filename == "reference-jeu.png"


@pytest.mark.asyncio
async def test_ordinary_creation_does_not_require_a_player_capture(demo):
    await demo.cog.on_message(demo.message(101, "Evo, crée une image de Paris"))
    assert len(demo.transport.calls) == 1 and not demo.transport.calls[0]["images"]
    demo.agent.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_character_and_partial_replies(demo):
    demo.rows.clear()
    text = "Peux-tu me créer une image du personnage de Coca-Cola avec son Dragoune Rose ?"
    await demo.cog.on_message(demo.message(101, "Evo, " + text))
    prompt = demo.published[-1]
    assert "Coca-Cola" in prompt.content and "Dragoune Rose" in prompt.content
    await demo.cog.on_message(demo.message(102, "", attachments=[demo.attachment()], reference=prompt.message.id))
    assert not demo.transport.calls
    assert "Dragoune Rose" in demo.published[-1].content and "Coca-Cola" not in demo.published[-1].content
    await demo.cog.evo.callback(demo.cog, demo.interaction(104), "reprendre", image1=demo.attachment(color="blue"))
    assert len(demo.transport.calls[0]["images"]) == 2
