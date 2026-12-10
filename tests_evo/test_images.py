import asyncio
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image

from tests_evo.budget_helpers import create_budget
from tests_evo.helpers import context, config
from utils.evo_budget import BudgetLimitError
from utils.evo_config import EvoError
from utils.evo_image_config import ImageConfig
from utils.evo_image_pricing import quote_image
from utils.evo_image_transport import ImageInput, ImageOutput, ImageProviderError, image_usage
from utils.evo_images import ImageResult, ImageService, ImageSession, ImageSessions


def input_image(name="reference.png", color="red"):
    stream = BytesIO()
    Image.new("RGB", (32, 32), color).save(stream, format="PNG")
    return ImageInput(stream.getvalue(), name, "image/png", 32, 32)


def output_image(*, usage=None, name="evo-image.png", color="blue"):
    image = input_image(name, color)
    if usage is None:
        usage = {
            "input_tokens": 300,
            "input_tokens_details": {"text_tokens": 100, "image_tokens": 200},
            "output_tokens": 800,
            "total_tokens": 1100,
        }
    return ImageOutput(image.data, image.filename, image.mime_type,
                       image.width, image.height, usage)


class ImageTransport:
    def __init__(self):
        self.calls = []
        self.result = output_image()
        self.callback = None
        self.closed = False

    async def generate(self, **payload):
        self.calls.append(payload)
        if self.callback:
            await self.callback()
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result

    async def close(self):
        self.closed = True


class ImageServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config = config(daily_nano=2_000_000_000, monthly_nano=5_000_000_000,
                             user_daily_calls=100, session_seconds=120)
        self.ctx = context(self.config)
        self.ctx.bot.ensure_evo_leadership = AsyncMock()
        self.budget = await create_budget(self.config)
        self.now = 0.0
        self.sessions = ImageSessions(clock=lambda: self.now)
        self.transport = ImageTransport()
        self.settings = ImageConfig()
        self.service = ImageService(self.config, self.budget, self.sessions,
                                    settings=self.settings, transport=self.transport)

    async def asyncTearDown(self):
        await self.service.close()
        await self.budget.close()

    async def generate(self, question="Génère une image de notre guilde", trigger=1, **options):
        return await self.service.handle(self.ctx, question, trigger, **options)

    async def assert_no_spend(self):
        self.assertEqual(self.transport.calls, [])
        self.assertEqual((await self.budget.status())["calls"], 0)

    async def test_generation_publishes_actual_result_and_accounts_provider_usage(self):
        result = await self.generate("Crée une bannière pour la guilde")
        self.assertIsInstance(result, ImageResult)
        self.assertEqual(result.image.data, self.transport.result.data)
        self.assertIs(self.ctx.image_result, result)
        self.assertFalse(result.pending_usage)
        self.assertFalse(result.reused)
        call = self.transport.calls[0]
        self.assertEqual(call["model"], self.settings.model)
        self.assertEqual(call["images"], ())
        self.assertEqual(call["size"], "1536x1024")
        self.assertEqual(call["quality"], "medium")
        self.assertIn("Crée une bannière pour la guilde", call["prompt"])
        self.assertEqual((await self.budget.status())["image_used_nano"],
                         quote_image(100, 200, 800, model=self.settings.model))

    async def test_four_uploaded_photos_are_forwarded_in_order_for_montage(self):
        attachments = tuple(NS(id=index, filename=f"{index}.png") for index in range(4))
        inputs = tuple(input_image(f"photo-{index}.png") for index in range(4))
        with patch("utils.evo_images.prepare_attachment", new=AsyncMock(side_effect=inputs)) as prepare:
            result = await self.generate("Fais un montage de ces photos avec notre logo", attachments=attachments)
        self.assertEqual(prepare.await_count, 4)
        self.assertEqual(self.transport.calls[0]["images"], inputs)
        self.assertEqual(result.session.images, (result.image,))

    async def test_edit_followup_reuses_last_generated_image_without_downloading_again(self):
        original = await self.generate("Crée un logo sur fond transparent")
        self.transport.result = output_image(color="green")
        with patch("utils.evo_images.prepare_attachment", new=AsyncMock()) as prepare:
            updated = await self.generate("Ajoute le nom Évolution en doré", trigger=2)
        prepare.assert_not_awaited()
        self.assertEqual(self.transport.calls[-1]["images"], (original.image,))
        self.assertEqual(self.transport.calls[-1]["background"], "transparent")
        self.assertEqual(updated.image.data, self.transport.result.data)
        self.assertNotEqual(updated.session.token, original.session.token)
        self.assertEqual((await self.budget.status())["image_calls"], 2)

    async def test_upload_without_instruction_waits_without_paid_call(self):
        source = input_image()
        with patch("utils.evo_images.prepare_attachment", new=AsyncMock(return_value=source)):
            pending = await self.generate("", attachments=(NS(id=1),))
        self.assertIsInstance(pending, ImageSession)
        self.assertTrue(pending.pending)
        self.assertEqual(pending.images, (source,))
        await self.assert_no_spend()
        edited = await self.generate("Remplace le fond par un donjon", trigger=2)
        self.assertEqual(self.transport.calls[0]["images"], (source,))
        self.assertFalse(edited.session.pending)

    async def test_normal_text_does_not_generate_images(self):
        result = await self.generate("Quel est le meilleur donjon pour mon groupe ?")
        self.assertIsNone(result)
        await self.assert_no_spend()

    async def test_writing_translation_explanation_and_quoted_requests_do_not_generate(self):
        await self.generate()
        questions = (
            "Écris un message qui demande de créer une image pour la guilde.",
            "Traduis 'génère une image de dragon' en anglais.",
            "Peux-tu reformuler ce message : crée une image de notre guilde",
            "> Génère une image de dragon",
            "« Ajoute un dragon sur cette photo »",
            "Explique comment générer une image",
            "Ne génère pas d'image pour le moment",
        )
        before = await self.budget.status()
        for index, question in enumerate(questions, 2):
            with self.subTest(question=question):
                result = await self.generate(question, trigger=index)
                self.assertIsNone(result)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(await self.budget.status(), before)

    async def test_writing_text_on_an_image_is_an_edit(self):
        original = await self.generate()
        result = await self.generate("Écris Évolution sur cette image", trigger=2)
        self.assertIsInstance(result, ImageResult)
        self.assertEqual(self.transport.calls[-1]["images"], (original.image,))

    async def test_generation_request_after_upload_uses_the_uploaded_photos(self):
        sources = (input_image("first.png"), input_image("second.png", "green"))
        with patch("utils.evo_images.prepare_attachment", new=AsyncMock(side_effect=sources)):
            await self.generate("", attachments=(NS(id=1), NS(id=2)))
        result = await self.generate("Génère un montage de la guilde avec ces photos", trigger=2)
        self.assertIsInstance(result, ImageResult)
        self.assertEqual(self.transport.calls[0]["images"], sources)

    async def test_new_generation_after_result_starts_without_previous_image(self):
        await self.generate()
        await self.generate("Génère une image de dragon rouge dans le ciel", trigger=2)
        self.assertEqual(self.transport.calls[-1]["images"], ())

    async def test_edit_without_image_explains_what_is_missing_before_reserving(self):
        with self.assertRaisesRegex(EvoError, "Joins une image"):
            await self.generate("Retouche cette photo")
        await self.assert_no_spend()

    async def test_too_many_sources_are_refused_before_download_or_charge(self):
        with patch("utils.evo_images.prepare_attachment", new=AsyncMock()) as prepare:
            with self.assertRaisesRegex(EvoError, "maximum 4"):
                await self.generate(attachments=tuple(NS(id=index) for index in range(5)))
        prepare.assert_not_awaited()
        await self.assert_no_spend()

    async def test_invalid_upload_does_not_reserve_budget(self):
        with patch("utils.evo_images.prepare_attachment", new=AsyncMock(side_effect=EvoError("Image invalide"))):
            with self.assertRaisesRegex(EvoError, "Image invalide"):
                await self.generate("Retouche cette photo", attachments=(NS(id=1),))
        await self.assert_no_spend()

    async def test_permission_revocation_before_http_refunds_unsubmitted_reservation(self):
        calls = 0

        async def leadership():
            nonlocal calls
            calls += 1
            if calls == 2:
                self.ctx.channel.denied.add(self.ctx.member.id)

        self.ctx.bot.ensure_evo_leadership.side_effect = leadership
        with self.assertRaisesRegex(EvoError, "Permission"):
            await self.generate()
        await self.assert_no_spend()

    async def test_permission_revocation_after_http_prevents_delivery_and_preserves_charge(self):
        async def revoke():
            self.ctx.channel.denied.add(self.ctx.member.id)

        self.transport.callback = revoke
        with self.assertRaisesRegex(EvoError, "Permission"):
            await self.generate()
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual((await self.budget.status())["image_used_nano"],
                         quote_image(100, 200, 800, model=self.settings.model))
        with self.assertRaises(EvoError):
            await self.generate("Renvoie l'image", trigger=2)
        self.assertEqual(len(self.transport.calls), 1)

    async def test_member_leaving_after_http_prevents_delivery(self):
        async def leave():
            self.ctx.guild.members.remove(self.ctx.member)

        self.transport.callback = leave
        with self.assertRaisesRegex(EvoError, "membre n'est plus accessible"):
            await self.generate()
        self.assertEqual(len(self.transport.calls), 1)

    async def test_budget_limit_prevents_provider_call(self):
        self.budget.config = replace(self.config, daily_nano=100_000_000)
        with self.assertRaises(BudgetLimitError):
            await self.generate()
        await self.assert_no_spend()

    async def test_duplicate_trigger_never_pays_twice(self):
        await self.generate()
        with self.assertRaisesRegex(EvoError, "déjà été traitée"):
            await self.generate()
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual((await self.budget.status())["image_calls"], 1)

    async def test_timeout_keeps_reserve_and_does_not_retry(self):
        self.transport.result = ImageProviderError("La génération n'a pas pu être confirmée")
        with self.assertRaises(ImageProviderError):
            await self.generate()
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual((await self.budget.status())["image_pending_nano"], self.settings.request_nano)
        self.assertIsNone(self.sessions.get(self.ctx.session_key))

    async def test_moderation_refusal_keeps_uncertain_reserve_without_automatic_retry(self):
        self.transport.result = ImageProviderError("Création refusée", rejected=True)
        with self.assertRaisesRegex(ImageProviderError, "refusée"):
            await self.generate()
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual((await self.budget.status())["image_pending_nano"], self.settings.request_nano)

    async def test_provider_error_with_known_usage_accounts_paid_request_without_retry(self):
        usage = image_usage({"usage": output_image().usage})
        self.transport.result = ImageProviderError("Image illisible", usage=usage)
        with self.assertRaisesRegex(ImageProviderError, "illisible"):
            await self.generate()
        self.assertEqual(len(self.transport.calls), 1)
        status = await self.budget.status()
        self.assertEqual(status["image_pending_nano"], 0)
        self.assertEqual(status["image_used_nano"], quote_image(100, 200, 800, model=self.settings.model))
        self.assertIsNone(self.sessions.get(self.ctx.session_key))

    async def test_provider_error_without_coherent_usage_preserves_full_reserve(self):
        raw_usage = output_image().usage
        raw_usage["total_tokens"] += 1
        usage = image_usage({"usage": raw_usage})
        self.assertEqual(usage, {})
        self.transport.result = ImageProviderError("Image illisible", usage=usage)
        with self.assertRaises(ImageProviderError):
            await self.generate()
        status = await self.budget.status()
        self.assertEqual(status["image_pending_nano"], self.settings.request_nano)
        self.assertEqual(len(self.transport.calls), 1)

    async def test_cancellation_after_submission_keeps_budget_reservation(self):
        self.transport.result = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.generate()
        self.assertEqual((await self.budget.status())["image_pending_nano"], self.settings.request_nano)

    async def test_image_with_missing_usage_is_returned_and_keeps_conservative_reserve(self):
        self.transport.result = output_image(usage={})
        result = await self.generate()
        self.assertTrue(result.pending_usage)
        self.assertEqual(result.image.data, self.transport.result.data)
        self.assertEqual((await self.budget.status())["image_pending_nano"], self.settings.request_nano)

    async def test_failed_discord_delivery_can_retrieve_cached_result_without_new_payment(self):
        initial = await self.generate()
        before = await self.budget.status()
        result = await self.generate("Renvoie l'image", trigger=2)
        self.assertTrue(result.reused)
        self.assertEqual(result.image.data, initial.image.data)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(await self.budget.status(), before)

    async def test_private_image_cannot_be_retrieved_from_public_conversation(self):
        self.ctx.ephemeral = True
        await self.generate()
        self.ctx.ephemeral = False
        with self.assertRaisesRegex(EvoError, "Aucune image"):
            await self.generate("Renvoie l'image", trigger=2, mode="retrieve")
        self.assertEqual(len(self.transport.calls), 1)

    async def test_member_and_channel_have_separate_image_contexts(self):
        await self.generate()
        for change in ("member", "channel"):
            with self.subTest(change=change):
                ctx = context(self.config, member_id=3 if change == "member" else 2)
                ctx.bot.ensure_evo_leadership = AsyncMock()
                if change == "channel":
                    ctx.config = replace(self.config, channel_ids=frozenset({10, 30}))
                    ctx.channel = ctx.guild.get_channel(30)
                with self.assertRaisesRegex(EvoError, "Aucune image"):
                    await self.service.handle(ctx, "Renvoie l'image", 2, mode="retrieve")
        self.assertEqual(len(self.transport.calls), 1)

    async def test_expired_image_token_cannot_trigger_paid_regeneration(self):
        result = await self.generate()
        self.now = self.config.session_seconds
        with self.assertRaisesRegex(EvoError, "expiré"):
            await self.generate("Refais cette image", trigger=2, token=result.session.token)
        self.assertEqual(len(self.transport.calls), 1)

    async def test_obsolete_image_buttons_cannot_edit_the_newer_generation(self):
        original = await self.generate()
        await self.generate("Ajoute un dragon", trigger=2)
        with self.assertRaisesRegex(EvoError, "changé"):
            await self.generate("Refais cette image", trigger=3, token=original.session.token)
        self.assertEqual(len(self.transport.calls), 2)

    async def test_forget_removes_public_private_and_uploaded_images_for_member_only(self):
        await self.generate()
        self.ctx.ephemeral = True
        await self.generate(trigger=2)
        other = context(self.config, member_id=3)
        self.sessions.save(other, (input_image(),), "", "1024x1024", "auto", pending=True)
        self.sessions.forget(self.ctx.guild.id, self.ctx.member.id)
        self.assertEqual(tuple(self.sessions.items), (other.session_key,))

    async def test_reply_context_requires_author_channel_and_delivered_message(self):
        result = await self.generate()
        message = NS(id=555, channel=NS(id=12345))
        self.sessions.remember(result.session, message)
        self.assertEqual(self.sessions.reply_context(2, 12345, 555), self.ctx.session_key)
        self.assertIsNone(self.sessions.reply_context(3, 12345, 555))
        self.assertIsNone(self.sessions.reply_context(2, 999, 555))
        self.assertIsNone(self.sessions.reply_context(2, 12345, 556))

    async def test_memory_limit_evicts_old_images_and_rejects_oversized_input(self):
        source = input_image()
        self.sessions.max_bytes = len(source.data)
        first = self.sessions.save(self.ctx, (source,), "", "1024x1024", "auto")
        other = context(self.config, member_id=3)
        self.sessions.save(other, (source,), "", "1024x1024", "auto")
        self.assertIsNone(self.sessions.get(first.key))
        self.assertIsNotNone(self.sessions.get(other.session_key))
        with self.assertRaisesRegex(EvoError, "mémoire"):
            self.sessions.save(self.ctx, (source, source), "", "1024x1024", "auto")

    async def test_quoted_image_must_belong_to_same_channel(self):
        origin = NS(channel=self.ctx.channel, guild=self.ctx.guild, author=self.ctx.member,
                    reference=NS(channel_id=30, message_id=555))
        with self.assertRaisesRegex(EvoError, "même salon"):
            await self.generate("Retouche cette image", origin=origin)
        await self.assert_no_spend()

    async def test_quoted_image_is_refetched_and_needs_history_permission(self):
        self.ctx.channel.history_allowed = False
        self.ctx.channel.fetch_message = AsyncMock(return_value=NS(attachments=[NS(id=1)]))
        origin = NS(channel=self.ctx.channel, guild=self.ctx.guild, author=self.ctx.member,
                    reference=NS(channel_id=self.ctx.channel.id, message_id=555))
        with self.assertRaisesRegex(EvoError, "historique"):
            await self.generate("Retouche cette image", origin=origin)
        self.ctx.channel.fetch_message.assert_not_awaited()
        await self.assert_no_spend()

    async def test_history_permission_revoked_during_message_fetch_prevents_download(self):
        async def fetch(identifier):
            self.ctx.channel.history_allowed = False
            return NS(attachments=[NS(id=1)])

        self.ctx.channel.fetch_message = AsyncMock(side_effect=fetch)
        origin = NS(channel=self.ctx.channel, guild=self.ctx.guild, author=self.ctx.member,
                    reference=NS(channel_id=self.ctx.channel.id, message_id=555))
        with patch("utils.evo_images.prepare_attachment", new=AsyncMock()) as prepare:
            with self.assertRaisesRegex(EvoError, "historique"):
                await self.generate("Ajoute un dragon", origin=origin)
        prepare.assert_not_awaited()
        await self.assert_no_spend()

    async def test_history_permission_revoked_during_image_download_prevents_paid_call(self):
        async def prepare(attachment):
            self.ctx.channel.history_allowed = False
            return input_image()

        self.ctx.channel.fetch_message = AsyncMock(return_value=NS(attachments=[NS(id=1)]))
        origin = NS(channel=self.ctx.channel, guild=self.ctx.guild, author=self.ctx.member,
                    reference=NS(channel_id=self.ctx.channel.id, message_id=555))
        with patch("utils.evo_images.prepare_attachment", new=AsyncMock(side_effect=prepare)):
            with self.assertRaisesRegex(EvoError, "historique"):
                await self.generate("Ajoute un dragon", origin=origin)
        await self.assert_no_spend()

    async def test_history_permission_revoked_after_http_blocks_delivery_and_cached_retrieval(self):
        async def revoke():
            self.ctx.channel.history_allowed = False

        self.ctx.channel.fetch_message = AsyncMock(return_value=NS(attachments=[NS(id=1)]))
        self.transport.callback = revoke
        origin = NS(channel=self.ctx.channel, guild=self.ctx.guild, author=self.ctx.member,
                    reference=NS(channel_id=self.ctx.channel.id, message_id=555))
        with patch("utils.evo_images.prepare_attachment", new=AsyncMock(return_value=input_image())):
            with self.assertRaisesRegex(EvoError, "historique"):
                await self.generate("Ajoute un dragon", origin=origin)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertTrue(self.sessions.get(self.ctx.session_key).requires_history)
        self.ctx.image_requires_history = False
        with self.assertRaisesRegex(EvoError, "historique"):
            await self.generate("Renvoie l'image", trigger=2)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual((await self.budget.status())["image_pending_nano"], 0)

    async def test_history_permission_revoked_blocks_cached_followup_edit(self):
        self.ctx.channel.fetch_message = AsyncMock(return_value=NS(attachments=[NS(id=1)]))
        origin = NS(channel=self.ctx.channel, guild=self.ctx.guild, author=self.ctx.member,
                    reference=NS(channel_id=self.ctx.channel.id, message_id=555))
        with patch("utils.evo_images.prepare_attachment", new=AsyncMock(return_value=input_image())):
            await self.generate("Ajoute un dragon", origin=origin)
        self.ctx.channel.history_allowed = False
        self.ctx.image_requires_history = False
        with self.assertRaisesRegex(EvoError, "historique"):
            await self.generate("Remplace le fond par un donjon", trigger=2)
        self.assertEqual(len(self.transport.calls), 1)

    async def test_quoted_images_are_combined_with_new_uploads_without_duplicates(self):
        attachments = [NS(id=1), NS(id=2)]
        self.ctx.channel.fetch_message = AsyncMock(return_value=NS(attachments=attachments))
        origin = NS(channel=self.ctx.channel, guild=self.ctx.guild, author=self.ctx.member,
                    reference=NS(channel_id=self.ctx.channel.id, message_id=555))
        with patch("utils.evo_images.prepare_attachment", new=AsyncMock(return_value=input_image())) as prepare:
            await self.generate("Combine ces images", origin=origin, attachments=(attachments[1], NS(id=3)))
        self.ctx.channel.fetch_message.assert_awaited_once_with(555)
        self.assertEqual([call.args[0].id for call in prepare.await_args_list], [1, 2, 3])
        self.assertEqual(len(self.transport.calls[0]["images"]), 3)
