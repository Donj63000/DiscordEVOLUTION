#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import logging
import asyncio
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from uuid import uuid4

import discord
from discord.ext import commands
from utils.slash_support import delete_invocation_message, notify_private_workflow

from utils.channel_resolver import resolve_text_channel
from utils.console_json_store import ConsoleJSONSnapshotStore
from utils.ticket_text import (
    TICKET_FIELD_MAX_CHARS,
    format_ticket_body,
)

log = logging.getLogger("ticket")

TICKET_CHANNEL_FALLBACK = os.getenv("TICKET_CHANNEL_NAME") or "🎫 ticket 🎫"
DM_TIMEOUT_SECONDS = float(os.getenv("TICKET_DM_TIMEOUT", "300"))


class TicketError(Exception):
    """Je transmets au Staff une erreur courte du suivi de ticket."""


@dataclass(frozen=True)
class Ticket:
    id: str
    owner_id: int
    channel_id: int
    opened_at: str
    message_id: int | None = None
    staff_id: int | None = None
    staff_name: str = ""

    @property
    def marker(self):
        return f"Ticket {self.id}"


def _upsert_field(embed: discord.Embed, *, name: str, value: str, inline: bool = True) -> None:
    """Update (or insert) a field while preserving order."""
    target = name.lower()
    for index, field in enumerate(embed.fields):
        if field.name.lower() == target:
            embed.set_field_at(index, name=name, value=value, inline=inline)
            return
    embed.add_field(name=name, value=value, inline=inline)


