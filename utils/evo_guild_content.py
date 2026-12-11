from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os

import aiohttp
import discord

from utils.dofus_wiki import search_key
from utils.evo_config import EvoError
from utils.evo_digest import _excluded, _select, _text as excerpt, digest_channels, digest_valid
from utils.evo_discord_info import _page, _pagination
from utils.evo_safety import clean, public_history


_ANNOUNCEMENT_LIMIT = 200


async def announcements(ctx, salon="", page=1):
    page = _page(page)
    if not getattr(getattr(ctx.bot, "intents", None), "message_content", True):
        raise EvoError("La lecture du contenu des annonces est désactivée.")
    await ctx.ensure_access()
    target = salon.strip() or os.getenv("ANNONCE_CHANNEL_ID") or os.getenv("ANNONCE_CHANNEL_NAME") or "annonces"
    channel = _select(digest_channels(ctx), target)[0]
    ctx.digest_channels.add(channel.id)
    await ctx.ensure_access()
    if not digest_valid(ctx):
        raise EvoError("La lecture du salon d'annonces n'est plus autorisée.")
    rows = []
    complete = True
    try:
        async with asyncio.timeout(8):
            async for message in channel.history(limit=_ANNOUNCEMENT_LIMIT + 1):
                if getattr(getattr(message, "channel", None), "id", None) != channel.id:
                    raise EvoError("Discord a renvoyé un message hors du salon demandé.")
                if len(rows) == _ANNOUNCEMENT_LIMIT:
                    complete = False
                    break
                parts = [message.content]
                for embed in getattr(message, "embeds", ()):
                    parts.extend((embed.title, embed.description))
                    for field in embed.fields:
                        parts.extend((field.name, field.value))
                content = excerpt(" ".join(str(part) for part in parts if part), 501)
                rows.append({"id": str(message.id), "auteur": clean(message.author.display_name, 80),
                             "texte": content[:500], "texte_tronque": len(content) > 500,
                             "pieces_jointes": len(getattr(message, "attachments", ())),
                             "source": f"https://discord.com/channels/{ctx.guild.id}/{channel.id}/{message.id}"})
    except (discord.DiscordException, aiohttp.ClientError, OSError, TimeoutError):
        if not rows:
            raise EvoError("Lecture des annonces interrompue avant le premier résultat.") from None
        complete = False
    await ctx.ensure_access()
    if not digest_valid(ctx):
        raise EvoError("L'accès aux annonces a changé.")
    selected, pagination = _pagination(rows, page, 8, complete)
    for row in selected:
        ctx.source(row["source"])
    return {"annonces": selected, "salon": {"id": str(channel.id), "nom": clean(channel.name, 100)},
            **pagination, "verification_complete": complete, "source_donnees": "api_discord",
            "portee": "Messages publiés dans ce salon, y compris les annonces en embed.",
            "limites": [] if complete else [f"Lecture interrompue ou limitée aux {_ANNOUNCEMENT_LIMIT} derniers messages."]}


def _activity_visible(ctx, channel):
    if channel is None or channel.guild.id != ctx.guild.id:
        return False
    ids, names = _excluded(ctx.guild)
    parent = channel.parent if isinstance(channel, discord.Thread) else channel
    if not parent or any(c.id in ids or search_key(c.name) in names for c in (channel, parent)):
        return False
    return ((ctx.ephemeral or public_history(channel, ctx.guild))
            and all(channel.permissions_for(who).read_message_history for who in (ctx.member, ctx.guild.me))
            and ctx.readable_here(channel))


def activities_valid(ctx):
    return all(_activity_visible(ctx, ctx.guild.get_channel(cid))
               for cid in getattr(ctx, "_activity_sources", ()))


def _published(ctx):
    cog = ctx.bot.get_cog("ActiviteCog")
    if cog is None or not getattr(cog, "initialized", False):
        raise EvoError("Le calendrier des activités n'est pas encore disponible.")
    for key, event in cog.events_for_guild(ctx.guild.id).items():
        if event.get("cancelled") or not event.get("message_id"):
            continue
        try:
            channel = ctx.guild.get_channel(int(event.get("channel_id") or 0))
            starts = datetime.fromisoformat(event["starts_at"])
        except (ValueError, KeyError, TypeError):
            continue
        if starts.tzinfo is not None and _activity_visible(ctx, channel):
            yield str(key), event, channel, starts


