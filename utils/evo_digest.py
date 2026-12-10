from __future__ import annotations

import asyncio
from collections import deque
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
_PAGE_SIZE = 100
_PER_CHANNEL = 500
_WORKERS = 4
_WINDOW_SECONDS = 15
_PRIORITY = re.compile(
    r"\b(?:annonce|important|rappel|maintenance|alerte|decision|modification|reglement|"
    r"recrutement|sortie|donjon|event|evenement|inscription|tournoi|report\w*|annul\w*|"
    r"confirme\w*|prevu\w*|rendez vous|ce soir|demain|\d{1,2} ?h(?: ?\d\d)?)\b"
)
_LINK = re.compile(r"(?i)\b(?:https?://|discord\.gg/)\S+|<[@#][!&]?\d+>")
_MESSAGE_LINK = re.compile(
    r"https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/channels/"
    r"([0-9]{1,20})/([0-9]{1,20})/([0-9]{1,20})/?"
)


def _text(value, limit):
    return _LINK.sub("[référence]", " ".join(clean(value, 4100).split()))[:limit]


def _fragment(content, terms, length):
    start = 0
    if terms and len(content) > length:
        for token in re.finditer(r"\w+", content):
            if search_key(token[0]) in terms:
                start = max(0, token.start() - 60)
                break
    fragment = ("…" if start else "") + content[start:start+length]
    return fragment + ("…" if len(content) > start + length else "")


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
    fragment = _fragment(content, terms, 600 if terms else 200)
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
    queue = deque((channel, end, _PER_CHANNEL) for channel in channels[:_MAX_CHANNELS])
    excluded = _excluded(ctx.guild)
    results = {}
    failures, complete, capped = set(), set(), set()

    async def worker():
        while queue:
            channel, before, remaining = queue.popleft()
            count, candidates = results.get(channel.id, (0, []))
            received, oldest = 0, None
            limit = min(_PAGE_SIZE, remaining)
            try:
                if not _allowed(ctx, channel, *excluded):
                    failures.add(channel.id)
                    continue
                async with asyncio.timeout(5):
                    async for message in channel.history(
                        limit=limit, after=start, before=before, oldest_first=False,
                    ):
                        if isinstance(before, discord.Object) and message.id >= before.id:
                            raise discord.ClientException("Pagination de l'historique incohérente.")
                        received += 1
                        oldest = message.id if oldest is None else min(oldest, message.id)
                        if start < message.created_at < end:
                            count += 1
                            entry = _excerpt(ctx, channel, message, terms)
                            if entry:
                                candidates.append(entry)
                            results[channel.id] = (count, candidates)
                results[channel.id] = (count, candidates)
                if received < limit:
                    complete.add(channel.id)
                elif received >= remaining:
                    capped.add(channel.id)
                else:
                    queue.append((channel, discord.Object(id=oldest), remaining - received))
            except (discord.DiscordException, aiohttp.ClientError, OSError):
                failures.add(channel.id)
            await asyncio.sleep(0)

    try:
        async with asyncio.timeout(_WINDOW_SECONDS), asyncio.TaskGroup() as group:
            for _ in range(min(_WORKERS, len(channels))):
                group.create_task(worker())
    except TimeoutError:
        pass
    for _, candidates in results.values():
        candidates.sort(reverse=True, key=lambda x: x[:2])
    return results, failures, complete, capped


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
    if (type(jours) is not int or not 1 <= jours <= 365 or not isinstance(recherche, str)
            or len(recherche) > 120 or not isinstance(salon, str) or len(salon) > 100):
        raise EvoError("Précise une période de 1 à 365 jours et des mots-clés courts.")
    if jours > 30 and not (recherche.strip() or salon.strip()):
        raise EvoError("Au-delà de 30 jours, précise un salon ou des mots-clés à rechercher.")
    terms = set(search_key(recherche).split())
    if recherche.strip() and not terms:
        raise EvoError("Précise au moins un mot-clé pour la recherche.")
    if not getattr(getattr(ctx.bot, "intents", None), "message_content", True):
        raise EvoError("La lecture du contenu des messages Discord est désactivée.")
    channels = _select(digest_channels(ctx), salon)
    if not channels:
        raise EvoError("Aucun salon ne permet cette lecture ici. Vérifie les droits et le périmètre d'historique.")
    if getattr(ctx, "_digest_collected", False):
        raise EvoError("Un seul relevé des discussions est disponible par demande.")
    if ctx.ephemeral and isinstance(ctx.channel, discord.Thread) and ctx.channel.is_private():
        if any(c.id == ctx.channel.id for c in channels):
            ctx.digest_channels.add(ctx.channel.id)
            channels.sort(key=lambda c: c.id != ctx.channel.id)
    ctx._digest_collected = True
    ctx.digest_report = "Relevé des discussions interrompu."
    await ctx.ensure_access()
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=jours)
    results, failures, complete, capped = await _scan(ctx, channels, start, end, terms)
    if not results:
        raise EvoError("La lecture des discussions a échoué. Impossible de conclure à une absence de messages.")
    ctx.digest_channels.update(results)
    await ctx.ensure_access()
    if not digest_valid(ctx):
        raise EvoError("L'accès aux discussions a changé. Synthèse interrompue.")
    examined = sum(count for count, _ in results.values())
    limited = len(capped)
    read = set(results)
    errors = len(failures - read)
    partial = len(read - complete)
    coverage = {
        "debut": start.astimezone(PARIS).isoformat(timespec="minutes"),
        "fin": end.astimezone(PARIS).isoformat(timespec="minutes"),
        "salons_autorises": len(channels), "salons_lus": len(results),
        "salons_en_echec": errors, "salons_non_parcourus": len(channels) - errors - len(results),
        "salons_partiels": partial, "salons_en_echec_partiel": len(failures & read),
        "parcours_complet": len(complete) == len(channels),
        "salons_au_plafond": limited, "messages_lus": examined,
        "textes_correspondants": sum(len(entries) for _, entries in results.values()),
    }
    payload = {
        "couverture": coverage, "messages": [],
        "limites": (
            f"Échantillon de textes humains, jusqu'à {_PER_CHANNEL} messages par salon "
            f"en pages de {_PAGE_SIZE}, dans la période demandée. "
            "Fils publics actifs inclus. Seul le fil privé courant peut être lu en réponse éphémère. "
            "Hors MP, pièces jointes, espaces à limite d'âge, archives et journaux internes. "
            "Un parcours partiel ou un extrait absent ne prouve pas l'absence de l'information. "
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
        + (" · parcours incomplet : aucune conclusion d'absence possible"
           if not coverage["parcours_complet"] else "")
        + ("" if ctx.ephemeral else " · périmètre public")
    )
    return payload


def _snowflake(value):
    if type(value) is not int and not (isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value)):
        raise ValueError("Identifiant Discord invalide")
    value = int(value)
    if not 0 < value < 2**64:
        raise ValueError("Identifiant Discord invalide")
    return value


