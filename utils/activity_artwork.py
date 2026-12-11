from __future__ import annotations

import asyncio
import hashlib
from io import BytesIO
import logging

import discord

from utils.activity_data import ActivityError
from utils.activity_media import IMAGE_FILENAME


log = logging.getLogger(__name__)
ARTWORK_MARKER = "===EVO-AFFICHE-SORTIE==="


def check_artwork_access(guild, channel, record):
    actor = guild.get_member(record["creator_id"])
    if actor is None or channel.id != record.get("channel_id") or not all(
        channel.permissions_for(subject).view_channel and channel.permissions_for(subject).send_messages
        and channel.permissions_for(subject).attach_files for subject in (actor, guild.me)
    ):
        raise ActivityError("Les droits de publication de l’affiche ne sont plus confirmés.")
    origin = record["affiche"].get("source")
    if origin:
        from utils.evo_safety import public_history

        source = guild.get_channel_or_thread(origin)
        if source is None or not all(source.permissions_for(subject).read_message_history
                                     and source.permissions_for(subject).view_channel for subject in (actor, guild.me)):
            raise ActivityError("L’accès à la source de l’affiche a changé.")
        if not public_history(source, guild):
            raise ActivityError("La source de cette affiche est restreinte.")


async def _find_archive(console, content, trigger_id):
    seen = 0
    async with asyncio.timeout(10):
        async for message in console.history(after=discord.Object(id=trigger_id), oldest_first=True, limit=201):
            if message.content == content and message.author.id == console.guild.me.id:
                return message
            seen += 1
    if seen > 200:
        raise ActivityError("L’historique de stockage est incomplet. Aucune affiche supplémentaire envoyée.")
    return None


async def _upload(console, content, image, nonce, trigger_id):
    attachment = discord.File(BytesIO(image.image.data), filename=IMAGE_FILENAME)
    try:
        async with asyncio.timeout(15):
            return await console.send(content=content, file=attachment, nonce=nonce, allowed_mentions=discord.AllowedMentions.none())
    except (TimeoutError, discord.HTTPException, OSError):
        message = await _find_archive(console, content, trigger_id)
        if message is None:
            raise ActivityError("Le stockage de l’affiche est incertain. Aucun nouvel envoi automatique.") from None
        return message
    finally:
        attachment.close()
        attachment.fp.close()


async def store_artwork(console, image, creation_key):
    if console is None or not console.permissions_for(console.guild.me).attach_files:
        raise ActivityError("Le stockage Discord de l’affiche est indisponible.")
    trigger_id = int(creation_key.rsplit(":", 1)[-1])
    nonce = hashlib.sha256(f"{creation_key}:{image.digest}".encode()).hexdigest()[:24]
    content = f"{ARTWORK_MARKER} {nonce}"
    message = await _find_archive(console, content, trigger_id)
    if message is None:
        message = await _upload(console, content, image, nonce, trigger_id)
    if not message.pinned:
        try:
            async with asyncio.timeout(8):
                await message.pin(reason="Affiche persistante d’une sortie Evo")
        except (TimeoutError, discord.HTTPException, OSError):
            log.debug("activity artwork pin requires verification message_id=%s", message.id)
    async with asyncio.timeout(8):
        confirmed = await console.fetch_message(message.id)
    if (not confirmed.pinned or confirmed.channel.id != console.id or confirmed.author.id != console.guild.me.id
            or confirmed.content != content or not any(f.filename == IMAGE_FILENAME and f.size == len(image.image.data)
                                                       for f in confirmed.attachments)):
        raise ActivityError("Le stockage épinglé de l’affiche n’est pas confirmé. La sortie n’a pas été créée.")
    log.debug("activity artwork stored message_id=%s", message.id)
    return {"message_id": message.id, "channel_id": console.id, "sha256": image.digest,
            "size": len(image.image.data), "source": image.session_key[1] if image.requires_history else None,
            "archive": nonce}


async def load_artwork(console, saved):
    if console is None or console.id != saved["channel_id"]:
        raise ActivityError("Le salon où l’affiche est conservée est indisponible.")
    async with asyncio.timeout(15):
        message = await console.fetch_message(saved["message_id"])
        if (message.author.id != console.guild.me.id or message.channel.id != console.id
                or message.content != f"{ARTWORK_MARKER} {saved['archive']}"):
            raise ActivityError("L’origine de l’affiche enregistrée n’a pas pu être confirmée.")
        files = [item for item in message.attachments if item.filename == IMAGE_FILENAME
                 and item.size == saved["size"] and 0 < item.size <= 8 * 1024 ** 2]
        if len(files) != 1:
            raise ActivityError("Le fichier de l’affiche enregistrée est indisponible.")
        data = await files[0].read()
    if hashlib.sha256(data).hexdigest() != saved["sha256"]:
        raise ActivityError("L’affiche enregistrée a changé depuis sa confirmation.")
    return discord.File(BytesIO(data), filename=IMAGE_FILENAME)