def _track(ctx, channel, event):
    if not hasattr(ctx, "_activity_sources"):
        ctx._activity_sources = set()
    ctx._activity_sources.add(channel.id)
    return ctx.source(f"https://discord.com/channels/{ctx.guild.id}/{channel.id}/{event['message_id']}")


def _roster(event):
    raw = event.get("participants", [])
    if not isinstance(raw, (list, tuple)):
        return [], False
    valid = (str(value) for value in raw if type(value) in (str, int))
    identifiers = list(dict.fromkeys(int(value) for value in valid if 0 < len(value) <= 20
                                     and value.isascii() and value.isdigit() and 0 < int(value) < 2 ** 64))
    return identifiers, len(raw) == len(identifiers)


async def activities(ctx, recherche, jours, page=1):
    page = _page(page)
    if type(jours) is not int or not 1 <= jours <= 365:
        raise EvoError("Choisis un nombre de jours entre 1 et 365.")
    await ctx.ensure_access()
    start = datetime.now(timezone.utc)
    end = start + timedelta(days=jours)
    key = search_key(recherche)
    entries = [item for item in _published(ctx) if start <= item[3] <= end
               and key in search_key(item[1].get("titre", ""))]
    selected, pagination = _pagination(sorted(entries, key=lambda x: (x[3], x[0])), page, 8, True)
    rows = []
    for identifier, event, channel, begins in selected:
        participants, valid = _roster(event)
        creator = ctx.guild.get_member(int(event.get("creator_id") or 0))
        capacity = event.get("capacity", 8)
        capacity = capacity if type(capacity) is int and capacity >= 0 else None
        people = [clean(member.display_name, 100) for uid in participants[:12]
                  if (member := ctx.guild.get_member(uid)) is not None]
        rows.append({"identifiant": identifier, "titre": clean(event.get("titre"), 120),
                     "date": begins.isoformat(), "description": clean(event.get("description"), 300),
                     "createur": clean(creator.display_name, 100) if creator else "non renseigné",
                     "inscrits": len(participants) if valid else None, "capacite": capacity,
                     "places_restantes": max(0, capacity - len(participants)) if capacity is not None and valid else None,
                     "deja_inscrit": ctx.member.id in participants, "membres": people,
                     "liste_inscrits_complete": valid and len(people) == len(participants),
                     "source": _track(ctx, channel, event)})
    return {"activites": rows, "horizon_jours": jours, "verification_complete": True, **pagination,
            "note": "Calendrier du bot : activités publiées. Pour le détail des inscrits, utilise inscriptions_activite."}


async def activity_members(ctx, activite, page=1):
    page = _page(page)
    await ctx.ensure_access()
    entries = list(_published(ctx))
    query = search_key(activite)
    found = ([row for row in entries if row[0] == activite]
             or [row for row in entries if query and search_key(row[1].get("titre")) == query])
    if len(found) != 1:
        return {"statut": "ambigu" if found else "introuvable",
                "a_preciser": [{"id": row[0], "nom": clean(row[1].get("titre"), 120)} for row in found[:20]],
                "message": "Précise l'identifiant d'une activité publiée accessible."}
    identifier, event, channel, _ = found[0]
    participants, complete = _roster(event)
    rows = []
    for uid in participants:
        member = ctx.guild.get_member(uid)
        rows.append({"id": str(uid), "nom": clean(member.display_name, 100) if member else None})
    selected, pagination = _pagination(rows, page, 25, complete)
    return {"activite": {"id": identifier, "nom": clean(event.get("titre"), 120)},
            "membres": selected, "verification_complete": complete, **pagination,
            "source": _track(ctx, channel, event), "source_donnees": "inscriptions_du_calendrier",
            "limites": [] if complete else ["Certaines inscriptions du calendrier sont illisibles."]}