def _search_row(ctx, channels, raw, start, end, minimum, maximum):
    identifier = _snowflake(raw["id"])
    channel = channels[_snowflake(raw["channel_id"])]
    if _snowflake(raw.get("guild_id", ctx.guild.id)) != ctx.guild.id or not minimum < identifier < maximum:
        raise ValueError("Message hors périmètre")
    author = raw["author"]
    author_id = _snowflake(author["id"])
    if (not isinstance(raw["content"], str) or not isinstance(raw["timestamp"], str)
            or not isinstance(author["username"], str) or not author["username"].strip()
            or author.get("global_name") is not None and not isinstance(author["global_name"], str)
            or type(author.get("bot", False)) is not bool):
        raise ValueError("Message incomplet")
    created = datetime.fromisoformat(raw["timestamp"])
    if created.tzinfo is None or not start < created < end:
        raise ValueError("Date hors périmètre")
    if raw.get("webhook_id") is not None:
        _snowflake(raw["webhook_id"])
    member = ctx.guild.get_member(author_id)
    name = member.display_name if member else author.get("global_name") or author["username"]
    return {
        "salon": _text(channel.name, 60).encode()[:60].decode("utf-8", errors="ignore"),
        "auteur": _text(name, 40).encode()[:40].decode("utf-8", errors="ignore"),
        "texte": "", "texte_tronque": False,
        "date": created.astimezone(PARIS).isoformat(timespec="minutes"),
        "source": f"https://discord.com/channels/{ctx.guild.id}/{channel.id}/{identifier}",
    }, _text(raw["content"], 4000)


