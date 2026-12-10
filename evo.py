from __future__ import annotations

import asyncio
from collections import OrderedDict
from io import BytesIO
import logging
import re
import time

import discord
from discord import app_commands
from discord.ext import commands

from utils.command_policy import enabled_flag
from utils.evo_agent import EvoAgent, MeteredModel
from utils.evo_budget import Budget
from utils.evo_budget_store import ConsoleBudgetStore
from utils.evo_config import EvoConfig, EvoError, NANO
from utils.evo_messages import split_messages
from utils.evo_operations import Approval, check_sources, confirmation_choice, private_by_default
from utils.evo_routing import publication_target
from utils.evo_safety import ToolContext, clean, output_text
from utils.evo_exo import share_session, revoke_session, clear_member_shares, clear_shares
from utils.evo_images import ImageResult, ImageService, ImageSession, ImageSessions, ensure_image_access, image_intent
from utils.evo_image_ui import ImageActions

log = logging.getLogger(__name__)
NO_MENTIONS = discord.AllowedMentions.none()
MAX_ACTIVE_REQUESTS = 2
MAX_WAITING_REQUESTS = 2
REQUEST_WAIT_SECONDS = 120
MAX_REPLY_PARTS = 16


class EvoCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.config = None
        self.agent = None
        self.budget = None
        self._init_lock = asyncio.Lock()
        self._active = {}
        self._active_questions = {}
        self._waiting = {}
        self._slot_changed = asyncio.Event()
        self._cooldowns = {}
        self._cleanup_task = None
        self._closed = False
        self._init_retry_at = 0.0
        self._state_version = 0
        self._seen_triggers = OrderedDict()
        self._last_messages = OrderedDict()
        self._proposals = {}
        self._images = None
        self._image_sessions = ImageSessions()

    async def cog_load(self):
        self._cleanup_task = asyncio.create_task(self._cleanup(), name="evo-memory-expiry")

    async def _cleanup(self):
        try:
            while not self._closed:
                await asyncio.sleep(60)
                if self.agent:
                    self.agent.sessions.purge()
                before = time.monotonic() - 300
                self._cooldowns = {k: v for k, v in self._cooldowns.items() if v > before}
                self._purge_references()
                self._image_sessions.purge()
        except asyncio.CancelledError:
            pass

    def _configuration(self):
        if self._closed or not enabled_flag("EVO_ENABLED"):
            raise EvoError("Evo est désactivé par le Staff.")
        if self.config is None:
            self.config = EvoConfig.from_env(guilds=self.bot.guilds)
        return self.config

    def _context(self, guild, channel, member):
        config = self._configuration()
        if not isinstance(channel, (
            discord.TextChannel, discord.Thread, discord.VoiceChannel, discord.StageChannel,
        )) or guild is None:
            raise EvoError("Utilise Evo dans un salon de discussion du serveur.")
        if member is None:
            raise EvoError("Le membre n'est plus accessible sur le serveur.")
        ctx = ToolContext(self.bot, guild, channel, member, config)
        ctx.check()
        return ctx

    async def _ready(self):
        await self.bot.ensure_evo_leadership()
        version = self._state_version
        async with self._init_lock:
            if version != self._state_version:
                raise EvoError("Evo se réinitialise. Réessaie dans quelques instants.")
            if self.agent is not None:
                await self.budget.check_ready()
                if version != self._state_version:
                    raise EvoError("Evo se réinitialise. Réessaie dans quelques instants.")
                return self.agent
            config = self._configuration()
            if time.monotonic() < self._init_retry_at:
                raise EvoError("Le compteur de budget est indisponible. Evo reste arrêté par sécurité.")
            budget = self.budget
            if budget is None:
                budget = Budget(config, ConsoleBudgetStore(self.bot, config.guild_id))
                self.budget = budget
            try:
                await budget.open()
                if version != self._state_version:
                    raise EvoError("Evo se réinitialise. Réessaie dans quelques instants.")
            except BaseException:
                if version == self._state_version:
                    self._init_retry_at = time.monotonic() + 60
                budget.invalidate()
                raise
            self.agent = EvoAgent(config, MeteredModel(config, budget))
            log.debug("evo ready guild_id=%s", config.guild_id)
            return self.agent

    def _purge_references(self):
        now = time.monotonic()
        lifetime = self.config.session_seconds if self.config else 900
        for key, (_, updated) in list(self._last_messages.items()):
            if now - updated >= lifetime:
                self._last_messages.pop(key, None)

    async def _images_ready(self):
        await self._ready()
        if self._images is None:
            self._images = ImageService(self._configuration(), self.budget, self._image_sessions)
        return self._images

    def _interaction_sender(self, interaction, ctx):
        sent = False

        async def send(content, *, view=None, file=None):
            nonlocal sent
            options = {"view": view} if view is not None else {}
            if not sent:
                if file is not None:
                    options["attachments"] = [file]
                result = await interaction.edit_original_response(
                    content=content, allowed_mentions=NO_MENTIONS, **options,
                )
                sent = True
                return result
            if file is not None:
                options["file"] = file
            return await interaction.followup.send(
                content=content, allowed_mentions=NO_MENTIONS, suppress_embeds=True,
                ephemeral=ctx.ephemeral, wait=True, **options,
            )

        return send

    async def _publish_image(self, ctx, result, send):
        await self.bot.ensure_evo_leadership()
        await ensure_image_access(ctx, result.session)
        if not ctx.ephemeral and not getattr(ctx.channel.permissions_for(ctx.guild.me), "attach_files", False):
            raise EvoError("Le bot doit avoir la permission Joindre des fichiers dans ce salon.")
        content = ("Voici ton image." if not result.reused else "Voici la dernière image, sans nouvelle génération.")
        content += " Réponds pour la retoucher ou utilise les boutons."
        if result.pending_usage:
            content += " Le coût exact reste à confirmer et la réservation prévue reste comptée."
        view = ImageActions(self, result.session, timeout=ctx.config.session_seconds)
        file = discord.File(BytesIO(result.image.data), filename=result.image.filename)
        try:
            message = await send(content, view=view, file=file)
        finally:
            file.close()
        self._image_sessions.remember(result.session, message)
        self._remember_reply(ctx, message)

    async def image_followup(self, interaction, key, token, question):
        try:
            if interaction.user.id != key[2]:
                raise EvoError("Seul l'auteur de l'image peut utiliser ces boutons.")
            guild = self.bot.get_guild(key[0])
            channel = guild.get_channel_or_thread(key[1]) if guild else None
            member = guild.get_member(key[2]) if guild else None
            ctx = self._context(guild, channel, member)
            ctx.ephemeral = len(key) == 4
            entry = self._image_sessions.get(ctx.session_key)
            if ctx.session_key != key or entry is None or entry.token != token:
                raise EvoError("Cet échange d'images a expiré. Joins l'image de nouveau.")
        except EvoError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True, allowed_mentions=NO_MENTIONS)
            return
        await interaction.response.defer(thinking=True, ephemeral=ctx.ephemeral)
        await self._run(ctx, question, interaction.id, self._interaction_sender(interaction, ctx),
                        image_mode="edit", image_token=token)

    async def _private_image_reply(self, message):
        reference = getattr(message, "reference", None)
        if reference is None:
            return False
        key = self._image_sessions.reply_context(message.author.id, message.channel.id, reference.message_id)
        if key is None or len(key) != 4:
            return False
        try:
            guild = self.bot.get_guild(key[0])
            channel = guild.get_channel_or_thread(key[1]) if guild else None
            member = guild.get_member(key[2]) if guild else None
            ctx = self._context(guild, channel, member)
        except EvoError:
            await message.reply("L'accès à l'échange d'origine n'est plus disponible.",
                                mention_author=False, allowed_mentions=NO_MENTIONS)
            return True
        ctx.ephemeral = True
        ctx.origin_message = message

        async def send(content, *, view=None, file=None):
            options = {"view": view} if view is not None else {}
            if file is not None:
                options["file"] = file
            return await message.reply(content, mention_author=False, allowed_mentions=NO_MENTIONS, **options)

        async with message.channel.typing():
            await self._run(ctx, message.content, message.id, send,
                            attachments=tuple(message.attachments), prompt_if_empty=True)
        return True

    def _remember_reply(self, ctx, message, *, previous_parts=()):
        """Conserve les morceaux du dernier tour, sans rouvrir les tours précédents."""
        if message is None:
            return previous_parts
        key = (ctx.guild.id, ctx.channel.id, ctx.member.id)
        parts = (*previous_parts, message.id)[-MAX_REPLY_PARTS:]
        self._last_messages[key] = (parts, time.monotonic())
        self._last_messages.move_to_end(key)
        while len(self._last_messages) > ctx.config.max_sessions:
            self._last_messages.popitem(last=False)
        if self.agent:
            memory = self.agent.sessions.items.get(key)
            if memory is not None:
                memory.last_message_id = message.id
        return parts

    def _local_answer(self, question, prompt_if_empty):
        normalized = clean(question, 1200).strip().casefold().rstrip(" !?.")
        if not normalized and prompt_if_empty:
            return "Je suis là 🙂 Pose-moi ta question sur Dofus Rétro ou la guilde."
        return None

    def _cooldown_remaining(self, user_key, cooldown):
        """Une première demande n'a aucun délai ; l'horodatage zéro reste valide."""
        previous = self._cooldowns.get(user_key)
        return 0.0 if previous is None else max(0.0, cooldown + previous - time.monotonic())

    async def _admit_request(self, ctx, question, send, deepen, *, image_identity=()):
        """Je garde une seule question en attente par membre, pendant deux minutes au plus."""
        user_key = (ctx.guild.id, ctx.member.id)
        task = asyncio.current_task()
        signature = (ctx.channel.id, " ".join(question.casefold().split()), deepen, image_identity)
        waiting = self._waiting.get(user_key)
        if self._active_questions.get(user_key) == signature:
            await send("Je traite déjà cette même question dans ce salon 🙂")
            return False
        if waiting:
            content = ("Cette question est déjà en attente ; je te répondrai ici."
                       if waiting[1] == signature else
                       "Tu as déjà une question en attente. Attends sa réponse avant d'en ajouter une autre 🙂")
            log.debug("evo queue refused member_id=%s reason=already_waiting", ctx.member.id)
            await send(content)
            return False
        if user_key not in self._active:
            if len(self._active) >= MAX_ACTIVE_REQUESTS:
                await send("Je réponds déjà à deux camarades. Réessaie après leurs réponses 🙂")
                return False
            if self._cooldown_remaining(user_key, ctx.config.cooldown) > 0:
                await send("Laisse quelques secondes entre deux questions pour partager le budget.")
                return False
        else:
            if len(self._waiting) >= MAX_WAITING_REQUESTS:
                log.debug("evo queue refused member_id=%s reason=full", ctx.member.id)
                await send("La courte file d'attente est pleine. Réessaie après ma réponse 🙂")
                return False
            version = self._state_version
            self._waiting[user_key] = (task, signature)
            log.debug("evo request queued member_id=%s channel_id=%s", ctx.member.id, ctx.channel.id)
            try:
                async with asyncio.timeout(REQUEST_WAIT_SECONDS):
                    await send(
                        "Ta question est en attente. Je la traiterai ici après ma réponse en cours "
                        "et le délai entre questions. L'attente est limitée à deux minutes. "
                        "/evo-oublier annule aussi cette attente."
                    )
                    while True:
                        self._slot_changed.clear()
                        if version != self._state_version:
                            raise EvoError("Evo s'est réinitialisé : ta question en attente est annulée.")
                        remaining_cooldown = self._cooldown_remaining(user_key, ctx.config.cooldown)
                        available = user_key not in self._active and len(self._active) < MAX_ACTIVE_REQUESTS
                        if available and remaining_cooldown <= 0:
                            break
                        if available:
                            try:
                                async with asyncio.timeout(remaining_cooldown):
                                    await self._slot_changed.wait()
                            except TimeoutError:
                                pass
                        else:
                            await self._slot_changed.wait()
            except TimeoutError:
                log.debug("evo queue expired member_id=%s", ctx.member.id)
                await send("L'attente a dépassé deux minutes. Ta question n'a pas été lancée ; tu peux la renvoyer.")
                return False
            except asyncio.CancelledError:
                log.debug("evo queue cancelled member_id=%s", ctx.member.id)
                try:
                    async with asyncio.timeout(5):
                        await send("Ta question en attente a été annulée.")
                except Exception as exc:
                    log.debug("evo queue cancellation notice failed type=%s", type(exc).__name__)
                raise
            finally:
                if self._waiting.get(user_key, (None,))[0] is task:
                    self._waiting.pop(user_key, None)
            self._configuration()
            log.debug("evo queued request starting member_id=%s channel_id=%s", ctx.member.id, ctx.channel.id)
        self._active[user_key] = task
        self._active_questions[user_key] = signature
        self._cooldowns[user_key] = time.monotonic()
        return True

    async def _run(self, ctx, question, trigger_id, send, *, prompt_if_empty=False, deepen=False,
                   attachments=(), image_mode=None, image_token=None):
        """Je conserve les demandes et leurs salons sans dépasser les limites communes."""
        if trigger_id in self._seen_triggers:
            log.debug("evo duplicate trigger_id=%s", trigger_id)
            return
        self._seen_triggers[trigger_id] = None
        while len(self._seen_triggers) > 2048:
            self._seen_triggers.popitem(last=False)
        user_key = (ctx.guild.id, ctx.member.id)
        origin = ctx.origin_message
        publication = publication_target(question) is not None
        previous_image = self._image_sessions.get(ctx.session_key)
        intent = image_mode or (None if publication else image_intent(
            question, has_inputs=bool(attachments) or getattr(origin, "reference", None) is not None,
            has_previous=previous_image is not None,
        ))
        image_request = not publication and bool(intent or attachments)
        maximum = 6000 if publication else 4000 if image_request else 1200
        if len(question) > maximum or (not question.strip() and not prompt_if_empty and not attachments):
            await send(f"Écris une demande de 1 à {maximum:,} caractères.".replace(",", " "))
            return
        task = asyncio.current_task()
        try:
            image_identity = (tuple(getattr(item, "id", None) for item in attachments), image_token) if image_request else ()
            if not await self._admit_request(ctx, question, send, deepen, image_identity=image_identity):
                return
            previous = self._proposals.get(user_key)
            if previous is not None:
                previous.discard()
            async with asyncio.timeout(420):
                await ctx.ensure_access()
                if image_request:
                    images = await self._images_ready()
                    if not ctx.ephemeral and not getattr(ctx.channel.permissions_for(ctx.guild.me), "attach_files", False):
                        raise EvoError("Le bot doit avoir la permission Joindre des fichiers dans ce salon.")
                    if intent not in (None, "retrieve"):
                        await send("Je prépare ton image. Cela peut prendre quelques minutes.")
                    result = await images.handle(ctx, question, trigger_id, attachments=attachments,
                                                 origin=origin, mode=intent, token=image_token)
                    if isinstance(result, ImageResult):
                        ctx.image_result = result
                        await self._publish_image(ctx, result, send)
                        return
                    if isinstance(result, ImageSession):
                        message = await send("Images reçues. Décris le montage ou la retouche souhaitée "
                                             "en répondant à ce message. Elles seront transmises à OpenAI "
                                             "pour cette retouche et conservées temporairement en mémoire.")
                        self._image_sessions.remember(result, message)
                        self._remember_reply(ctx, message)
                        return
                answer = self._local_answer(question, prompt_if_empty)
                if answer is not None:
                    log.debug("evo local reply trigger_id=%s", trigger_id)
                else:
                    agent = await self._ready()

                    async def image_handler(*, prompt, mode, format, fond_transparent):
                        images = await self._images_ready()
                        if not ctx.ephemeral and not getattr(ctx.channel.permissions_for(ctx.guild.me), "attach_files", False):
                            raise EvoError("Le bot doit avoir la permission Joindre des fichiers dans ce salon.")
                        await send("Je prépare ton image. Cela peut prendre quelques minutes.")
                        result = await images.handle(
                            ctx, prompt, trigger_id, attachments=attachments, origin=origin,
                            mode="edit" if mode == "retouche" else "generate",
                            size=format, transparent=fond_transparent,
                        )
                        if not isinstance(result, ImageResult):
                            raise EvoError("Joins une image et précise la retouche souhaitée.")
                        ctx.image_result = result
                        return "L'image a été créée et sera jointe à la réponse."

                    ctx.image_handler = image_handler
                    options = {"deepen": True} if deepen else {}
                    answer = await agent.answer(ctx, question, trigger_id, **options)
                await self.bot.ensure_evo_leadership()
                await ctx.ensure_access()
                if ctx.before_publish:
                    ctx.before_publish()
                check_sources(ctx)
                if ctx.image_result is not None:
                    await self._publish_image(ctx, ctx.image_result, send)
                    return
                if ctx.proposal is not None:
                    if len(self._proposals) >= 32:
                        raise EvoError("Trop de demandes attendent une confirmation. Réessaie dans deux minutes.")
                    body = getattr(ctx.proposal, "body", "")
                    if body and not ctx.ephemeral and not getattr(ctx.channel.permissions_for(ctx.guild.me), "attach_files", False):
                        raise EvoError("Le bot doit pouvoir joindre des fichiers pour afficher le texte intégral à confirmer.")
                    view = Approval(self, ctx)
                    self._proposals[user_key] = view
                    buffer = BytesIO(body.encode("utf-8")) if body else None
                    file = discord.File(buffer, filename="annonce-a-publier.txt") if buffer is not None else None
                    try:
                        options = {"view": view}
                        if file is not None:
                            options["file"] = file
                        view.message = await send(ctx.proposal.preview, **options)
                        if not ctx.ephemeral:
                            self._remember_reply(ctx, view.message)
                    except BaseException:
                        view.discard()
                        raise
                    finally:
                        if file is not None:
                            file.close()
                            buffer.close()
                    return
                reply_parts = ()
                for part in split_messages(output_text(
                    answer, ctx.sources | ctx.text_links, ctx.config.response_chars,
                )):
                    await self.bot.ensure_evo_leadership()
                    await ctx.ensure_access()
                    if ctx.before_publish:
                        ctx.before_publish()
                    check_sources(ctx)
                    message = await send(part)
                    if not ctx.ephemeral:
                        reply_parts = self._remember_reply(ctx, message, previous_parts=reply_parts)
        except EvoError as exc:
            if ctx.image_result is not None:
                await send("L'image a été créée mais sa publication n'a pas abouti. "
                           "Demande « renvoie la dernière image » pour la récupérer sans nouvelle génération.")
            elif ctx.action_receipt and ctx.action_receipt.get("action_effectuee"):
                await send("Ton action a été enregistrée. Son détail n'est plus partagé ici ; ne relance pas l'action.")
            else:
                await send(output_text(str(exc), set()))
        except TimeoutError:
            if ctx.action_receipt and ctx.action_receipt.get("action_effectuee"):
                await send("Ton action a été enregistrée. La rédaction a expiré ; ne relance pas l'action.")
            else:
                await send("La réponse a pris trop de temps. J'ai arrêté les appels, sans relance automatique.")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("evo request failed type=%s", type(exc).__name__)
            if ctx.image_result is not None:
                await send("L'image a été créée mais n'a pas pu être publiée. "
                           "Demande « renvoie la dernière image » sans relancer la génération.")
            elif ctx.action_receipt and ctx.action_receipt.get("action_effectuee"):
                await send("Ton action a été enregistrée, mais sa réponse n'a pas pu être publiée complètement.")
            else:
                await send("Je n'ai pas pu terminer cette recherche. Aucun appel supplémentaire n'est lancé.")
        finally:
            if self._active.get(user_key) is task:
                self._active.pop(user_key, None)
                self._active_questions.pop(user_key, None)
                self._slot_changed.set()

    @app_commands.command(name="evo", description="Discute avec Evo, crée ou retouche une image, ou confie-lui une tâche.")
    @app_commands.describe(question="Ta question dans ce salon, en langage naturel.",
                           approfondir="Autorise un spécialiste supplémentaire dans le même budget.",
                           prive="Visible uniquement par toi si activé. Par défaut, Evo répond dans ce salon.",
                           image1="Première photo à modifier ou à intégrer au montage.",
                           image2="Deuxième référence pour le montage.", image3="Troisième référence.",
                           image4="Quatrième référence.")
    @app_commands.guild_only()
    async def evo(self, interaction: discord.Interaction, question: str = "", approfondir: bool = False,
                  prive: bool | None = None, image1: discord.Attachment | None = None,
                  image2: discord.Attachment | None = None, image3: discord.Attachment | None = None,
                  image4: discord.Attachment | None = None):
        try:
            ctx = self._context(interaction.guild, interaction.channel, interaction.user)
        except EvoError as exc:
            await interaction.response.send_message(
                output_text(str(exc), set()), allowed_mentions=NO_MENTIONS,
            )
            return
        decision = confirmation_choice(question)
        if decision is not None:
            pending = self._proposals.get((ctx.guild.id, ctx.member.id))
            if not pending or not await pending.slash_decision(interaction, decision):
                await interaction.response.send_message("Aucune proposition active dans ce salon.",
                                                        ephemeral=True, allowed_mentions=NO_MENTIONS)
            return
        ctx.ephemeral = private_by_default(ctx, question) if prive is None else prive
        if ctx.ephemeral:
            await interaction.response.defer(thinking=True, ephemeral=True)
        else:
            await interaction.response.defer(thinking=True)

        images = tuple(item for item in (image1, image2, image3, image4) if item is not None)
        options = {"attachments": images} if images else {}
        await self._run(ctx, question, interaction.id, self._interaction_sender(interaction, ctx),
                        deepen=approfondir, **options)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if (self._closed or not enabled_flag("EVO_ENABLED")
                or message.author.bot or message.webhook_id or self.bot.user is None
                or not message.content and not getattr(message, "attachments", ())):
            return
        if message.guild is None:
            if await self._private_image_reply(message):
                return
            choice = confirmation_choice(message.content)
            if choice is not None and message.reference:
                for proposal in tuple(self._proposals.values()):
                    if await proposal.text_decision(message, choice):
                        break
            return
        mention = re.compile(rf"<@!?{self.bot.user.id}>")
        mentioned = mention.search(message.content) is not None
        address = re.compile(r"^\s*[ée]vo(?:\s*[,!:?]\s*|\s+|$)", re.I)
        named = address.match(message.content) is not None
        question = address.sub("", mention.sub("", message.content).strip(), count=1).strip()
        pending = self._proposals.get((message.guild.id, message.author.id))
        decision = confirmation_choice(question)
        dedicated = self.config is not None and message.channel.id in self.config.chat_channels
        if pending and decision is not None and (mentioned or named or dedicated or message.reference):
            if await pending.text_decision(message, decision, addressed=mentioned or named or dedicated):
                return
        self._purge_references()
        key = (message.guild.id, message.channel.id, message.author.id)
        previous = self._last_messages.get(key)
        replied = (
            previous is not None and message.reference is not None
            and message.reference.message_id in previous[0]
        )
        try:
            config = self._configuration()
            dedicated = message.channel.id in config.chat_channels
            if not (mentioned or named or replied or dedicated):
                return
            if dedicated and not (mentioned or named or replied) and message.content.startswith(("!", "/")):
                return
            ctx = self._context(message.guild, message.channel, message.author)
        except EvoError:
            return
        if decision is not None:
            if mentioned or named or replied:
                await message.reply("Aucune proposition à confirmer ici.", mention_author=False,
                                    allowed_mentions=NO_MENTIONS)
            return
        ctx.origin_message = message
        ctx.ephemeral = False
        log.debug("evo message trigger_id=%s mentioned=%s replied=%s",
                  message.id, mentioned, replied)

        async def send(content, *, view=None, file=None):
            options = {"view": view} if view is not None else {}
            if file is not None:
                options["file"] = file
            return await message.reply(content, mention_author=False, allowed_mentions=NO_MENTIONS,
                                       suppress_embeds=True, **options)

        async with message.channel.typing():
            try:
                images = tuple(getattr(message, "attachments", ()))
                options = {"attachments": images} if images else {}
                await self._run(ctx, question, message.id, send, prompt_if_empty=mentioned or named, **options)
            except (EvoError, discord.HTTPException) as exc:
                log.warning("evo conversation delivery failed trigger_id=%s channel_id=%s type=%s",
                            message.id, message.channel.id, type(exc).__name__)

    @app_commands.command(name="evo-exo", description="Partage ou révoque l'état courant de ton atelier dans ce salon.")
    @app_commands.describe(partager="Autorise Evo à utiliser l'état courant de ton atelier dans ce salon.")
    @app_commands.guild_only()
    async def exo_share(self, interaction: discord.Interaction, partager: bool):
        await interaction.response.defer(ephemeral=True)
        try:
            ctx = self._context(interaction.guild, interaction.channel, interaction.user)
            await self.bot.ensure_evo_leadership()
            await ctx.ensure_access()
            if partager:
                await share_session(ctx)
                content = (
                    "L'état courant de ton atelier est partagé avec Evo dans ce salon pour 15 minutes "
                    "au maximum. Une modification privée demande un nouveau partage. "
                    "/evo-exo partager:false révoque cet accès."
                )
            else:
                await revoke_session(ctx)
                content = "Le partage de ton atelier avec Evo est révoqué dans ce salon."
            if self.agent:
                self.agent.sessions.forget(ctx.guild.id, ctx.member.id)
            log.debug("evo exo sharing guild_id=%s member_id=%s enabled=%s",
                      ctx.guild.id, ctx.member.id, partager)
        except EvoError as exc:
            content = str(exc)
        await interaction.edit_original_response(content=output_text(content, set()), allowed_mentions=NO_MENTIONS)

    @app_commands.command(name="evo-oublier", description="Efface ton contexte Evo du bot, sans appel IA.")
    @app_commands.guild_only()
    async def forget(self, interaction: discord.Interaction):
        if interaction.guild is None:
            return
        await interaction.response.defer(ephemeral=True)
        user_key = (interaction.guild.id, interaction.user.id)
        proposal = self._proposals.get(user_key)
        if proposal:
            proposal.discard()
        waiting = self._waiting.get(user_key, (None,))[0]
        tasks = {waiting, self._active.get(user_key)} - {None, asyncio.current_task()}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.agent:
            self.agent.sessions.forget(interaction.guild.id, interaction.user.id)
        self._image_sessions.forget(interaction.guild.id, interaction.user.id)
        clear_member_shares(self.bot, interaction.guild.id, interaction.user.id)
        for key in list(self._last_messages):
            if key[0] == interaction.guild.id and key[2] == interaction.user.id:
                self._last_messages.pop(key, None)
        await interaction.edit_original_response(
            content="C'est oublié côté bot. Les messages déjà publiés sur Discord ne sont pas supprimés. "
            "Une requête déjà envoyée au fournisseur n'est pas annulable et sa réservation reste comptée.",
            allowed_mentions=NO_MENTIONS,
        )

    @app_commands.command(name="evo-budget", description="Staff : consulte le compteur et l'état d'Evo, sans génération IA.")
    @app_commands.describe(initialiser="Crée le premier compteur dans #console, sans réinitialiser un compteur existant.")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.guild_only()
    async def budget_status(self, interaction: discord.Interaction, initialiser: bool = False):
        if not getattr(getattr(interaction.user, "guild_permissions", None), "manage_guild", False):
            await interaction.response.send_message("Réservé au Staff autorisé à gérer le serveur.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            config = self._configuration()
            if interaction.guild_id != config.guild_id:
                raise EvoError("Ce n'est pas le serveur configuré pour Evo.")
            if initialiser:
                await self.bot.ensure_evo_leadership()
                async with self._init_lock:
                    if self.budget is None:
                        self.budget = Budget(
                            config, ConsoleBudgetStore(self.bot, config.guild_id),
                        )
                    await self.budget.initialize()
                    self._init_retry_at = 0.0
                await interaction.edit_original_response(
                    content="Le compteur Evo est initialisé dans #console. Aucun appel IA effectué.",
                    allowed_mentions=NO_MENTIONS,
                )
                log.debug("evo budget initialized guild_id=%s", config.guild_id)
                return
            await self._ready()
            data = await self.budget.status()
            wiki = self.bot.get_cog("DofusWikiCog")
            xixou = bool(wiki and wiki.enrichment_client and wiki.enrichment_client.enabled)
            web_normal = config.web_search_unavailable_reason()
            web_deep = config.web_search_unavailable_reason(call_limit=config.deep_max_calls)
            content = (
                f"Evo · {config.model} · raisonnement {config.reasoning_effort}\n"
                f"Plafond par demande · {config.request_nano/NANO:.4f} USD\n"
                f"Mois UTC {data['month']} : {data['used_nano']/NANO:.4f} / "
                f"{config.monthly_nano/NANO:.2f} USD réservés/comptés\n"
                f"Jour UTC : {data['day_nano']/NANO:.4f} / {config.daily_nano/NANO:.2f} USD\n"
                f"Appels réservés : {data['calls']} · Réservations non réglées : "
                f"{data['pending_nano']/NANO:.4f} USD\n"
                f"Tokens confirmés : {data['input_tokens']} entrée / {data['output_tokens']} sortie\n"
                f"Générations : {config.max_calls} normales / {config.deep_max_calls} approfondies ; "
                f"réponse limitée à {config.max_output} tokens\n"
                f"Blocage anomalie : {'oui' if data['blocked'] else 'non'} · "
                f"Enrichissement Xixou : {'activé' if xixou else 'absent'}\n"
                f"Web normal : {web_normal or 'configurée, sous réserve du budget disponible'}\n"
                f"Web approfondi : {web_deep or 'configurée, sous réserve du budget disponible'}\n"
                f"Taille réponse : {config.response_chars} unités UTF-16\n"
                f"Images dans ce mois : {data.get('image_calls', 0)} appels · "
                f"{data.get('image_used_nano', 0)/NANO:.4f} USD inclus dans le total\n"
                "Compteur prudent (marge de 15 %), pas facture réelle ni montant en euros. "
                "Il couvre /evo et les échanges avec Evo. "
                "Aucun compteur ne peut être remis à zéro via Discord."
            )
        except EvoError as exc:
            content = str(exc)
        except Exception as exc:
            log.warning("evo status failed type=%s", type(exc).__name__)
            content = "État indisponible. Les appels payants restent soumis au compteur durable."
        await interaction.edit_original_response(content=output_text(content, set()), allowed_mentions=NO_MENTIONS)

    async def suspend(self):
        """J'arrête les demandes avant de relire le registre avec le prochain leader."""
        self._state_version += 1
        self._init_retry_at = 0.0
        agent, self.agent = self.agent, None
        budget = self.budget
        if budget:
            budget.invalidate()
        self._last_messages.clear()
        self._image_sessions.clear()
        for proposal in tuple(self._proposals.values()):
            proposal.discard()
        clear_shares(self.bot)
        current = asyncio.current_task()
        tasks = list((set(self._active.values()) | {item[0] for item in self._waiting.values()}) - {current})
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        images, self._images = self._images, None
        if images:
            await images.close()
        if agent:
            agent.sessions.clear()
            try:
                await agent.model.close()
            except Exception as exc:
                log.debug("evo transport close failed type=%s", type(exc).__name__)
        log.debug("evo suspended active_cancelled=%s", len(tasks))

    async def cog_unload(self):
        self._closed = True
        if self._cleanup_task:
            self._cleanup_task.cancel()
            await asyncio.gather(self._cleanup_task, return_exceptions=True)
        await self.suspend()
        if self.budget:
            await self.budget.close()
            self.budget = None
        self._cooldowns.clear()
        self._seen_triggers.clear()


async def setup(bot):
    if enabled_flag("EVO_ENABLED"):
        await bot.add_cog(EvoCog(bot))
