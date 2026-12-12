"""Entrées Discord de l'aide locale, sans contacter Discord ni les fournisseurs."""

from dataclasses import replace
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from tests_evo.helpers import jobs_cog
from tests_evo.test_conversation_delivery import delivery
from utils.evo_config import NANO
from utils.evo_image_config import ImageConfig
from utils.evo_messages import utf16_length


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [False, True])
async def test_role_at_start_only_gives_a_hint_once_even_with_an_attachment(delivery, monkeypatch, configured):
    if configured:
        monkeypatch.setenv("EVO_HELP_ROLE_ID", "37")
    else:
        delivery.ctx.guild.self_role = NS(id=37)
    delivery.cog.config = replace(delivery.settings, chat_channels=frozenset({10}))
    delivery.cog._ready = AsyncMock(side_effect=AssertionError("L'aide a ouvert le budget"))
    request = delivery.message(310, "  <@&37> peux tu me créer une image de Pandi ?",
                               attachments=[delivery.attachment()])
    await delivery.cog.on_message(request)
    await delivery.cog.on_message(request)
    request.reply.assert_awaited_once()
    answer = delivery.published[0]
    assert "mon rôle" in answer.content and "Evo, liste tes outils" in answer.content
    assert "Evo.AI Bot Evolution" in answer.content and "<@" not in answer.content
    assert answer.options["allowed_mentions"].to_dict() == {"parse": []}
    assert answer.options["mention_author"] is False
    assert not delivery.downloads and not delivery.transport.calls
    assert not delivery.cog._cooldowns and not delivery.cog._last_messages
    delivery.cog._ready.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [
    "Tu as vu <@&37> ?", "<@&38> liste tes outils", "<@&1> liste tes outils",
    "<@&0> liste tes outils", "@everyone liste tes outils", "/evo crée une image de Pandi",
    "/evo-budget", "/evo-oublier", "/evo confirme", "/evo publie dans annonces",
])
async def test_other_roles_and_raw_non_help_commands_are_ignored(delivery, monkeypatch, content):
    delivery.ctx.guild.self_role = NS(id=37)
    monkeypatch.setenv("EVO_HELP_ROLE_ID", "38,39")
    message = delivery.message(311, content)
    await delivery.cog.on_message(message)
    message.reply.assert_not_awaited()
    delivery.bot.ensure_evo_leadership.assert_not_awaited()
    delivery.agent.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_help_checks_access_and_keeps_real_mention_precedence(delivery):
    delivery.ctx.guild.self_role = NS(id=37)
    delivery.permissions.denied.add(delivery.ctx.member.id)
    for identifier, content in enumerate(["<@&37> Bonjour", "/evo liste tes outils"], 400):
        message = delivery.message(identifier, content)
        await delivery.cog.on_message(message)
        message.reply.assert_not_awaited()
    delivery.permissions.denied.clear()
    message = delivery.message(405, "<@99> Qui possède <@&37> ?")
    await delivery.cog.on_message(message)
    message.reply.assert_awaited_once()
    assert delivery.agent.answer.await_args.args[1] == "Qui possède <@&37> ?"


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [
    "/evo liste tes outils", "/evo question:liste tes outils", "Evo, quels sont tes outils ?",
    "Évo, que peux-tu faire ?", "<@99> Peux-tu me lister tes outils stp ?",
    "<@!99> Donne-moi la liste de tes capacités.", "Evo, tu sais faire quoi ?",
])
async def test_tool_list_is_local_and_preserves_pending_work(delivery, content):
    cog = delivery.cog
    key = delivery.ctx.session_key
    proposal = NS(discard=Mock())
    waiting = NS(expires=time.monotonic() + 100, resume=Mock())
    cog._proposals[key] = proposal
    cog._media_followups[key] = waiting
    cog._last_messages[key] = ((555,), time.monotonic())
    cog._ready = AsyncMock(side_effect=AssertionError("L'aide a ouvert le budget"))
    cog.config = replace(delivery.settings, chat_channels=frozenset({10}))
    message = delivery.message(412, content, reference=555)
    await cog.on_message(message)
    await cog.on_message(message)
    message.reply.assert_awaited_once()
    text = delivery.published[-1].content
    assert "Mes outils" in text and "Discord" in text and "4 références" in text
    assert "retouche d’un avatar Discord" in text
    assert "/evo-galerie personnage" in text and "références du jeu" in text
    assert "/evo-galerie importer" not in text
    assert "Staff" not in text and "Build" not in text and "recherche Web" not in text
    proposal.discard.assert_not_called()
    waiting.resume.assert_not_called()
    assert cog._media_followups[key] is waiting
    assert not cog._cooldowns and cog._last_messages[key][0] == (555,)
    cog._ready.assert_not_awaited()
    delivery.agent.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_slash_help_empty_too_long_and_image_only_take_distinct_paths(delivery):
    cog = delivery.cog
    for index, value in enumerate(["", "  "], 320):
        interaction = delivery.interaction(index)
        await cog.evo.callback(cog, interaction, value)
        answer = delivery.published[-1].content
        assert "/evo question:liste tes outils" in answer and "image1" in answer
        assert "1 200" not in answer
    await cog.on_message(delivery.message(322, "/evo"))
    assert "/evo question:liste tes outils" in delivery.published[-1].content
    await cog.evo.callback(cog, delivery.interaction(323), "a" * 1201)
    assert "dépasse la limite de 1 200" in delivery.published[-1].content
    await cog.evo.callback(cog, delivery.interaction(324), image1=delivery.attachment())
    assert "Images reçues" in delivery.published[-1].content
    assert len(delivery.downloads) == 1 and not delivery.transport.calls
    delivery.agent.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_inventory_uses_available_modules_permissions_and_settings(delivery, monkeypatch):
    cog = delivery.cog
    guild = delivery.ctx.guild
    role = NS(id=48, name="Staff", managed=False)
    guild.roles = [role]
    delivery.ctx.member.roles = [role]
    delivery.bot.cogs.update(JobCog=jobs_cog({}), DofusWikiCog=NS(), ActiviteCog=NS(initialized=True))
    delivery.service.settings = ImageConfig(max_inputs=2)
    cog.config = replace(delivery.settings, public_job_data=True, public_member_data=True,
                         web_search_enabled=True, request_nano=NANO)
    monkeypatch.setenv("BUILD_ENABLED", "1")
    monkeypatch.setenv("BUILD_AI_ENABLED", "1")
    interaction = delivery.interaction(500)
    await cog.evo.callback(cog, interaction, "liste tes outils", prive=True)
    answer = delivery.published[-1].content
    interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
    assert "Staff" in answer and "inventaire administratif privé" in answer
    assert "/evo-galerie importer" in answer
    assert "recherche Web" in answer and "annuaire des artisans" in answer and "Build" not in answer
    assert "Sorties" in answer and "Dofus Rétro" in answer and "2 références" in answer
    assert utf16_length(answer) <= 1800 and not cog._last_messages
    delivery.ctx.member.roles.clear()
    delivery.attach_files = False
    cog.config = delivery.settings
    await cog.evo.callback(cog, delivery.interaction(501), "liste tes outils")
    answer = delivery.published[-1].content
    assert "Staff" not in answer and "annuaire des artisans" not in answer
    assert "recherche Web" not in answer and "création, retouche" not in answer
    assert "avatar Discord" not in answer
    delivery.agent.answer.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_no_avatar_editing_in_inventory_when_images_are_disabled_or_unfunded(delivery, enabled):
    delivery.service.settings = ImageConfig(enabled=enabled)
    delivery.cog.config = replace(delivery.settings, daily_nano=120_000_000)
    await delivery.cog.evo.callback(delivery.cog, delivery.interaction(506), "liste tes outils")
    assert "avatar Discord" not in delivery.published[-1].content
    delivery.agent.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_mixed_requests_are_not_consumed_as_inventory(delivery):
    question = "Liste tes outils et explique-moi les dernières annonces."
    await delivery.cog.evo.callback(delivery.cog, delivery.interaction(510), question)
    assert delivery.agent.answer.await_args.args[1] == question


