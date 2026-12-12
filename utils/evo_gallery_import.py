"""Je parcours les images du salon choisi sans télécharger ni partager les fichiers du lot."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import re
import time
from typing import Callable

import aiohttp
import discord

from utils.discord_history import fetch_channel_history
from utils.evo_admin import is_staff
from utils.evo_config import EvoError
from utils.evo_gallery_store import gallery_channel
from utils.evo_gallery_ui import MemberView, TYPES
from utils.evo_image_transport import MAX_IMAGE_BYTES
from utils.evo_safety import clean, output_text


log = logging.getLogger(__name__)
_BATCH = 100
_PAGE = 10
_LIFETIME = 15 * 60
_NONE = discord.AllowedMentions.none()
_ERRORS = (EvoError, discord.DiscordException, aiohttp.ClientError, OSError, TimeoutError)
_EXPIRED = "Ce parcours a expiré. Relance l’import de la galerie."


def _failure(exc):
    log.debug("evo gallery import failed type=%s", type(exc).__name__)
    if isinstance(exc, EvoError):
        return output_text(str(exc), set())
    return "Le message ou le salon n’est plus accessible. Vérifie la source et réessaie."


def _staff(ctx):
    ctx.check()
    if not is_staff(ctx):
        raise EvoError("Seul le Staff peut classer les images du salon de la galerie.")


@dataclass(frozen=True)
class _Candidate:
    message_id: int
    attachment_id: int
    filename: str
    size: int

    @classmethod
    def from_attachment(cls, message, attachment):
        filename = getattr(attachment, "filename", "")
        mime = getattr(attachment, "content_type", None)
        if not (0 < attachment.size <= MAX_IMAGE_BYTES and (
            mime in {"image/png", "image/jpeg", "image/webp"}
            or re.search(r"\.(?:png|jpe?g|webp)$", filename, re.I)
        )):
            return None
        label = re.sub(r"[^\w .'-]", "_", clean(filename, 38)).strip() or "Image"
        return cls(message.id, attachment.id, label, attachment.size)


@dataclass(frozen=True)
class _Import:
    cog: object
    key: tuple[int, int, int]
    channel_id: int
    version: int
    expires: float
    on_select: Callable

    def remaining(self):
        remaining = self.expires - time.monotonic()
        if remaining <= 0 or self.cog._closed or self.cog._state_version != self.version:
            raise EvoError(_EXPIRED)
        return remaining

    def context(self, interaction):
        self.remaining()
        if (interaction.guild_id, interaction.channel_id, interaction.user.id) != self.key:
            raise EvoError("Seul le membre qui a ouvert cet import peut continuer dans ce salon.")
        ctx = self.cog._context(interaction.guild, interaction.channel, interaction.user)
        ctx.ephemeral = True
        _staff(ctx)
        gallery_channel(ctx, self.channel_id)
        return ctx

    async def channel(self, ctx):
        await ctx.ensure_access()
        _staff(ctx)
        snapshot = await self.cog.gallery_store.snapshot(ctx)
        if snapshot["channel_id"] != self.channel_id:
            raise EvoError("Le salon configuré a changé ou n’est plus accessible. Relance l’import.")
        self.remaining()
        _staff(ctx)
        return gallery_channel(ctx, self.channel_id)


def _check_message(channel, message, expected=None):
    if (message.channel.id != channel.id or message.channel.guild.id != channel.guild.id
            or expected is not None and message.id != expected):
        raise EvoError("Le message ne correspond pas au salon de la galerie.")


async def _batch(channel, before=None, message_id=None):
    """Je garde uniquement les identifiants et les libellés, jamais les liens CDN signés."""
    async with asyncio.timeout(25):
        if message_id is not None:
            messages = [await channel.fetch_message(message_id)]
        else:
            messages = await fetch_channel_history(
                channel, limit=_BATCH, before=before, reason="evo.gallery.import", raise_errors=True,
            )
    items = []
    for message in messages:
        _check_message(channel, message, message_id)
        for attachment in message.attachments:
            candidate = _Candidate.from_attachment(message, attachment)
            if candidate:
                items.append(candidate)
    cursor = discord.Object(id=messages[-1].id) if len(messages) == _BATCH else None
    log.debug("evo gallery browse channel_id=%s messages=%d images=%d more=%s",
              channel.id, len(messages), len(items), bool(cursor))
    return tuple(items), cursor


class _Classification(discord.ui.Modal, title="Classer une image dans la galerie"):
    def __init__(self, session, candidate):
        super().__init__(timeout=session.remaining())
        self.session = session
        self.candidate = candidate
        self.category = discord.ui.Select(required=True, options=[
            discord.SelectOption(label=label, value=kind) for kind, label in TYPES.items()
        ])
        self.name_input = discord.ui.TextInput(min_length=1, max_length=80,
                                               placeholder="Pandi, Tabi, bannière de guilde…")
        self.owner = discord.ui.UserSelect(min_values=0, max_values=1, required=False)
        self.add_item(discord.ui.Label(text="Catégorie", component=self.category))
        self.add_item(discord.ui.Label(text="Nom dans la galerie", component=self.name_input))
        self.add_item(discord.ui.Label(
            text="Propriétaire du personnage", component=self.owner,
            description="Obligatoire pour un personnage. Laisse vide pour les autres catégories.",
        ))

    def _values(self, ctx):
        if len(self.category.values) != 1 or self.category.values[0] not in TYPES:
            raise EvoError("Sélectionne une catégorie de la galerie.")
        kind = self.category.values[0]
        name = " ".join(self.name_input.value.split())
        if not re.fullmatch(r"[\w][\w .’'()-]{0,79}", name):
            raise EvoError("Indique un nom simple de 1 à 80 caractères, sans mention ni lien.")
        if kind == "personnage":
            owner = ctx.guild.get_member(self.owner.values[0].id) if len(self.owner.values) == 1 else None
            if owner is None or owner.bot:
                raise EvoError("Choisis un membre du serveur comme propriétaire du personnage.")
            return kind, name, owner.id
        if self.owner.values:
            raise EvoError("Le propriétaire est réservé à la catégorie Personnage.")
        return kind, name, None

    async def on_submit(self, interaction):
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            ctx = self.session.context(interaction)
            if self.is_finished():
                raise EvoError(_EXPIRED)
            self.stop()
            kind, name, owner_id = self._values(ctx)
            channel = await self.session.channel(ctx)
            target = self.candidate
            async with asyncio.timeout(15):
                message = await channel.fetch_message(target.message_id)
            _check_message(channel, message, target.message_id)
            attachment = next((item for item in message.attachments if item.id == target.attachment_id), None)
            if not attachment or _Candidate.from_attachment(message, attachment) != target:
                raise EvoError("L’image sélectionnée a changé ou a disparu. Relance l’import.")
            await self.session.channel(ctx)
            log.debug("evo gallery selected channel_id=%s message_id=%s kind=%s",
                      channel.id, message.id, kind)
            await self.session.on_select(ctx, interaction, kind, name, attachment, message, owner_id)
        except _ERRORS as exc:
            await interaction.edit_original_response(content=_failure(exc), allowed_mentions=_NONE)


class _Browser(MemberView):
    def __init__(self, session, items, cursor, page=0):
        super().__init__(session.cog, session.key, timeout=session.remaining())
        self.session, self.items, self.cursor, self.page = session, items, cursor, page
        self.visible = items[page * _PAGE:(page + 1) * _PAGE]
        self.previous.disabled = page == 0
        self.following.disabled = (page + 1) * _PAGE >= len(items)
        self.older.disabled = cursor is None
        if self.visible:
            self.selector = discord.ui.Select(
                placeholder="Choisis l’image à classer", row=0,
                options=[discord.SelectOption(label=f"{index}. {item.filename}", value=str(item.attachment_id))
                         for index, item in enumerate(self.visible, 1)],
            )
            self.selector.callback = self._choose
            self.add_item(self.selector)

    async def show(self, interaction):
        if self.visible:
            pages = (len(self.items) + _PAGE - 1) // _PAGE
            lines = [f"**Galerie · Page {self.page + 1}/{pages}**",
                     "Ouvre le message d’origine pour voir l’image, puis choisis son numéro."]
            for index, item in enumerate(self.visible, 1):
                link = f"https://discord.com/channels/{self.session.key[0]}/{self.session.channel_id}/{item.message_id}"
                lines.append(f"{index}. [{item.filename}](<{link}>)")
        else:
            lines = ["Aucune image PNG, JPEG ou WebP de 10 Mio maximum dans cette sélection."]
        if self.cursor:
            lines.append("Tu peux aussi consulter les 100 messages plus anciens.")
        await interaction.edit_original_response(
            content="\n".join(lines), view=self if self.visible or self.cursor else None,
            allowed_mentions=_NONE,
        )

    async def _choose(self, interaction):
        try:
            ctx = self.session.context(interaction)
            choice = next((item for item in self.visible
                           if self.selector.values == [str(item.attachment_id)]), None)
            if not choice or self.is_finished():
                raise EvoError("Choisis une image de la page actuelle.")
            async with asyncio.timeout(2):
                await self.session.channel(ctx)
            await interaction.response.send_modal(_Classification(self.session, choice))
        except _ERRORS as exc:
            await interaction.response.send_message(_failure(exc), ephemeral=True, allowed_mentions=_NONE)

    async def _navigate(self, interaction, page):
        try:
            ctx = self.session.context(interaction)
            if self.is_finished() or (page is None and self.cursor is None) or (
                page is not None and not 0 <= page * _PAGE < len(self.items)
            ):
                raise EvoError(_EXPIRED)
        except EvoError as exc:
            await interaction.response.send_message(_failure(exc), ephemeral=True, allowed_mentions=_NONE)
            return
        await interaction.response.defer()
        try:
            channel = await self.session.channel(ctx)
            if page is None:
                items, cursor = await _batch(channel, self.cursor)
                await self.session.channel(ctx)
                page = 0
            else:
                items, cursor = self.items, self.cursor
            await _Browser(self.session, items, cursor, page).show(interaction)
            self.stop()
        except _ERRORS as exc:
            await interaction.followup.send(_failure(exc), ephemeral=True, allowed_mentions=_NONE)

    @discord.ui.button(label="Page précédente", row=1)
    async def previous(self, interaction, button):
        await self._navigate(interaction, self.page - 1)

    @discord.ui.button(label="Page suivante", row=1)
    async def following(self, interaction, button):
        await self._navigate(interaction, self.page + 1)

    @discord.ui.button(label="100 messages plus anciens", row=1)
    async def older(self, interaction, button):
        await self._navigate(interaction, None)


async def browse_import(cog, ctx, interaction, on_select, *, before=None, message_id=None):
    """Je propose des candidats au Staff, puis laisse la confirmation du partage au cog."""
    try:
        await ctx.ensure_access()
        _staff(ctx)
        key = ctx.guild.id, ctx.channel.id, ctx.member.id
        if (interaction.guild_id, interaction.channel_id, interaction.user.id) != key:
            raise EvoError("Le contexte de cet import a changé.")
        if isinstance(before, int):
            before = discord.Object(id=before)
        if message_id is not None and (type(message_id) is not int or not 0 < message_id < 2 ** 64):
            raise EvoError("Indique l’identifiant d’un message de la galerie.")
        snapshot = await cog.gallery_store.snapshot(ctx)
        channel_id = snapshot["channel_id"]
        if channel_id is None:
            raise EvoError("Configure un salon de galerie accessible et vérifie les droits de lecture.")
        session = _Import(cog, key, channel_id, cog._state_version, time.monotonic() + _LIFETIME, on_select)
        _staff(ctx)
        items, cursor = await _batch(gallery_channel(ctx, channel_id), before, message_id)
        await session.channel(ctx)
        await _Browser(session, items, cursor).show(interaction)
    except _ERRORS as exc:
        await interaction.edit_original_response(content=_failure(exc), view=None, allowed_mentions=_NONE)
