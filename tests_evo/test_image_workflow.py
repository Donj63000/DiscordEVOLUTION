import os
from io import BytesIO
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import discord
from PIL import Image

from evo import EvoCog
from tests_evo.budget_helpers import create_budget
from tests_evo.helpers import config, context, function, response
from tests_evo.test_image_transport import Response, Session, generated, png
from tests_evo.test_images import ImageTransport, output_image
from tests_evo.test_reasoning_budget import CapturingTransport
from utils.evo_agent import EvoAgent, MeteredModel, Sessions
from utils.evo_image_config import ImageConfig
from utils.evo_image_transport import ImagesTransport
from utils.evo_image_ui import ImageActions, ImageEditModal
from utils.evo_images import ImageService


class ImageDiscordWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        enabled = patch.dict(os.environ, {"EVO_ENABLED": "1"}, clear=True)
        enabled.start()
        self.addCleanup(enabled.stop)
        self.settings = config(cooldown=0, daily_nano=2_000_000_000,
                               monthly_nano=5_000_000_000, user_daily_calls=100)
        self.ctx = context(self.settings)
        self.permissions = self.ctx.channel
        self.attach_files = True
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.id = self.ctx.channel.id
        self.channel.name = "general"
        self.channel.guild = self.ctx.guild
        self.channel.permissions_for.side_effect = self.permissions_for
        self.channel.fetch_message = AsyncMock(side_effect=self.fetch_message)
        self.ctx.guild.text_channels[0] = self.channel
        self.ctx.guild.get_channel_or_thread = self.ctx.guild.get_channel
        self.ctx.channel = self.channel
        self.bot = self.ctx.bot
        self.bot.user = self.ctx.guild.me
        self.bot.get_guild = lambda identifier: self.ctx.guild if identifier == self.ctx.guild.id else None
        self.bot.ensure_evo_leadership = AsyncMock()
        self.agent = NS(sessions=Sessions(self.settings), answer=AsyncMock(return_value="Voici les activités."),
                        model=NS(close=AsyncMock()))
        self.budget = await create_budget(self.settings)
        self.cog = EvoCog(self.bot)
        self.cog.config = self.settings
        self.cog.agent = self.agent
        self.cog.budget = self.budget
        self.transport = ImageTransport()
        self.service = ImageService(self.settings, self.budget, self.cog._image_sessions,
                                    settings=ImageConfig(), transport=self.transport)
        self.cog._images = self.service
        self.published = []
        self.messages = {}
        self.downloads = []
        self.attachments = {}
        self.sequence = 10_000
        self.fail_next_file = False
        self.views = []
        self.http_patch = patch("utils.evo_image_transport.aiohttp.ClientSession", side_effect=self.http_session)
        self.http_patch.start()
        self.addCleanup(self.http_patch.stop)

    async def asyncTearDown(self):
        for view in self.views:
            view.stop()
        await self.service.close()
        await self.budget.close()

    def permissions_for(self, subject):
        permissions = self.permissions.permissions_for(subject)
        permissions.attach_files = self.attach_files
        return permissions

    def http_session(self, **options):
        def get(url, **kwargs):
            self.downloads.append(url)
            if url not in self.attachments:
                raise AssertionError("Unexpected image download")
            return Response(body=self.attachments[url])
        return NS(get=get, close=AsyncMock())

    async def fetch_message(self, identifier):
        if identifier not in self.messages:
            raise discord.NotFound(NS(status=404, reason="Not found"), "Unknown message")
        return self.messages[identifier]

    def attachment(self, *, color="red", data=None):
        self.sequence += 1
        data = data if data is not None else png(color=color)
        url = f"https://cdn.discordapp.com/attachments/10/{self.sequence}/reference.png"
        self.attachments[url] = data
        return NS(id=self.sequence, url=url, size=len(data), filename="reference.png")

    async def deliver(self, content=None, *, target="reply", delivery_channel=None, **options):
        files = [options["file"]] if "file" in options else options.get("attachments", [])
        if files and self.fail_next_file:
            self.fail_next_file = False
            raise discord.HTTPException(NS(status=500, reason="Server error"), "Upload failed")
        delivered = []
        for file in files:
            data = file.fp.read()
            delivered.append((file.filename, data))
        self.sequence += 1
        response = NS(id=self.sequence, content=content, channel=delivery_channel or self.channel, author=self.bot.user,
                      attachments=[self.attachment(data=data) for _, data in delivered])
        self.messages[response.id] = response
        self.published.append(NS(message=response, content=content, target=target, options=options, files=delivered))
        if options.get("view"):
            self.views.append(options["view"])
        return response

    def message(self, identifier, content, *, attachments=(), reference=None, author=None):
        message = NS(id=identifier, guild=self.ctx.guild, channel=self.channel,
                     author=author or self.ctx.member, content=content, webhook_id=None,
                     attachments=list(attachments), reference=None)
        if reference is not None:
            message.reference = NS(message_id=reference, channel_id=self.channel.id)
        message.reply = AsyncMock(side_effect=self.deliver)
        self.messages[identifier] = message
        return message

    def interaction(self, identifier, *, author=None):
        async def original(**options):
            return await self.deliver(target="original", **options)
        async def followup(**options):
            return await self.deliver(target="followup", **options)
        return NS(id=identifier, guild=self.ctx.guild, guild_id=self.ctx.guild.id,
                  channel=self.channel, user=author or self.ctx.member,
                  response=NS(defer=AsyncMock(), send_message=AsyncMock(), send_modal=AsyncMock(),
                              is_done=Mock(return_value=False)),
                  edit_original_response=AsyncMock(side_effect=original),
                  followup=NS(send=AsyncMock(side_effect=followup)))

    def latest_image(self):
        return next(item for item in reversed(self.published) if item.files)

    async def test_named_generation_sends_one_real_file_and_deduplicates_gateway_event(self):
        request = self.message(10, "Evo, génère une image de notre guilde")
        await self.cog.on_message(request)
        await self.cog.on_message(request)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(sum(bool(item.files) for item in self.published), 1)
        image = self.latest_image()
        self.assertEqual(image.files[0][1], self.transport.result.data)
        self.assertIsInstance(image.options["view"], ImageActions)
        self.assertFalse(image.options["allowed_mentions"].everyone)
        self.agent.answer.assert_not_awaited()
        self.assertEqual((await self.budget.status())["image_calls"], 1)

    async def test_reply_to_original_photo_edits_that_photo(self):
        photo = self.attachment(color="red")
        original = self.message(20, "Photo de la guilde", attachments=(photo,))
        request = self.message(21, "Evo, remplace le fond de cette photo par un château", reference=original.id)
        await self.cog.on_message(request)
        self.channel.fetch_message.assert_awaited_once_with(original.id)
        self.assertEqual(self.downloads, [photo.url])
        self.assertEqual(len(self.transport.calls), 1)
        inputs = self.transport.calls[0]["images"]
        self.assertEqual(len(inputs), 1)
        with Image.open(BytesIO(inputs[0].data)) as image:
            self.assertEqual(image.getpixel((0, 0)), (255, 0, 0))
        self.assertIn("remplace le fond", self.transport.calls[0]["prompt"])
        self.assertEqual(len(self.latest_image().files), 1)

    async def test_reply_to_generated_image_preserves_the_reference_and_transparency(self):
        request = self.message(30, "Evo, crée un logo sur fond transparent")
        await self.cog.on_message(request)
        first = self.latest_image()
        original_bytes = first.files[0][1]
        self.transport.result = output_image(color="green")
        edit = self.message(31, "Ajoute Évolution en doré", reference=first.message.id)
        await self.cog.on_message(edit)
        self.assertEqual(len(self.transport.calls), 2)
        self.assertEqual(self.transport.calls[1]["images"][0].data, original_bytes)
        self.assertEqual(self.transport.calls[1]["background"], "transparent")
        self.assertEqual(self.latest_image().files[0][1], self.transport.result.data)
        self.assertNotEqual(first.files[0][1], self.latest_image().files[0][1])

    async def test_slash_private_montage_accepts_two_images_and_keeps_file_private(self):
        first, second = self.attachment(color="red"), self.attachment(color="green")
        interaction = self.interaction(40)
        await self.cog.evo.callback(self.cog, interaction, "Fais un montage de ces deux photos",
                                    prive=True, image1=first, image2=second)
        interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(len(self.transport.calls[0]["images"]), 2)
        self.assertEqual(self.downloads, [first.url, second.url])
        self.assertEqual(self.latest_image().target, "followup")
        self.assertTrue(self.latest_image().options["ephemeral"])
        self.assertIn((1, 10, 2, "private"), self.cog._image_sessions.items)
        self.assertNotIn((1, 10, 2), self.cog._image_sessions.items)
        self.agent.answer.assert_not_awaited()

    async def test_attachment_without_prompt_waits_and_reply_uses_the_uploaded_photo(self):
        photo = self.attachment()
        request = self.message(50, "Evo", attachments=(photo,))
        await self.cog.on_message(request)
        self.assertFalse(self.transport.calls)
        self.assertFalse(any(item.files for item in self.published))
        acknowledgement = self.published[-1].message
        self.assertIn("Images reçues", acknowledgement.content)
        edit = self.message(51, "Remplace le fond par un donjon", reference=acknowledgement.id)
        await self.cog.on_message(edit)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(len(self.transport.calls[0]["images"]), 1)
        self.assertEqual(self.downloads, [photo.url])
        self.assertTrue(self.latest_image().files)

    async def test_buttons_and_modal_reject_other_members_without_a_new_call(self):
        await self.cog.on_message(self.message(60, "Evo, crée une image de dragon"))
        view = self.latest_image().options["view"]
        other = self.interaction(61, author=self.ctx.guild.get_member(3))
        self.assertFalse(await view.interaction_check(other))
        self.assertTrue(other.response.send_message.await_args.kwargs["ephemeral"])
        modal = ImageEditModal(self.cog, view.key, view.token)
        modal.instruction._value = "Ajoute un logo"
        await modal.on_submit(other)
        modal.stop()
        other.response.defer.assert_not_awaited()
        self.assertEqual(len(self.transport.calls), 1)

    async def test_owner_edit_modal_creates_one_edit_and_old_controls_expire(self):
        await self.cog.on_message(self.message(70, "Evo, crée une image de dragon"))
        first = self.latest_image()
        view = first.options["view"]
        interaction = self.interaction(71)
        self.assertTrue(await view.interaction_check(interaction))
        edit_button = next(button for button in view.children if button.label == "Modifier")
        await edit_button.callback(interaction)
        modal = interaction.response.send_modal.await_args.args[0]
        modal.instruction._value = "Ajoute un casque au dragon"
        submit = self.interaction(72)
        await modal.on_submit(submit)
        modal.stop()
        self.assertEqual(len(self.transport.calls), 2)
        self.assertEqual(self.transport.calls[1]["images"][0].data, first.files[0][1])
        stale = self.interaction(73)
        self.assertFalse(await view.interaction_check(stale))
        self.assertEqual(len(self.transport.calls), 2)

    async def test_variation_button_uses_the_latest_image_once_per_interaction(self):
        await self.cog.on_message(self.message(80, "Evo, crée un logo"))
        first = self.latest_image()
        view = first.options["view"]
        interaction = self.interaction(81)
        self.assertTrue(await view.interaction_check(interaction))
        variation = next(button for button in view.children if button.label == "Nouvelle variante")
        await variation.callback(interaction)
        await variation.callback(interaction)
        self.assertEqual(len(self.transport.calls), 2)
        self.assertEqual(self.transport.calls[1]["images"][0].data, first.files[0][1])

    async def test_forget_clears_all_own_image_context_without_paid_call(self):
        await self.cog.on_message(self.message(90, "Evo, crée un logo"))
        view = self.latest_image().options["view"]
        forgotten = self.interaction(91)
        await self.cog.forget.callback(self.cog, forgotten)
        self.assertFalse(self.cog._image_sessions.items)
        self.assertFalse(self.cog._last_messages)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertFalse(await view.interaction_check(self.interaction(92)))
        self.agent.answer.assert_not_awaited()

    async def test_missing_attach_permission_prevents_provider_call_and_cost(self):
        self.attach_files = False
        request = self.message(100, "Evo, génère une image de guilde", attachments=(self.attachment(),))
        await self.cog.on_message(request)
        self.assertFalse(self.transport.calls)
        self.assertFalse(self.downloads)
        self.assertIn("Joindre des fichiers", self.published[-1].content)
        self.assertEqual((await self.budget.status())["image_calls"], 0)

    async def test_failed_publication_can_be_retrieved_without_regenerating(self):
        self.fail_next_file = True
        await self.cog.on_message(self.message(110, "Evo, génère une image de dragon"))
        self.assertEqual(len(self.transport.calls), 1)
        self.assertFalse(any(item.files for item in self.published))
        self.assertIn("renvoie la dernière image", self.published[-1].content)
        await self.cog.on_message(self.message(111, "Evo, renvoie la dernière image"))
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(self.latest_image().files[0][1], self.transport.result.data)
        self.assertIn("sans nouvelle génération", self.latest_image().content)
        self.assertEqual((await self.budget.status())["image_calls"], 1)

    async def test_text_question_keeps_existing_answer_path_without_image_call(self):
        await self.cog.on_message(self.message(120, "Evo, quelles activités sont prévues ?"))
        self.agent.answer.assert_awaited_once()
        self.assertEqual(self.agent.answer.await_args.args[1], "quelles activités sont prévues ?")
        self.assertFalse(self.transport.calls)
        self.assertEqual(len(self.published), 1)
        self.assertEqual(self.published[0].content, "Voici les activités.")
        self.assertFalse(self.published[0].files)


    async def test_real_transport_decodes_provider_png_and_delivers_it_to_discord(self):
        wire = Session(Response(payload=generated()))
        self.service.transport = ImagesTransport(self.settings.api_key, session=wire)
        interaction = self.interaction(130)
        await self.cog.evo.callback(self.cog, interaction, "Génère une image de dragon")
        self.assertEqual(len(wire.calls), 1)
        self.assertEqual(wire.calls[0][0:2], ("POST", "https://api.openai.com/v1/images/generations"))
        self.assertEqual(wire.calls[0][2]["json"]["model"], "gpt-image-2.6-flare")
        self.assertEqual(wire.calls[0][2]["json"]["n"], 1)
        with Image.open(BytesIO(self.latest_image().files[0][1])) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.size, (1024, 1024))
        self.assertEqual((await self.budget.status())["image_used_nano"], 3_691_500)
        self.agent.answer.assert_not_awaited()

    async def test_activity_poster_without_calendar_does_not_spend_image_budget(self):
        params = {"prompt": "Une affiche de guilde", "mode": "generation",
                  "format": "carre", "fond_transparent": False}
        model_transport = CapturingTransport([response([function("creer_image", params)])])
        self.cog.agent = EvoAgent(self.settings, MeteredModel(self.settings, self.budget, model_transport))
        question = "Crée une sortie donjon samedi à 20 h avec une affiche de guilde"

        await self.cog.evo.callback(self.cog, self.interaction(990), question, prive=False)

        offered = {tool["name"] for tool in model_transport.calls[0]["tools"]}
        self.assertIn("creer_image", offered)
        self.assertFalse(self.transport.calls)
        self.assertEqual((await self.budget.status())["image_calls"], 0)
        self.assertIn("indisponible", self.published[-1].content)

    async def test_model_selected_image_tool_returns_a_file_without_a_second_text_response(self):
        params = {"prompt": "Un visuel héroïque pour notre guilde", "mode": "generation",
                  "format": "carre", "fond_transparent": False}
        model_transport = CapturingTransport([response([function("creer_image", params)])])
        self.cog.agent = EvoAgent(self.settings, MeteredModel(self.settings, self.budget, model_transport))
        request = self.message(140, "Evo, un visuel héroïque pour notre guilde, s'il te plaît")
        await self.cog.on_message(request)
        self.assertEqual(len(model_transport.calls), 1)
        offered = {tool["name"] for tool in model_transport.calls[0]["tools"]}
        self.assertIn("creer_image", offered)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(self.latest_image().files[0][1], self.transport.result.data)
        self.assertEqual((await self.budget.status())["image_calls"], 1)
        self.assertFalse(any(item.content == "L'image a été créée et sera jointe à la réponse."
                             for item in self.published))

    async def test_model_image_and_admin_batch_is_rejected_without_image_or_admin_effect(self):
        params = {"prompt": "Un visuel héroïque pour notre guilde", "mode": "generation",
                  "format": "carre", "fond_transparent": False}
        admin = {"action": "creer", "role": "Raid", "valeur": ""}
        model_transport = CapturingTransport([
            response([function("creer_image", params), function("admin_role", admin, "admin")]),
        ])
        self.cog.agent = EvoAgent(self.settings, MeteredModel(self.settings, self.budget, model_transport))
        interaction = self.interaction(150)
        with patch("utils.evo_agent.prepare_proposal", new=AsyncMock()) as proposal:
            await self.cog.evo.callback(self.cog, interaction,
                                       "Un visuel héroïque pour notre guilde, s'il te plaît", prive=True)
        self.assertEqual(len(model_transport.calls), 1)
        proposal.assert_not_awaited()
        self.assertFalse(self.transport.calls)
        self.assertFalse(self.cog._proposals)
        self.assertIn("séparément", self.published[-1].content)
        self.assertFalse(any(item.files for item in self.published))
        self.assertEqual((await self.budget.status())["image_calls"], 0)

    async def test_staff_image_stays_in_the_originating_conversation_and_supports_reply_edits(self):
        role = NS(id=11, name="Staff", managed=False)
        self.ctx.guild.roles = [role]
        self.ctx.member.roles = [role]
        self.ctx.member.send = AsyncMock()
        original = self.message(160, "Evo, crée un logo de guilde")
        await self.cog.on_message(original)
        self.ctx.member.send.assert_not_awaited()
        first = self.latest_image()
        self.assertEqual(first.message.channel.id, self.channel.id)
        self.assertEqual(first.target, "reply")
        followup = self.message(161, "Ajoute le nom Évolution", reference=first.message.id)
        await self.cog.on_message(followup)
        self.assertEqual(len(self.transport.calls), 2)
        self.assertEqual(self.transport.calls[1]["images"][0].data, first.files[0][1])
        self.assertEqual(self.latest_image().target, "reply")
        self.assertIn((1, 10, 2), self.cog._image_sessions.items)
        self.assertNotIn((1, 10, 2, "private"), self.cog._image_sessions.items)
        other = self.message(162, "Ajoute mon nom", reference=self.latest_image().message.id,
                             author=self.ctx.guild.get_member(3))
        await self.cog.on_message(other)
        other.reply.assert_not_awaited()
        self.assertEqual(len(self.transport.calls), 2)