class TicketView(discord.ui.View):
    def __init__(self, cog, ticket: Ticket):
        super().__init__(timeout=None)
        self.cog = cog
        self.ticket = ticket
        self.collecting = False
        self.take_ticket.disabled = ticket.staff_id is not None

    async def interaction_check(self, interaction):
        if self.ticket.message_id and interaction.message and interaction.message.id == self.ticket.message_id:
            return True
        await interaction.response.send_message("Le ticket est en cours de restauration.", ephemeral=True)
        return False

    async def on_error(self, interaction, error, item):
        log.warning("Action ticket interrompue id=%s", self.ticket.id, exc_info=error)
        text = str(error) if isinstance(error, TicketError) else "Échec de l’action. Vérifie le ticket avant de réessayer."
        await interaction.followup.send(text, ephemeral=True)

    @discord.ui.button(label="Prendre en charge ✅", style=discord.ButtonStyle.primary, custom_id="ticket:take")
    async def take_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        if not interaction.guild:
            return await interaction.followup.send("❌ Cette action ne peut pas être réalisée en DM.", ephemeral=True)
        staff_role = discord.utils.get(interaction.guild.roles, name=self.cog.staff_role_name)
        if staff_role is None or staff_role not in interaction.user.roles:
            return await interaction.followup.send("❌ Vous ne disposez pas des autorisations requises (rôle 'Staff') pour prendre en charge ce ticket.", ephemeral=True)
        if self.ticket.staff_id is not None:
            return await interaction.followup.send("⚠️ Ce ticket est déjà en cours de traitement par un autre membre du staff.", ephemeral=True)

        message = interaction.message
        if not message or not message.embeds:
            return await interaction.followup.send("⚠️ Impossible de mettre à jour ce ticket car l'embed original est introuvable.", ephemeral=True)

        updated = replace(self.ticket, staff_id=interaction.user.id, staff_name=interaction.user.display_name)
        await self.cog.transition(interaction.guild, self.ticket, updated)
        self.ticket = updated
        embed = message.embeds[0].copy()
        _upsert_field(embed, name="Statut", value="En cours 🔄", inline=True)
        _upsert_field(embed, name="Pris en charge par", value=interaction.user.display_name, inline=False)
        embed.color = discord.Color.gold()
        button.disabled = True
        await interaction.message.edit(embed=embed, view=self)
        await interaction.followup.send("Le ticket a été pris en charge avec succès. 🛠️", ephemeral=True)

    @discord.ui.button(label="Résolu ✅", style=discord.ButtonStyle.success, custom_id="ticket:resolve")
    async def mark_resolved(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        if not interaction.guild:
            return await interaction.followup.send("❌ Cette action ne peut pas être réalisée en DM.", ephemeral=True)
        staff_role = discord.utils.get(interaction.guild.roles, name=self.cog.staff_role_name)
        if staff_role is None or staff_role not in interaction.user.roles:
            return await interaction.followup.send("❌ Vous n'êtes pas autorisé à modifier le statut de ce ticket (rôle 'Staff' requis).", ephemeral=True)
        if self.ticket.staff_id is None:
            return await interaction.followup.send("⚠️ Veuillez d'abord prendre en charge le ticket avant de le marquer comme résolu.", ephemeral=True)
        message = interaction.message
        if not message or not message.embeds:
            return await interaction.followup.send("⚠️ Impossible de mettre à jour ce ticket car l'embed original est introuvable.", ephemeral=True)
        if self.collecting:
            await interaction.followup.send("Une résolution est déjà en cours.", ephemeral=True)
            return
        self.collecting = True
        try:
            await interaction.followup.send(
                "Écris la réponse au joueur, ou `annuler` pour clôturer sans réponse personnalisée.",
                ephemeral=True,
            )
            reply = ""
            try:
                followup = await interaction.client.wait_for(
                    "message", timeout=180,
                    check=lambda m: m.author == interaction.user and m.channel == interaction.channel,
                )
                reply = (followup.content or "").strip()
            except asyncio.TimeoutError:
                pass
            await self.cog.transition(interaction.guild, self.ticket, None)
            self.stop()
        finally:
            self.collecting = False
        embed = message.embeds[0].copy()
        _upsert_field(embed, name="Statut", value="Résolu ✅", inline=True)
        embed.color = discord.Color.green()
        for child in self.children:
            child.disabled = True
        try:
            await message.edit(embed=embed, view=self)
        except discord.HTTPException:
            log.warning("Affichage du ticket résolu indisponible id=%s", self.ticket.id)
        note = ""
        try:
            author = self.cog.bot.get_user(self.ticket.owner_id) or await self.cog.bot.fetch_user(self.ticket.owner_id)
            base_msg = f"Votre ticket a été résolu par le staff : **{self.ticket.staff_name}**.\nNous vous remercions pour votre patience."
            if reply and reply.casefold() != "annuler":
                base_msg += f"\n\nRéponse du staff :\n{reply}"
            await author.send(base_msg)
        except (discord.HTTPException, OSError):
            note = " Le message privé n'a pas pu être livré."
        await interaction.followup.send(f"Le ticket de <@{self.ticket.owner_id}> est résolu. ✅{note}", ephemeral=True)


class UnregisteredTicketView(discord.ui.View):
    """Je laisse les anciens tickets sans identité vérifiable au traitement manuel du Staff."""

    def __init__(self):
        super().__init__(timeout=None)
        for action in ("take", "resolve"):
            button = discord.ui.Button(custom_id=f"ticket:{action}")
            button.callback = self.manual
            self.add_item(button)

    async def manual(self, interaction):
        await interaction.response.send_message(
            "Ce ticket n’est pas enregistré comme actif. Si la demande est encore ouverte, "
            "le Staff doit vérifier manuellement son propriétaire et son état.", ephemeral=True,
        )


class TicketCog(commands.Cog):
    def __init__(self, bot: commands.Bot, staff_role_name: str = "Staff"):
        self.bot = bot
        self.staff_role_name = staff_role_name
        self.store = ConsoleJSONSnapshotStore(bot, marker="===BOTTICKETS===", filename="tickets_data.json",
                                              pin_messages=True)
        self.tickets: dict[int, dict[int, Ticket]] = {}
        self.snapshot_ids = {}
        self.lock = asyncio.Lock()
        self.pending = set()
        self.views = {}
        self.fallback = UnregisteredTicketView()

    async def cog_load(self):
        self.bot.add_view(self.fallback)
        if self.bot.is_ready():
            await self.on_ready()

    def cog_unload(self):
        self.fallback.stop()
        for view in self.views.values():
            view.stop()

    def _console(self, guild):
        channel = resolve_text_channel(guild, id_env="CHANNEL_CONSOLE_ID", name_env="CHANNEL_CONSOLE",
                                       default_name="console")
        if channel is None:
            raise TicketError("Le stockage des tickets dans #console est indisponible.")
        return channel

    def _register(self, record, view=None):
        previous = self.views.pop(record.message_id, None)
        if previous is not None and previous is not view:
            previous.stop()
        view = view or TicketView(self, record)
        view.ticket = record
        self.bot.add_view(view, message_id=record.message_id)
        self.views[record.message_id] = view

    async def load_guild(self, guild):
        async with self.lock:
            if guild.id in self.tickets:
                return
            try:
                message, data = await self.store.load_latest(channel=self._console(guild))
                records = {}
                if data is not None:
                    if data.get("schema_version") != 1 or data.get("guild_id") != guild.id:
                        raise ValueError("Format des tickets incompatible")
                    for row in data["tickets"]:
                        record = Ticket(**row)
                        if type(record.owner_id) is not int or record.owner_id in records:
                            raise ValueError("Demandeur invalide ou dupliqué")
                        records[record.owner_id] = record
                self.snapshot_ids[guild.id] = message.id if message else None
                for record in records.values():
                    if record.message_id is not None:
                        self._register(record)
                self.tickets[guild.id] = records
            except Exception as exc:
                log.warning("Restauration des tickets interrompue guild=%s", guild.id, exc_info=True)
                raise TicketError("Impossible de vérifier les tickets dans #console. Réessaie plus tard.") from exc

    async def transition(self, guild, old, new):
        await self.load_guild(guild)
        owner_id = (old or new).owner_id
        async with self.lock:
            records = self.tickets.get(guild.id)
            if records is None:
                raise TicketError("La console doit être relue. Réessaie cette action.")
            if records.get(owner_id) != old:
                raise TicketError("Le ticket a déjà changé. Vérifie son état avant de réessayer.")
            proposed = records.copy()
            if new is not None:
                proposed[owner_id] = new
            else:
                proposed.pop(owner_id)
            payload = {"schema_version": 1, "guild_id": guild.id,
                       "tickets": [asdict(record) for record in proposed.values()]}
            try:
                guard = getattr(self.bot, "ensure_build_leadership", None)
                if guard:
                    await guard()
                saved = await self.store.save(payload, channel=self._console(guild),
                                              current_message_id=self.snapshot_ids[guild.id])
                if saved is None:
                    raise TicketError("Aucune sauvegarde de tickets confirmée.")
            except Exception as exc:
                self.tickets.pop(guild.id, None)
                log.warning("Sauvegarde ticket non confirmée guild=%s", guild.id, exc_info=True)
                raise TicketError("Le changement du ticket n'a pas été confirmé dans #console.") from exc
            self.tickets[guild.id] = proposed
            self.snapshot_ids[guild.id] = saved.id
            if new is None and old.message_id is not None:
                self.views.pop(old.message_id, None)

    async def recover_publication(self, guild, ticket):
        channel = self.bot.get_channel(ticket.channel_id)
        if channel is None:
            raise TicketError("Le salon du ticket est inaccessible. Préviens le Staff.")
        matches = []
        try:
            async with asyncio.timeout(20):
                async for message in channel.history(limit=None, after=datetime.fromisoformat(ticket.opened_at)):
                    if message.author == self.bot.user and any(e.footer.text == ticket.marker for e in message.embeds):
                        matches.append(message.id)
                        if len(matches) > 1:
                            break
        except (discord.HTTPException, OSError) as exc:
            raise TicketError("L'historique du ticket est indisponible. Préviens le Staff.") from exc
        if len(matches) > 1:
            raise TicketError("Plusieurs messages correspondent à ce ticket. Vérification Staff requise.")
        recovered = replace(ticket, message_id=matches[0]) if matches else None
        await self.transition(guild, ticket, recovered)
        if recovered:
            self._register(recovered)

    @commands.Cog.listener()
    async def on_ready(self):
        for guild in self.bot.guilds:
            try:
                await self.load_guild(guild)
                for ticket in list(self.tickets[guild.id].values()):
                    if ticket.message_id is None and (guild.id, ticket.owner_id) not in self.pending:
                        try:
                            await self.recover_publication(guild, ticket)
                        except TicketError as exc:
                            log.warning("Ticket en attente de vérification guild=%s id=%s : %s", guild.id, ticket.id, exc)
            except TicketError as exc:
                log.warning("Reprise des tickets différée guild=%s : %s", guild.id, exc)

    @commands.command(name="ticket")
    async def create_ticket(self, ctx: commands.Context):
        log.info("Commande !ticket appelée par %s (id=%s)", ctx.author, ctx.author.id)
        if ctx.guild is None:
            return

        user = ctx.author
        try:
            await delete_invocation_message(ctx)
        except discord.Forbidden:
            log.debug("Impossible de supprimer le message !ticket de %s", user)

        key = (ctx.guild.id, user.id)
        if key in self.pending:
            try:
                await user.send("Vous avez déjà un ticket en cours. Merci de patienter jusqu'à sa résolution avant d'en ouvrir un autre.")
            except discord.Forbidden:
                pass
            return

        self.pending.add(key)
        try:
            await self.load_guild(ctx.guild)
            existing = self.tickets[ctx.guild.id].get(user.id)
            if existing and existing.message_id is None:
                await self.recover_publication(ctx.guild, existing)
            if user.id in self.tickets[ctx.guild.id]:
                await user.send("Vous avez déjà un ticket en cours. Merci de patienter jusqu'à sa résolution.")
                return
            await self._collect_and_publish(ctx, user)
        except TicketError as exc:
            await ctx.send(str(exc))
        finally:
            self.pending.discard(key)

    async def _collect_and_publish(self, ctx, user):
        try:
            timeout_text = (
                f"{int(DM_TIMEOUT_SECONDS // 60)} minutes"
                if DM_TIMEOUT_SECONDS >= 120
                else f"{int(DM_TIMEOUT_SECONDS)} secondes"
            )
            await user.send(
                "Bonjour ! Tu viens d'ouvrir un ticket de support.\n"
                "Explique ton souci ou ta demande en donnant un maximum de détails (étapes, pseudos, captures, etc.).\n"
                f"*(Tu disposes de {timeout_text} pour répondre à ce message.)*"
            )
        except discord.Forbidden:
            await ctx.send(f"{user.mention}, impossible de créer le ticket car tu bloques les messages privés.")
            return

        await notify_private_workflow(ctx)

        def check_dm(message: discord.Message) -> bool:
            return message.author == user and isinstance(message.channel, discord.DMChannel)

        try:
            dm_message = await self.bot.wait_for("message", timeout=DM_TIMEOUT_SECONDS, check=check_dm)
        except asyncio.TimeoutError:
            try:
                await user.send("Temps écoulé. Votre ticket a été annulé.")
            except discord.Forbidden:
                pass
            return

        ticket_content = format_ticket_body(dm_message)
        if not ticket_content:
            try:
                await user.send(
                    "Ton message semble vide. Réponds avec du texte ou ajoute une pièce jointe accessible, puis relance `!ticket`."
                )
            except discord.Forbidden:
                pass
            return

        embed = discord.Embed(
            title="🎟 Nouveau Ticket",
            color=discord.Color.blurple(),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="Demandeur", value=user.display_name, inline=True)
        embed.add_field(name="Statut", value="En attente ✅", inline=True)
        embed.add_field(name="Contenu du ticket", value=ticket_content, inline=False)

        ticket_channel = resolve_text_channel(
            ctx.guild,
            id_env="TICKET_CHANNEL_ID",
            name_env="TICKET_CHANNEL_NAME",
            default_name=TICKET_CHANNEL_FALLBACK,
        )
        if ticket_channel is None:
            try:
                await user.send("❌ Le ticket n'a pu être créé car le salon d'assistance est introuvable.")
            except discord.Forbidden:
                pass
            log.error("Salon de ticket introuvable pour la guilde %s", ctx.guild.id)
            return

        ticket = Ticket(uuid4().hex, user.id, ticket_channel.id, discord.utils.utcnow().isoformat())
        await self.transition(ctx.guild, None, ticket)
        embed.set_footer(text=ticket.marker)
        view = TicketView(self, ticket)
        staff_role = discord.utils.get(ctx.guild.roles, name=self.staff_role_name)
        mention_staff = staff_role.mention if staff_role else "**[Staff non trouvé]**"
        try:
            posted = await ticket_channel.send(content=f"{mention_staff}, un nouveau ticket a été ouvert !", embed=embed, view=view)
        except (discord.HTTPException, OSError) as exc:
            log.error("Impossible d'envoyer le ticket dans #%s: %s", getattr(ticket_channel, "name", ticket_channel.id), exc)
            view.stop()
            if isinstance(exc, (discord.Forbidden, discord.NotFound)):
                await self.transition(ctx.guild, ticket, None)
            try:
                await user.send("Une erreur est survenue lors de l'envoi de ton ticket. Merci de réessayer plus tard ou de prévenir le staff.")
            except discord.Forbidden:
                pass
            return

        opened = replace(ticket, message_id=posted.id)
        await self.transition(ctx.guild, ticket, opened)
        self._register(opened, view)

        try:
            await user.send("Votre ticket a été envoyé au staff avec succès. Vous serez recontacté une fois qu'il sera pris en charge.")
        except discord.Forbidden:
            pass
        log.info("Ticket créé par %s et envoyé dans #%s", user, getattr(ticket_channel, "name", ticket_channel.id))

    @commands.command(name="staff")
    async def staff_list(self, ctx: commands.Context):
        if not self.bot.intents.members:
            return await ctx.send("❌ L'intent 'members' n'est pas activé. Veuillez l'activer pour utiliser cette commande.")
        try:
            members = [member async for member in ctx.guild.fetch_members(limit=None)]
        except discord.HTTPException as exc:
            return await ctx.send(f"Erreur lors de la récupération des membres : {exc}")
        staff_role = discord.utils.get(ctx.guild.roles, name=self.staff_role_name)
        if staff_role is None:
            return await ctx.send(f"Le rôle '{self.staff_role_name}' est introuvable sur ce serveur.")
        staff_members = [member for member in members if staff_role in member.roles]
        if not staff_members:
            return await ctx.send("Aucun membre ne détient le rôle 'Staff'.")
        lines = [f"- {member.mention} (ID: {member.id})" for member in staff_members]
        description = "\n".join(lines)
        embed = discord.Embed(title="Liste des membres du Staff", description=description, color=discord.Color.blue())
        await ctx.send(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(TicketCog(bot, staff_role_name="Staff"))
