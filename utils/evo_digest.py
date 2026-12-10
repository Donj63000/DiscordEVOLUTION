from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from itertools import chain
import os
import re

import aiohttp
import discord

from utils.datetime_utils import PARIS
from utils.dofus_wiki import search_key
from utils.evo_config import EvoError, resolve_console_channel
from utils.evo_safety import ToolContext, clean, json_text

_MAX_BYTES = 9500
_MAX_CHANNELS = 150
_PER_CHANNEL = 100
_WORKERS = 4
_WINDOW_SECONDS = 15
_PRIORITY = re.compile(
    r"\b(?:annonce|important|rappel|maintenance|alerte|decision|modification|reglement|"
    r"recrutement|sortie|donjon|event|evenement|inscription|tournoi|report\w*|annul\w*|"
    r"confirme\w*|prevu\w*|rendez vous|ce soir|demain|\d{1,2} ?h(?: ?\d\d)?)\b"
)
_LINK = re.compile(r"(?i)\b(?:https?://|discord\.gg/)\S+|<[@#][!&]?\d+>")


def _text(value, limit):
    return _LINK.sub("[référence]", " ".join(clean(value, 4100).split()))[:limit]


def _excluded(guild):
    console = resolve_console_channel(guild)
    ids = {console.id} if console else set()
    for key in ("CHANNEL_CONSOLE_ID", "ENQUETE_CONSOLE_CHANNEL_ID"):
        value = os.getenv(key, "").strip()
        if value.isdecimal() and len(value) <= 20:
            ids.add(int(value))
    names = {"console", os.getenv("CHANNEL_CONSOLE", ""), os.getenv("CONSOLE_CHANNEL_NAME", "")}
    names.update(os.getenv("DEFENDER_LOG_CHANNEL_NAMES", "console,mod-logs,logs").split(","))
    return ids, {search_key(name) for name in names} - {""}


def _allowed(ctx, channel, excluded_ids, excluded_names):
    if channel.guild.id != ctx.guild.id:
        return False
    current = getattr(ctx.guild, "get_channel_or_thread", None)
    if current is not None and current(channel.id) is not channel:
        return False
    base = channel
    if isinstance(channel, discord.Thread):
        if channel.archived or channel.parent is None:
            return False
        if channel.is_private() and not (
            ctx.ephemeral and isinstance(ctx.channel, discord.Thread) and ctx.channel.is_private()
            and channel.id == ctx.channel.id and channel.parent_id == ctx.channel.parent_id
        ):
            return False
        base = channel.parent
    scope = {channel.id, base.id}
    if (base.guild.id != ctx.guild.id or scope & excluded_ids
            or any(search_key(c.name) in excluded_names for c in (channel, base))
            or getattr(base, "is_nsfw", lambda: False)()):
        return False
    if any(ids and scope.isdisjoint(ids) for ids in (ctx.config.channel_ids, ctx.config.history_channels)):
        return False
    rights = ["view_channel", "read_message_history"]
    if isinstance(base, (discord.VoiceChannel, discord.StageChannel)):
        rights.append("connect")
    member = ctx.guild.get_member(ctx.member.id)
    if member is None or member.bot or ctx.guild.me is None:
        return False
    subjects = [member, ctx.guild.me]
    if not ctx.ephemeral:
        subjects.append(ctx.guild.default_role)
        if any(getattr(rule, right, None) is False
               for rule in getattr(base, "overwrites", {}).values() for right in rights):
            return False
    for subject in subjects:
        perms = channel.permissions_for(subject)
        if not all(getattr(perms, right, False) for right in rights):
            return False
    return True


def digest_channels(ctx: ToolContext) -> list:
    ctx.check()
    excluded = _excluded(ctx.guild)
    fields = ("text_channels", "voice_channels", "stage_channels", "threads")
    channels = chain.from_iterable(getattr(ctx.guild, field, ()) for field in fields)
    visible = {}
    for channel in channels:
        try:
            if _allowed(ctx, channel, *excluded):
                visible[channel.id] = channel
        except discord.ClientException:
            continue
    return list(visible.values())