@pytest.mark.asyncio
async def test_inventory_does_not_send_an_accidental_attachment_or_consume_a_gallery_request(delivery):
    cog = delivery.cog
    key = delivery.ctx.session_key
    pending = NS(expires=time.monotonic() + 100, message_id=409)
    cog._gallery_pending[key] = pending
    cog._last_messages[key] = ((409,), time.monotonic())
    message = delivery.message(410, "Evo, liste tes outils", reference=409,
                               attachments=[delivery.attachment()])
    await cog.on_message(message)
    assert "Mes outils" in delivery.published[-1].content
    assert not delivery.downloads and not delivery.transport.calls
    assert cog._gallery_pending[key] is pending and cog._last_messages[key][0] == (409,)
    delivery.agent.answer.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("enabled", "daily", "used", "expected"), [
    (False, 500_000_000, 0, "désactivées"),
    (True, 120_000_000, 0, "EVO_IMAGE_REQUEST_USD dépasse EVO_DAILY_USD"),
    (True, 500_000_000, 1, "journalier restant insuffisant"),
    (True, 500_000_000, 0, "configuration compatible"),
])
async def test_staff_image_diagnostic_checks_the_full_reservation(delivery, enabled, daily, used, expected):
    cog = delivery.cog
    delivery.ctx.member.guild_permissions.manage_guild = True
    delivery.service.settings = ImageConfig(enabled=enabled, max_inputs=3)
    cog.config = replace(delivery.settings, daily_nano=daily)
    data = await delivery.budget.status()
    data["day_nano"] = used
    delivery.budget.status = AsyncMock(return_value=data)
    interaction = delivery.interaction(521)
    await cog.budget_status.callback(cog, interaction)
    answer = delivery.published[-1].content
    interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    assert expected in answer and "3 références" in answer and "0.500000 USD" in answer
    assert "Aucun compteur" in answer and utf16_length(answer) <= 1800
    delivery.agent.answer.assert_not_awaited()
    assert not delivery.transport.calls


@pytest.mark.asyncio
async def test_invalid_image_config_does_not_hide_the_budget_or_other_tools(delivery, monkeypatch):
    cog = delivery.cog
    delivery.ctx.member.guild_permissions.manage_guild = True
    cog._images = None
    monkeypatch.setenv("EVO_IMAGE_MAX_INPUTS", "hors-plage")
    await cog.budget_status.callback(cog, delivery.interaction(540))
    answer = delivery.published[-1].content
    assert "Mois UTC" in answer and "EVO_IMAGE_MAX_INPUTS" in answer
    await cog.evo.callback(cog, delivery.interaction(541), "liste tes outils")
    assert "Discord" in delivery.published[-1].content and "EVO_IMAGE" not in delivery.published[-1].content
    delivery.agent.answer.assert_not_awaited()