async def search_discord_messages(ctx: ToolContext, recherche, salon="", jours=30, page=1) -> dict:
    if (not isinstance(recherche, str) or not 1 <= len(recherche) <= 120
            or not search_key(recherche) or not isinstance(salon, str) or len(salon) > 100
            or type(jours) is not int or not 1 <= jours <= 365
            or type(page) is not int or not 1 <= page <= 400):
        raise EvoError("Précise des mots-clés courts, 1 à 365 jours et une page de 1 à 400.")
    channels = _select(digest_channels(ctx), salon)
    if not channels:
        raise EvoError("Aucun salon ne permet cette recherche ici. Vérifie les droits et le périmètre d'historique.")
    if not getattr(getattr(ctx.bot, "intents", None), "message_content", True):
        raise EvoError("La lecture du contenu des messages Discord est désactivée.")
    selected = {channel.id: channel for channel in channels[:500]}
    ctx.digest_channels.update(selected)
    await ctx.ensure_access()
    if not digest_valid(ctx):
        raise EvoError("L'accès aux discussions a changé. Recherche interrompue.")

    async def fallback(reason):
        if page != 1:
            raise EvoError("Cette page de recherche Discord est indisponible. Réessaie la page 1 ou un lien de message précis.")
        result = await guild_digest(ctx, jours=jours, recherche=recherche, salon=salon)
        result.update(mode="historique_limite", page=1, suite=False, total_estime=None)
        result["couverture"]["parcours_complet"] = False
        result["couverture"]["repli"] = reason
        result["limites"] = (
            f"Recherche native indisponible : repli partiel, textes humains des {_PER_CHANNEL} derniers messages "
            "par salon autorisé dans la période demandée. Fils actifs seulement ; hors archives, MP et pièces jointes. "
            "Aucun résultat ne prouve l'absence de l'information."
        )
        ctx.digest_report += " · recherche partielle dans l'historique récent : aucune conclusion d'absence possible"
        return result

    request = getattr(getattr(ctx.bot, "http", None), "request", None)
    if not callable(request):
        return await fallback("recherche_non_disponible")
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=jours)
    minimum = discord.utils.time_snowflake(start, high=True)
    maximum = discord.utils.time_snowflake(end, high=False)
    offset = (page - 1) * 25
    params = {
        "content": clean(recherche, 120).strip(), "channel_id": [str(identifier) for identifier in selected],
        "min_id": str(minimum), "max_id": str(maximum), "limit": 25, "offset": offset,
        "sort_by": "timestamp", "sort_order": "desc", "include_nsfw": "false",
    }
    try:
        async with asyncio.timeout(5):
            data = await request(discord.http.Route("GET", "/guilds/{guild_id}/messages/search", guild_id=ctx.guild.id),
                                 params=params)
    except discord.HTTPException as exc:
        if exc.status in {403, 404, 405, 501}:
            return await fallback("recherche_non_disponible")
        raise EvoError("La recherche Discord a échoué. Impossible de conclure à une absence de messages.") from None
    except NotImplementedError:
        return await fallback("recherche_non_disponible")
    except (discord.DiscordException, aiohttp.ClientError, OSError):
        raise EvoError("La recherche Discord a échoué. Impossible de conclure à une absence de messages.") from None
    if isinstance(data, dict) and data.get("code") == 110000:
        return await fallback("indexation_non_prete")
    rows, contents, seen = [], [], set()
    try:
        if not isinstance(data, dict):
            raise ValueError("Réponse invalide")
        total, groups = data["total_results"], data["messages"]
        indexing = data.get("doing_deep_historical_index")
        if (type(total) is not int or not 0 <= total < 2**64 or not isinstance(groups, list) or len(groups) > 25
                or indexing is not None and type(indexing) is not bool):
            raise ValueError("Page invalide")
        for group in groups:
            if not isinstance(group, list) or not 1 <= len(group) <= 25:
                raise ValueError("Groupe invalide")
            for raw in group:
                if not isinstance(raw, dict) or type(raw.get("hit", True)) is not bool:
                    raise ValueError("Message invalide")
                if not raw.get("hit", True):
                    continue
                row, content = _search_row(ctx, selected, raw, start, end, minimum, maximum)
                if row["source"] not in seen and int(row["source"].rsplit("/", 1)[1]) != ctx.trigger_id:
                    seen.add(row["source"])
                    rows.append(row)
                    contents.append(content)
        if len(rows) > 25:
            raise ValueError("Page trop grande")
    except (KeyError, TypeError, ValueError, OverflowError):
        raise EvoError("Les résultats Discord ne correspondent pas au périmètre demandé ou sont incomplets. Recherche interrompue.") from None
    await ctx.ensure_access()
    if not digest_valid(ctx):
        raise EvoError("L'accès aux discussions a changé. Recherche interrompue.")
    partial = len(channels) > len(selected) or indexing is not False or page > 1 or total != len(rows)
    result = {
        "mode": "recherche_native", "page": page, "taille_page": 25, "total_estime": total,
        "suite": page < 400 and total > offset + 25,
        "couverture": {
            "debut": start.astimezone(PARIS).isoformat(timespec="minutes"),
            "fin": end.astimezone(PARIS).isoformat(timespec="minutes"),
            "salons_autorises": len(channels), "salons_interroges": len(selected),
            "indexation_en_cours": indexing, "parcours_complet": not partial,
            "pagination_limitee": total > 10000,
        },
        "messages": rows,
        "limites": "Page de résultats de l'index Discord. Le total est estimé et peut varier. "
                   "Salons et fils actifs autorisés uniquement ; hors archives, MP, espaces à limite d'âge et journaux internes. "
                   "Un parcours partiel ou une page vide ne prouve pas l'absence de l'information. "
                   "Extraits abrégés ; utilise le lien source pour lire un message précis.",
    }
    capacity = max(0, (_MAX_BYTES - len(json_text(result).encode()) - 3 * len(rows)) // max(1, len(rows)))
    terms = set(search_key(recherche).split())
    for row, content in zip(rows, contents):
        fragment = _fragment(content, terms, 600)
        low, high = 0, len(fragment)
        while low < high:
            middle = (low + high + 1) // 2
            if len(json_text(fragment[:middle]).encode()) - 2 <= capacity:
                low = middle
            else:
                high = middle - 1
        row["texte"] = fragment[:low] + ("…" if low < len(fragment) else "")
        row["texte_tronque"] = row["texte"] != content
        ctx.source(row["source"])
    ctx.digest_report = (
        f"Recherche Discord · page {page} · {_count(len(rows), 'message')} · {total} résultats estimés"
        + (" · parcours partiel : aucune conclusion d'absence possible" if partial else "")
        + ("" if ctx.ephemeral else " · périmètre public")
    )
    return result


async def read_discord_message(ctx: ToolContext, lien: str) -> dict:
    ctx.check()
    match = _MESSAGE_LINK.fullmatch(lien.strip()) if isinstance(lien, str) and len(lien) <= 200 else None
    if not match or any(not 0 < int(value) < 2**64 for value in match.groups()):
        raise EvoError("Indique un lien Discord complet vers un message du serveur.")
    guild_id, channel_id, message_id = map(int, match.groups())
    if guild_id != ctx.guild.id:
        raise EvoError("Ce message n'appartient pas au serveur configuré.")
    channel = next((c for c in digest_channels(ctx) if c.id == channel_id), None)
    if channel is None:
        raise EvoError("Salon absent ou non accessible dans le périmètre de cette réponse.")
    if not getattr(getattr(ctx.bot, "intents", None), "message_content", True):
        raise EvoError("La lecture du contenu des messages Discord est désactivée.")
    ctx.digest_channels.add(channel.id)
    await ctx.ensure_access()
    try:
        async with asyncio.timeout(5):
            message = await channel.fetch_message(message_id)
    except discord.NotFound:
        raise EvoError("Ce message est introuvable ou a été supprimé.") from None
    except (discord.DiscordException, aiohttp.ClientError, OSError):
        raise EvoError("La lecture de ce message a échoué. Son contenu n'est pas confirmé.") from None
    await ctx.ensure_access()
    if not digest_valid(ctx):
        raise EvoError("L'accès au message a changé. Lecture interrompue.")
    if message.id != message_id or getattr(getattr(message, "channel", channel), "id", None) != channel.id:
        raise EvoError("Le message reçu ne correspond pas au lien demandé.")
    sections = [message.content]
    for embed in getattr(message, "embeds", ())[:10]:
        sections.extend((embed.title, embed.description))
        for field in embed.fields[:25]:
            sections.extend((field.name, field.value))
    content = _text("\n".join(str(section) for section in sections if section), 4001)
    source = f"https://discord.com/channels/{ctx.guild.id}/{channel.id}/{message.id}"
    row = {
        "salon": _text(channel.name, 60), "auteur": _text(message.author.display_name, 60),
        "texte": content[:4000], "texte_tronque": len(content) > 4000,
        "date": message.created_at.astimezone(PARIS).isoformat(timespec="minutes"),
        "source": source, "pieces_jointes": len(getattr(message, "attachments", ())),
    }
    ctx.source(source)
    ctx.digest_report = "Message Discord précis consulté" + ("" if ctx.ephemeral else " · périmètre public")
    return {
        "messages": [row],
        "limites": "Lecture du message demandé, sans limite d'ancienneté. Texte et embeds limités à 4000 caractères. "
                   "Liens et mentions neutralisés ; pièces jointes non téléchargées. "
                   "Un texte vide ne signifie pas que le message ne contient aucun autre média.",
    }