def digest_valid(ctx: ToolContext) -> bool:
    if not ctx.digest_channels:
        return True
    try:
        return ctx.digest_channels <= {c.id for c in digest_channels(ctx)}
    except (EvoError, discord.DiscordException):
        return False


def _select(channels, raw):
    label = raw.strip()
    if not label:
        return sorted(channels, key=lambda c: getattr(c, "last_message_id", None) or 0, reverse=True)
    match = re.fullmatch(r"<#([0-9]+)>|#?([0-9]+)", label)
    if match:
        identifier = match[1] or match[2]
        selected = [c for c in channels if str(c.id) == identifier]
    else:
        name = search_key(label)
        selected = [c for c in channels if name and search_key(c.name) == name]
    if len(selected) != 1:
        raise EvoError("Salon absent, ambigu ou non accessible ici. Indique sa mention exacte.")
    return selected


def _excerpt(ctx, channel, message, terms):
    if message.id == ctx.trigger_id or message.author.bot or getattr(message, "webhook_id", None):
        return None
    content = _text(message.content, 4000)
    if not content:
        return None
    author = _text(message.author.display_name, 40)
    label = _text(channel.name, 60)
    normalized = search_key(content)
    if terms and not terms.issubset((normalized + " " + search_key(author + " " + label)).split()):
        return None
    start = 0
    if terms and len(content) > 200:
        for token in re.finditer(r"\w+", content):
            if search_key(token[0]) in terms:
                start = max(0, token.start() - 60)
                break
    fragment = ("…" if start else "") + content[start:start+200]
    if len(content) > start + 200:
        fragment += "…"
    reactions = sum(r.count for r in getattr(message, "reactions", ()))
    score = (10 * bool(getattr(message, "pinned", False)) + min(reactions, 5)
             + 4 * bool(_PRIORITY.search(normalized)) + min(len(content) // 50, 2))
    row = {
        "salon": label, "auteur": author, "texte": fragment,
        "date": message.created_at.astimezone(PARIS).isoformat(timespec="minutes"),
        "source": f"https://discord.com/channels/{ctx.guild.id}/{channel.id}/{message.id}",
    }
    return score, message.id, row


async def _scan(ctx, channels, start, end, terms):
    queue = iter(channels[:_MAX_CHANNELS])
    excluded = _excluded(ctx.guild)
    results = {}
    errors = 0

    async def worker():
        nonlocal errors
        for channel in queue:
            count = 0
            candidates = []
            try:
                if not _allowed(ctx, channel, *excluded):
                    errors += 1
                    continue
                async with asyncio.timeout(5):
                    async for message in channel.history(
                        limit=_PER_CHANNEL, after=start, before=end, oldest_first=False,
                    ):
                        if start < message.created_at < end:
                            count += 1
                            entry = _excerpt(ctx, channel, message, terms)
                            if entry:
                                candidates.append(entry)
                candidates.sort(reverse=True, key=lambda x: x[:2])
                results[channel.id] = (count, candidates)
            except (discord.DiscordException, aiohttp.ClientError, OSError):
                errors += 1
            await asyncio.sleep(0)

    try:
        async with asyncio.timeout(_WINDOW_SECONDS), asyncio.TaskGroup() as group:
            for _ in range(min(_WORKERS, len(channels))):
                group.create_task(worker())
    except TimeoutError:
        pass
    return results, errors


def _sample(results, capacity):
    ranked = []
    for _, entries in results.values():
        dates = {}
        for score, identifier, row in entries:
            date = row["date"][:10]
            dates.setdefault(date, []).append((score, identifier, row))
        ordered = sorted((rank, -score, -identifier, row)
                         for batch in dates.values() for rank, (score, identifier, row) in enumerate(batch))
        ranked.extend((i, score, identifier, row) for i, (_, score, identifier, row) in enumerate(ordered))
    selected = []
    for _, _, _, row in sorted(ranked, key=lambda value: value[:3]):
        size = len(json_text(row).encode()) + 1
        if size <= capacity:
            selected.append(row)
            capacity -= size
        if capacity < 130:
            break
    return sorted(selected, key=lambda row: row["date"])


def _count(value, noun):
    return f"{value} {noun}{'s' if value > 1 else ''}"


async def guild_digest(ctx: ToolContext, jours=3, recherche="", salon="") -> dict:
    if (type(jours) is not int or not 1 <= jours <= 30 or not isinstance(recherche, str)
            or len(recherche) > 120 or not isinstance(salon, str) or len(salon) > 100):
        raise EvoError("Précise une période de 1 à 30 jours et des mots-clés courts.")
    terms = set(search_key(recherche).split())
    if recherche.strip() and not terms:
        raise EvoError("Précise au moins un mot-clé pour la recherche.")
    if not getattr(getattr(ctx.bot, "intents", None), "message_content", True):
        raise EvoError("La lecture du contenu des messages Discord est désactivée.")
    channels = _select(digest_channels(ctx), salon)
    if not channels:
        raise EvoError("Aucun salon ne permet cette lecture ici. Vérifie les droits et le périmètre d'historique.")
    if ctx.digest_report:
        raise EvoError("Un seul relevé des discussions est disponible par demande.")
    if ctx.ephemeral and isinstance(ctx.channel, discord.Thread) and ctx.channel.is_private():
        if any(c.id == ctx.channel.id for c in channels):
            ctx.digest_channels.add(ctx.channel.id)
            channels.sort(key=lambda c: c.id != ctx.channel.id)
    ctx.digest_report = "Relevé des discussions interrompu."
    await ctx.ensure_access()
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=jours)
    results, errors = await _scan(ctx, channels, start, end, terms)
    if not results:
        raise EvoError("La lecture des discussions a échoué. Impossible de conclure à une absence de messages.")
    ctx.digest_channels.update(results)
    await ctx.ensure_access()
    if not digest_valid(ctx):
        raise EvoError("L'accès aux discussions a changé. Synthèse interrompue.")
    examined = sum(count for count, _ in results.values())
    limited = sum(count >= _PER_CHANNEL for count, _ in results.values())
    coverage = {
        "debut": start.astimezone(PARIS).isoformat(timespec="minutes"),
        "fin": end.astimezone(PARIS).isoformat(timespec="minutes"),
        "salons_autorises": len(channels), "salons_lus": len(results),
        "salons_en_echec": errors, "salons_non_parcourus": len(channels) - errors - len(results),
        "salons_au_plafond": limited, "messages_lus": examined,
        "textes_correspondants": sum(len(entries) for _, entries in results.values()),
    }
    payload = {
        "couverture": coverage, "messages": [],
        "limites": (
            f"Échantillon de textes humains, {_PER_CHANNEL} messages récents maximum par salon. "
            "Fils publics actifs inclus. Seul le fil privé courant peut être lu en réponse éphémère. "
            "Hors MP, pièces jointes, espaces à limite d'âge, archives et journaux internes. "
            + ("Lecture limitée aux accès du demandeur et du bot." if ctx.ephemeral
               else "Salons publics uniquement pour cette réponse visible.")
        ),
    }
    rows = _sample(results, _MAX_BYTES - len(json_text(payload).encode()) - 72)
    for row in rows:
        ctx.source(row["source"])
    payload["messages"] = rows
    coverage["extraits"] = len(rows)
    coverage["salons_representes"] = len({row["source"].split("/")[-2] for row in rows})
    ctx.digest_report = (
        f"Sur {jours} j · salons et fils consultés {len(results)}/{len(channels)} · "
        f"{_count(examined, 'message')} · {_count(len(rows), 'extrait')}"
        + (f" de {_count(coverage['salons_representes'], 'salon')}" if rows else "")
        + (f" · plafond de {_PER_CHANNEL} atteint dans {_count(limited, 'salon')}" if limited else "")
        + ("" if ctx.ephemeral else " · périmètre public")
    )
    return payload
