"""Je conserve les dépôts volontaires et l'index de la galerie dans la console de la guilde."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
from io import BytesIO
import logging
import re
import uuid

import aiohttp
import discord

from utils.console_json_store import ConsoleJSONSnapshotStore
from utils.discord_history import fetch_channel_history
from utils.dofus_wiki import search_key
from utils.evo_admin import is_staff
from utils.evo_config import EvoError, resolve_console_channel
from utils.evo_digest import _excluded
from utils.evo_image_transport import MAX_IMAGE_BYTES, ImageInput, normalize_image, prepare_attachment
from utils.evo_safety import clean, public_history


log = logging.getLogger(__name__)
INDEX_MARKER = "===EVO-GALERIE==="
ARCHIVE_MARKER = "===EVO-GALERIE-IMAGE==="
_FILENAME = "evo-reference.png"
_KINDS = {"personnage", "style", "reference"}
_IO_ERRORS = (discord.DiscordException, aiohttp.ClientError, OSError, TimeoutError)


def gallery_channel(ctx, channel_id):
    """Je n'autorise une image d'un salon restreint que dans ce même salon."""
    ctx.check()
    channel = ctx.guild.get_channel(channel_id)
    excluded_ids, excluded_names = _excluded(ctx.guild)
    if (channel is None or channel.guild.id != ctx.guild.id or channel not in ctx.guild.text_channels
            or channel_id in excluded_ids or search_key(channel.name) in excluded_names
            or getattr(channel, "is_nsfw", lambda: False)()
            or not getattr(getattr(ctx.bot, "intents", None), "message_content", True)
            or any(ids and channel_id not in ids for ids in (
                ctx.config.channel_ids, ctx.config.history_channels))
            or channel_id != ctx.channel.id and not public_history(channel, ctx.guild)
            or not all(channel.permissions_for(person).view_channel
                       and channel.permissions_for(person).read_message_history
                       for person in (ctx.member, ctx.guild.me))):
        log.debug("evo gallery channel denied guild_id=%s channel_id=%s", ctx.guild.id, channel_id)
        raise EvoError("Le salon de la galerie ou son historique est inaccessible depuis ici.")
    return channel


def _snowflake(value):
    return type(value) is int and 0 < value < 2 ** 64


def _valid_entry(entry):
    if not isinstance(entry, dict):
        return False
    try:
        historical = entry["source_channel_id"] is not None
        return (
            re.fullmatch(r"[a-f0-9]{12}", entry["id"])
            and re.fullmatch(r"[a-f0-9]{64}", entry["sha256"])
            and entry["kind"] in _KINDS and re.fullmatch(r"[^@<>\r\n]{1,100}", entry["name"])
            and (_snowflake(entry["owner_id"]) if entry["kind"] == "personnage"
                 else entry["owner_id"] is None)
            and type(entry["size"]) is int and 0 < entry["size"] <= MAX_IMAGE_BYTES
            and all(_snowflake(entry[key]) if historical else entry[key] is None
                    for key in ("source_channel_id", "source_message_id", "source_attachment_id"))
            and (entry["archive_message_id"] is None if historical
                 else _snowflake(entry["archive_message_id"]))
        )
    except (KeyError, TypeError):
        return False


def _authorize(ctx, kind, owner_id):
    if kind == "personnage":
        if owner_id != ctx.member.id:
            raise EvoError("Seul le propriétaire du personnage peut autoriser ce partage.")
    elif kind not in _KINDS or owner_id is not None or not is_staff(ctx):
        raise EvoError("Les styles et références de guilde sont réservés au Staff.")


def _archive_header(entry):
    return f"{ARCHIVE_MARKER} {entry['id']} {entry['sha256']}"


def _own_message(message, channel):
    return (message.channel.id == channel.id and message.author.id == channel.guild.me.id
            and not getattr(message, "webhook_id", None))


def _available(ctx, entry, source):
    owner = entry["owner_id"]
    member = ctx.guild.get_member(owner) if owner else None
    return ((owner is None or member and not member.bot)
            and (entry["source_channel_id"] is None or entry["source_channel_id"] == source))


class GalleryStore(ConsoleJSONSnapshotStore):
    """Je sérialise la lecture et la mise à jour de l'index entre les instances du cog."""

    def __init__(self, bot):
        super().__init__(bot, marker=INDEX_MARKER, filename="evo_gallery.json", pin_messages=True)
        if not hasattr(bot, "_evo_gallery_locks"):
            bot._evo_gallery_locks = {}
        self._locks = bot._evo_gallery_locks

    def _is_snapshot_message(self, message):
        return (super()._is_snapshot_message(message)
                and not getattr(message, "webhook_id", None)
                and (message.content or "").startswith(INDEX_MARKER))

    async def _candidate_messages(self, channel, *, current_message_id=None):
        """Je parcours toutes les pages d'épinglés, même après plus de 50 dépôts."""
        try:
            pins = channel.pins(limit=None)
        except TypeError:
            pins = channel.pins()
        messages = [message async for message in pins] if hasattr(pins, "__aiter__") else await pins
        rows = [message for message in messages
                if _own_message(message, channel) and self._is_snapshot_message(message)]
        if not rows:
            recent = await fetch_channel_history(channel, limit=100, reason="evo.gallery", raise_errors=True)
            rows = [message for message in recent
                    if _own_message(message, channel) and self._is_snapshot_message(message)]
        if len(rows) > 1:
            raise EvoError("Plusieurs index de galerie existent. Le Staff doit vérifier #console.")
        return rows

    @asynccontextmanager
    async def _access(self, ctx, operation):
        try:
            async with asyncio.timeout(75), self._locks.setdefault(ctx.guild.id, asyncio.Lock()):
                await ctx.ensure_access()
                console = resolve_console_channel(ctx.guild)
                if (ctx.bot is not self.bot or console is None or console.guild.id != ctx.guild.id
                        or not console.permissions_for(ctx.guild.me).view_channel
                        or not console.permissions_for(ctx.guild.me).read_message_history):
                    raise EvoError("La console de la galerie n'est pas accessible sur ce serveur.")
                await self.bot.ensure_evo_leadership()
                message, data = await self.load_latest(channel=console)
                if message is None:
                    data = {"guild_id": ctx.guild.id, "channel_id": None, "entries": []}
                elif (not message.pinned or data.get("guild_id") != ctx.guild.id
                      or not message.content.startswith(f"{INDEX_MARKER} etag:{self._etag(data)}")
                      or "channel_id" not in data
                      or data["channel_id"] is not None and not _snowflake(data["channel_id"])
                      or not isinstance(data.get("entries"), list)
                      or not all(map(_valid_entry, data["entries"]))
                      or len({entry["id"] for entry in data["entries"]}) != len(data["entries"])):
                    raise EvoError("Index de galerie invalide. Le Staff doit vérifier #console.")
                log.debug("evo gallery %s guild_id=%s count=%d", operation, ctx.guild.id,
                          len(data["entries"]))
                yield console, message, data
        except (*_IO_ERRORS, ValueError) as exc:
            log.debug("evo gallery %s failed guild_id=%s error=%s", operation, ctx.guild.id,
                      type(exc).__name__)
            raise EvoError("Accès à la galerie interrompu. Vérifie son état avant de réessayer.") from None

    async def _save(self, ctx, console, message, data):
        await ctx.ensure_access()
        await self.bot.ensure_evo_leadership()
        if resolve_console_channel(ctx.guild) != console:
            raise EvoError("La console de la galerie a changé.")
        if message:
            current = await console.fetch_message(message.id)
            if (not current.pinned or not _own_message(current, console)
                    or current.content != message.content):
                raise EvoError("La galerie a changé depuis sa lecture. Réessaie.")
        written = await self.replace(console, message, data)
        check = await console.fetch_message(written.id)
        if (not check.pinned or not _own_message(check, console) or not self._is_snapshot_message(check)
                or await self.extract_payload(check) != data):
            raise EvoError("L'enregistrement de la galerie n'a pas été confirmé dans #console.")
        log.debug("evo gallery saved guild_id=%s message_id=%s", ctx.guild.id, written.id)

    async def snapshot(self, ctx) -> dict:
        async with self._access(ctx, "snapshot") as (_, _, data):
            source = data["channel_id"]
            if source is not None:
                try:
                    gallery_channel(ctx, source)
                except EvoError:
                    source = None
            return {"channel_id": source, "entries": [
                entry for entry in data["entries"] if _available(ctx, entry, source)
            ]}

    async def configure(self, ctx, channel):
        async with self._access(ctx, "configure") as (console, message, data):
            if not is_staff(ctx):
                raise EvoError("Seul le Staff peut configurer le salon de la galerie.")
            if channel is not None and (channel.guild.id != ctx.guild.id
                                        or gallery_channel(ctx, channel.id) != channel):
                raise EvoError("Le salon de la galerie doit appartenir à ce serveur.")
            channel_id = channel.id if channel is not None else None
            if channel_id != data["channel_id"]:
                data["channel_id"] = channel_id
                await self._save(ctx, console, message, data)

    async def _source(self, ctx, channel_id, message_id, attachment_id):
        channel = gallery_channel(ctx, channel_id)
        message = await channel.fetch_message(message_id)
        attachment = next((item for item in message.attachments if item.id == attachment_id), None)
        if (message.id != message_id or message.channel.id != channel_id
                or message.channel.guild.id != ctx.guild.id or attachment is None):
            raise EvoError("L'image d'origine n'est plus disponible dans le salon de la galerie.")
        return attachment

    async def _archive(self, console, entry, image):
        if (not console.permissions_for(console.guild.me).attach_files
                or len(image.data) > min(console.guild.filesize_limit, MAX_IMAGE_BYTES)):
            raise EvoError("Impossible de joindre cette image à la console de la galerie.")
        file = discord.File(BytesIO(image.data), filename=_FILENAME)
        try:
            message = await console.send(_archive_header(entry), file=file,
                                         allowed_mentions=discord.AllowedMentions.none())
        except _IO_ERRORS:
            recent = await fetch_channel_history(console, limit=50, reason="evo.gallery.image",
                                                 raise_errors=True)
            message = next((item for item in recent if _own_message(item, console)
                            and item.content == _archive_header(entry)), None)
            if message is None:
                raise EvoError("Envoi de la copie non confirmé. Le Staff doit vérifier #console.") from None
            log.debug("evo gallery recovered upload message_id=%s", message.id)
        finally:
            file.close()
            file.fp.close()
        try:
            try:
                await message.pin(reason="Référence visuelle partagée avec Evo")
            except _IO_ERRORS as exc:
                log.debug("evo gallery pin uncertain message_id=%s error=%s", message.id,
                          type(exc).__name__)
            entry["archive_message_id"] = message.id
            _, attachment = await self._archived(console, entry)
            if hashlib.sha256(await attachment.read()).hexdigest() != entry["sha256"]:
                raise EvoError("La copie de l'image dans #console n'a pas été confirmée.")
        except (EvoError, *_IO_ERRORS):
            await self._discard_archive(message)
            raise
        return message

    @staticmethod
    async def _discard_archive(message):
        try:
            await message.delete()
        except _IO_ERRORS as exc:
            log.warning("evo gallery archive cleanup pending message_id=%s error=%s",
                        message.id, type(exc).__name__)
            raise EvoError("Le Staff doit vérifier la suppression de la copie dans #console.") from None

    async def _archived(self, console, entry):
        message = await console.fetch_message(entry["archive_message_id"])
        if (not _own_message(message, console) or not message.pinned
                or message.content != _archive_header(entry) or len(message.attachments) != 1
                or message.attachments[0].filename != _FILENAME
                or message.attachments[0].size != entry["size"]):
            raise EvoError("La copie de cette image n'est plus vérifiable dans #console.")
        return message, message.attachments[0]

    async def add(self, ctx, *, kind, name, attachment, owner_id=None, source_message=None) -> dict:
        name = " ".join(clean(name, 101).split())
        if not re.fullmatch(r"[^@<>]{1,100}", name):
            raise EvoError("Indique un nom de 1 à 100 caractères, sans mention.")
        async with self._access(ctx, "add") as (console, message, data):
            _authorize(ctx, kind, owner_id)
            source_id = None
            if isinstance(attachment, ImageInput) and (kind != "style" or source_message is not None):
                raise EvoError("Une image intégrée ne peut servir que de style de guilde.")
            if source_message is not None:
                source_id = source_message.channel.id
                if source_id != data["channel_id"] or source_message.channel.guild.id != ctx.guild.id:
                    raise EvoError("Choisis un message du salon configuré pour la galerie.")
                attachment = await self._source(ctx, source_id, source_message.id, attachment.id)
            image = attachment if isinstance(attachment, ImageInput) else await prepare_attachment(attachment)
            entry = {
                "id": uuid.uuid4().hex[:12], "kind": kind, "name": name, "owner_id": owner_id,
                "sha256": hashlib.sha256(image.data).hexdigest(),
                "size": attachment.size if source_id else len(image.data),
                "source_channel_id": source_id, "archive_message_id": None,
                "source_message_id": source_message.id if source_id else None,
                "source_attachment_id": attachment.id if source_id else None,
            }
            if source_id:
                gallery_channel(ctx, source_id)
            for existing in data["entries"]:
                if (existing["name"].casefold() == name.casefold()
                        and all(existing[k] == entry[k] for k in (
                            "owner_id", "kind", "sha256", "source_channel_id",
                            "source_message_id", "source_attachment_id"))):
                    if not source_id:
                        try:
                            await self._archived(console, existing)
                        except discord.NotFound:
                            log.debug("evo gallery replacing lost archive id=%s", existing["id"])
                            data["entries"].remove(existing)
                            break
                    log.debug("evo gallery duplicate id=%s", existing["id"])
                    return existing
            archived = None if source_id else await self._archive(console, entry, image)
            try:
                await ctx.ensure_access()
                _authorize(ctx, kind, owner_id)
                data["entries"].append(entry)
                await self._save(ctx, console, message, data)
            except (EvoError, ValueError, *_IO_ERRORS):
                if archived:
                    root, current = await self.load_latest(channel=console)
                    if not root or not root.pinned or entry not in current.get("entries", []):
                        await self._discard_archive(archived)
                raise
            return entry

    async def remove(self, ctx, entry_id) -> dict:
        async with self._access(ctx, "remove") as (console, message, data):
            entry = next((item for item in data["entries"] if item["id"] == entry_id), None)
            if entry is None or (entry["owner_id"] != ctx.member.id and not is_staff(ctx)):
                raise EvoError("Référence absente ou retrait non autorisé.")
            data["entries"].remove(entry)
            await self._save(ctx, console, message, data)
            if entry["archive_message_id"]:
                try:
                    archived, _ = await self._archived(console, entry)
                except discord.NotFound:
                    log.debug("evo gallery archive already removed id=%s", entry_id)
                else:
                    await self._discard_archive(archived)
            return entry

    async def _attachment(self, ctx, console, data, entry):
        if entry not in data["entries"] or not _available(ctx, entry, data["channel_id"]):
            raise EvoError("Cette référence a été retirée ou n'est plus partagée ici.")
        if entry["source_channel_id"]:
            attachment = await self._source(ctx, entry["source_channel_id"],
                                            entry["source_message_id"], entry["source_attachment_id"])
            if attachment.size != entry["size"]:
                raise EvoError("L'image d'origine a changé.")
            return attachment
        _, attachment = await self._archived(console, entry)
        return attachment

    async def load(self, ctx, entry) -> ImageInput:
        async with self._access(ctx, "load") as (console, _, data):
            attachment = await self._attachment(ctx, console, data, entry)
            if entry["source_channel_id"]:
                image = await prepare_attachment(attachment)
                gallery_channel(ctx, entry["source_channel_id"])
                raw = image.data
            else:
                raw = await attachment.read()
                image = await normalize_image(raw, _FILENAME)
            if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
                raise EvoError("L'image ne correspond plus à la référence de la galerie.")
            await ctx.ensure_access()
            return image

    async def validate(self, ctx, entries):
        if not entries:
            return
        async with self._access(ctx, "validate") as (console, _, data):
            for entry in entries:
                await self._attachment(ctx, console, data, entry)
            await ctx.ensure_access()
            if any(entry["source_channel_id"] is not None for entry in entries):
                gallery_channel(ctx, data["channel_id"])
