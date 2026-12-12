"""Je récupère uniquement l'avatar du membre Discord désigné dans la guilde."""

from __future__ import annotations

import asyncio
import logging
import re

import aiohttp
import discord

from utils.evo_config import EvoError
from utils.evo_entity_resolver import entity_names, identifier
from utils.evo_image_transport import (
    MAX_IMAGE_BYTES, MAX_IMAGE_EDGE, ImageInput, _read_limited, normalize_image,
)

log = logging.getLogger(__name__)


def _current_member(ctx, member) -> discord.Member:
    current = ctx.guild.get_member(member.id) if member is not None else None
    if (current is None or current.bot
            or getattr(member, "guild", ctx.guild).id != ctx.guild.id
            or getattr(current, "guild", ctx.guild).id != ctx.guild.id):
        log.debug("evo avatar member unavailable guild_id=%s", ctx.guild.id)
        raise EvoError("Mentionne un membre actuel de ce serveur pour utiliser son avatar Discord.")
    return current


def resolve_avatar_member(ctx, target: str) -> discord.Member:
    """Je distingue les mentions des pseudos et refuse toute correspondance approximative."""
    ctx.check()
    value = target.strip() if isinstance(target, str) else ""
    if value.casefold() == "moi":
        member = ctx.member
    elif value.startswith("<@"):
        member = ctx.guild.get_member(identifier(value, "membre"))
    else:
        if getattr(ctx.guild, "chunked", True) is False:
            log.debug("evo avatar incomplete directory guild_id=%s", ctx.guild.id)
            raise EvoError("L’annuaire est incomplet. Mentionne directement le membre concerné.")
        name = value.removeprefix("@").casefold()
        matches = [candidate for candidate in ctx.guild.members
                   if not candidate.bot and any(alias.casefold() == name
                                                for alias in entity_names(candidate, "membre"))]
        if len(matches) > 1:
            log.debug("evo avatar ambiguous name guild_id=%s count=%d", ctx.guild.id, len(matches))
            raise EvoError("Plusieurs membres portent ce nom. Mentionne le membre dont tu veux l’avatar.")
        member = matches[0] if matches else None
    current = _current_member(ctx, member)
    log.debug("evo avatar resolved guild_id=%s member_id=%s", ctx.guild.id, current.id)
    return current


def _avatar_url(member: discord.Member, guild_id: int) -> str:
    """Je vérifie la provenance et le propriétaire du PNG fixe produit par discord.py."""
    guild_avatar = getattr(member, "guild_avatar", None)
    asset = guild_avatar or getattr(member, "avatar", None)
    if asset is None:
        log.debug("evo avatar default only guild_id=%s member_id=%s", guild_id, member.id)
        raise EvoError("Ce membre utilise l’avatar Discord par défaut. Joins une image à ta demande.")
    directory = (f"guilds/{guild_id}/users/{member.id}/avatars" if guild_avatar
                 else f"avatars/{member.id}")
    try:
        url = asset.replace(format="png", size=MAX_IMAGE_EDGE).url
        if (re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", asset.key)
                and url == f"https://cdn.discordapp.com/{directory}/{asset.key}.png?size={MAX_IMAGE_EDGE}"):
            return url
    except (AttributeError, TypeError, ValueError):
        pass
    log.debug("evo avatar invalid asset guild_id=%s member_id=%s", guild_id, member.id)
    raise EvoError("L’avatar Discord de ce membre est invalide. Joins une image à ta demande.")


async def read_avatar(ctx, member: discord.Member) -> ImageInput:
    """Je limite le téléchargement et revérifie le membre après la préparation de son avatar."""
    await ctx.ensure_access()
    current = _current_member(ctx, member)
    url = _avatar_url(current, ctx.guild.id)
    try:
        async with asyncio.timeout(25):
            session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25, connect=7))
            try:
                async with session.get(url, allow_redirects=False) as response:
                    if response.status != 200:
                        raise EvoError("L’avatar Discord n’est plus disponible. Joins une image à ta demande.")
                    body = await _read_limited(response, MAX_IMAGE_BYTES)
            finally:
                await session.close()
        image = await normalize_image(body, "avatar-discord.png")
    except (EvoError, aiohttp.ClientError, OSError, TimeoutError) as exc:
        log.debug("evo avatar read failed guild_id=%s member_id=%s error=%s",
                  ctx.guild.id, member.id, type(exc).__name__)
        if isinstance(exc, EvoError):
            raise
        raise EvoError("Le téléchargement de l’avatar Discord a échoué. Réessaie dans un instant.") from None
    await ctx.ensure_access()
    if _avatar_url(_current_member(ctx, member), ctx.guild.id) != url:
        log.debug("evo avatar changed guild_id=%s member_id=%s", ctx.guild.id, member.id)
        raise EvoError("L’avatar Discord a changé pendant sa préparation. Renvoie ta demande.")
    log.debug("evo avatar ready guild_id=%s member_id=%s bytes=%s",
              ctx.guild.id, member.id, len(image.data))
    return image
