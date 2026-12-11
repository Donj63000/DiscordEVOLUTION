from __future__ import annotations

import asyncio
from copy import copy
from dataclasses import dataclass
from datetime import datetime
import hashlib
import time

import aiohttp
import discord

from utils.dofus_wiki import search_key
from utils.evo_config import EvoError, resolve_console_channel
from utils.evo_entity_resolver import entity_names, identifier as _identifier, resolve_entities
from utils.evo_safety import clean, json_text

READ_TIMEOUT = 10
CALL_TIMEOUT = 4
MEMBER_SCAN_LIMIT = 5000
MEMBER_PAGE_SIZE = 25
ROLE_PAGE_SIZE = 25
CHANNEL_PAGE_SIZE = 20
_API_ERRORS = (discord.HTTPException, discord.ClientException, aiohttp.ClientError, TimeoutError, OSError)


@dataclass
class _Data:
    value: object
    fresh: bool
    complete: bool = True
    reason: str = ""


def _metadata(*items):
    cached = any(not item.fresh for item in items)
    complete = all(item.complete and item.fresh for item in items)
    return {
        "source_donnees": "api_discord" if not cached else "cache_discord_ou_mixte",
        "cache_utilise": cached,
        "verification_complete": complete,
        "fraicheur": "Lecture Discord effectuée pour cette demande." if not cached else
        "Le cache contient des données dont l'actualité n'a pas pu être confirmée.",
        "limites": list(dict.fromkeys(item.reason for item in items if item.reason)),
    }


def _page(value):
    if type(value) is not int or not 1 <= value <= 1000:
        raise EvoError("La page doit être comprise entre 1 et 1000.")
    return value


def _text(value):
    if not isinstance(value, str) or len(value) > 120:
        raise EvoError("La recherche doit contenir au plus 120 caractères.")
    return value.strip()


def _identity(item):
    return {"id": str(item.id), "nom": clean(getattr(item, "name", ""), 100)}


def _member_row(member):
    return {
        "id": str(member.id), "nom": clean(getattr(member, "display_name", member.name), 100),
        "nom_utilisateur": clean(member.name, 100), "reference": f"<@{member.id}>",
        "bot": bool(getattr(member, "bot", False)),
    }


def _role_ids(member):
    raw = getattr(member, "_roles", None)
    if raw is not None:
        return {int(identifier) for identifier in raw}
    return {int(role.id) for role in getattr(member, "roles", ())}


def _date(value):
    return value.isoformat() if isinstance(value, datetime) else None


def _role_row(role):
    colour = getattr(role, "colour", None)
    colour_value = getattr(colour, "value", 0)
    return {
        **_identity(role), "position": getattr(role, "position", None),
        "couleur": f"#{colour_value:06x}" if type(colour_value) is int and colour_value else None,
        "integration": bool(getattr(role, "managed", False)),
        "mentionnable": bool(getattr(role, "mentionable", False)),
    }


def _matches(item, query, kind):
    if not query:
        return True
    identifier = _identifier(query, kind)
    if identifier is not None:
        return item.id == identifier
    key = search_key(query.lstrip("@#"))
    return bool(key and any(key in search_key(name) for name in entity_names(item, kind)))


def _filter(items, query, kind):
    items = list(items)
    matches = [item for item in items if _matches(item, query, kind)]
    return matches or list(resolve_entities(items, query, kind).candidates)


def _pagination(rows, page, size, complete):
    start = (page - 1) * size
    has_more = start + size < len(rows)
    return rows[start:start + size], {
        "page": page, "taille_page": size, "suite": has_more,
        "page_suivante": page + 1 if has_more else None,
        "total": len(rows) if complete else None, "nombre_observe": len(rows),
    }


def _cached_channel(ctx, identifier):
    getter = getattr(ctx.guild, "get_channel_or_thread", None)
    channel = getter(identifier) if callable(getter) else ctx.guild.get_channel(identifier)
    return channel or (ctx.channel if ctx.channel.id == identifier else None)


def _protected(channel, console):
    protected = {console.id, getattr(console, "category_id", None)} if console else set()
    protected.discard(None)
    return bool({channel.id, getattr(channel, "parent_id", None)} & protected)


def _publicly_visible(channel):
    parent = channel.parent if isinstance(channel, discord.Thread) else channel
    flag = discord.Permissions(view_channel=True).value
    return (parent is not None and channel.permissions_for(channel.guild.default_role).view_channel
            and not any(getattr(rule, "deny", 0) & flag for rule in getattr(parent, "_overwrites", ()))
            and not any(rule.view_channel is False for rule in getattr(parent, "overwrites", {}).values()))


def _channel_guard(ctx, identifier):
    channel = _cached_channel(ctx, identifier)
    actor = ctx.guild.get_member(ctx.member.id)
    bot = ctx.guild.me
    if channel is None or actor is None or bot is None:
        return None
    if getattr(getattr(channel, "guild", None), "id", None) != ctx.guild.id:
        return None
    console = resolve_console_channel(ctx.guild)
    if _protected(channel, console):
        return None
    parent = channel.parent if isinstance(channel, discord.Thread) else channel
    if parent is None:
        return None
    try:
        if not all(channel.permissions_for(subject).view_channel for subject in (actor, bot)):
            return None
        if not ctx.ephemeral and identifier != ctx.channel.id:
            if isinstance(channel, discord.Thread) and channel.is_private():
                return None
            if not _publicly_visible(channel):
                return None
    except (discord.ClientException, AttributeError):
        return None
    overwrites = tuple(sorted(
        (target.id, overwrite.pair()[0].value, overwrite.pair()[1].value)
        for target, overwrite in getattr(parent, "overwrites", {}).items()
    ))
    role_permissions = tuple(sorted(
        (role.id, role.permissions.value) for role in getattr(ctx.guild, "roles", ())
    ))
    participants = tuple(sorted(member.id for member in channel.members)) if isinstance(channel, discord.Thread) else ()
    return (ctx.guild.id, ctx.member.id, bool(ctx.ephemeral), getattr(ctx.guild, "owner_id", None),
            tuple(sorted(_role_ids(actor))), tuple(sorted(_role_ids(bot))), role_permissions, overwrites,
            getattr(channel, "parent_id", None), getattr(channel, "category_id", None), participants)


def _register_channels(ctx, channels):
    registry = getattr(ctx, "_native_read_channels", None)
    if registry is None:
        registry = {}
        ctx._native_read_channels = registry
    for channel in channels:
        state = _channel_guard(ctx, channel.id)
        if channel.id in registry and registry[channel.id] != state:
            registry[channel.id] = None
        else:
            registry[channel.id] = state


def native_reads_valid(ctx):
    if getattr(ctx, "_activity_sources", None):
        from utils.evo_guild_content import activities_valid

        if not activities_valid(ctx):
            return False
    for identifier, original in getattr(ctx, "_native_read_channels", {}).items():
        if original is None or _channel_guard(ctx, identifier) != original:
            return False
    return True


async def _read_together(*operations):
    tasks = [asyncio.create_task(operation) for operation in operations]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class _Reader:
    def __init__(self, ctx):
        self.ctx = ctx
        self.deadline = time.monotonic() + READ_TIMEOUT

    async def call(self, operation, *args, **kwargs):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        async with asyncio.timeout(min(CALL_TIMEOUT, remaining)):
            return await operation(*args, **kwargs)

    def valid_member(self, member, identifier=None):
        return (member is not None and (identifier is None or member.id == identifier)
                and getattr(getattr(member, "guild", None), "id", self.ctx.guild.id) == self.ctx.guild.id)

    async def member(self, identifier):
        fetch = getattr(self.ctx.guild, "fetch_member", None)
        if callable(fetch):
            try:
                member = await self.call(fetch, identifier)
                if not self.valid_member(member, identifier):
                    raise EvoError("Discord a renvoyé une identité de membre incohérente.")
                return _Data(member, True)
            except discord.NotFound as exc:
                if exc.code == 10007:
                    raise EvoError("Ce compte n'est pas membre de ce serveur Discord.") from None
                raise EvoError("Discord ne permet pas de vérifier ce membre.") from None
            except _API_ERRORS:
                pass
        member = self.ctx.guild.get_member(identifier)
        if not self.valid_member(member, identifier):
            raise EvoError("Membre non vérifié : Discord est indisponible et le cache ne suffit pas. Précise une mention ou réessaie.")
        return _Data(member, False, False, "Identité, adhésion et rôles du membre issus du cache, à confirmer.")

    async def roles(self):
        fetch = getattr(self.ctx.guild, "fetch_roles", None)
        if callable(fetch):
            try:
                roles = list(await self.call(fetch))
                if any(getattr(getattr(role, "guild", None), "id", self.ctx.guild.id)
                       != self.ctx.guild.id for role in roles):
                    raise EvoError("Discord a renvoyé des rôles d'un autre serveur.")
                return _Data(roles, True)
            except _API_ERRORS:
                pass
        return _Data(list(getattr(self.ctx.guild, "roles", ())), False, False,
                     "Définitions des rôles issues du cache, à confirmer.")

    async def members(self):
        values = {}
        fetch = getattr(self.ctx.guild, "fetch_members", None)
        if callable(fetch):
            try:
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                async with asyncio.timeout(remaining):
                    async for member in fetch(limit=MEMBER_SCAN_LIMIT + 1):
                        if not self.valid_member(member):
                            raise EvoError("Discord a renvoyé un membre d'un autre serveur.")
                        if len(values) >= MEMBER_SCAN_LIMIT and member.id not in values:
                            return _Data(list(values.values()), True, False,
                                         f"Lecture limitée à {MEMBER_SCAN_LIMIT} membres ; aucune absence ni aucun total exhaustif ne peut être conclu.")
                        values[member.id] = member
                return _Data(list(values.values()), True)
            except _API_ERRORS:
                if values:
                    return _Data(list(values.values()), True, False,
                                 "Lecture des membres interrompue ; les résultats et les comptages sont partiels.")
        cached = [member for member in getattr(self.ctx.guild, "members", ()) if self.valid_member(member)]
        return _Data(cached[:MEMBER_SCAN_LIMIT], False, False,
                     "Liste des membres en cache uniquement ; aucune absence ni aucun total exhaustif ne peut être conclu.")

    async def resolve_member(self, value):
        query = _text(value)
        identifier = _identifier(query, "membre")
        if identifier is not None:
            return await self.member(identifier), None
        if not query or search_key(query) in {"moi", "me", "mon profil", "moi meme"}:
            return await self.member(self.ctx.member.id), None
        if search_key(query) in {"bot", "le bot", "toi", "toi meme", "ton profil"}:
            bot = getattr(self.ctx.guild, "me", None)
            if bot is None:
                raise EvoError("L'identité Discord du bot n'est pas disponible.")
            return await self.member(bot.id), None
        members = await self.members()
        match = resolve_entities(members.value, query, "membre")
        if match.selected is None or not members.complete or not members.fresh:
            return None, {
                **_metadata(members), "a_preciser": [_member_row(member) for member in match.candidates[:20]],
                "statut": match.status if members.complete and members.fresh else "partiel",
                "candidats_tronques": len(match.candidates) > 20,
                "message": "Membre Discord non identifié avec certitude. Précise une mention ou un identifiant.",
            }
        result = await self.member(match.selected.id)
        if entity_names(result.value, "membre") != entity_names(match.selected, "membre"):
            raise EvoError("Le nom de ce membre a changé ; utilise sa mention ou son identifiant Discord.")
        return result, None

    async def channels(self):
        fetch = getattr(self.ctx.guild, "fetch_channels", None)
        if callable(fetch):
            try:
                channels = list(await self.call(fetch))
                if any(getattr(getattr(channel, "guild", None), "id", None) != self.ctx.guild.id
                       for channel in channels):
                    raise EvoError("Discord a renvoyé un salon d'un autre serveur.")
                return _Data(channels, True)
            except _API_ERRORS:
                pass
        return _Data(list(getattr(self.ctx.guild, "channels", ())), False, False,
                     "Les salons n'ont pas pu être actualisés ; leurs accès ne sont pas confirmés.")

    async def guild(self):
        fetch = getattr(self.ctx.bot, "fetch_guild", None)
        if callable(fetch):
            try:
                guild = await self.call(fetch, self.ctx.guild.id, with_counts=True)
                if guild.id != self.ctx.guild.id:
                    raise EvoError("Discord a renvoyé un autre serveur.")
                return _Data(guild, True)
            except _API_ERRORS:
                pass
        return _Data(self.ctx.guild, False, False, "Informations générales du serveur issues du cache.")

    async def accessible_channels(self, target_id=None, *, server_state=None):
        bot_member = getattr(self.ctx.guild, "me", None)
        if bot_member is None:
            raise EvoError("Les permissions du bot ne sont pas disponibles.")
        if server_state is None:
            channels, roles, actor, bot, guild = await _read_together(
                self.channels(), self.roles(), self.member(self.ctx.member.id), self.member(bot_member.id),
                self.guild(),
            )
        else:
            guild, roles = server_state
            channels, actor, bot = await _read_together(
                self.channels(), self.member(self.ctx.member.id), self.member(bot_member.id),
            )
        metadata = _metadata(channels, roles, actor, bot, guild)
        if not metadata["verification_complete"]:
            metadata["limites"].append("Les salons ne sont pas affichés car leurs accès actuels n'ont pas pu être vérifiés.")
            return [], metadata, None, None
        if target_id is not None and not any(channel.id == target_id for channel in channels.value):
            fetch = getattr(self.ctx.guild, "fetch_channel", None)
            if callable(fetch):
                try:
                    extra = await self.call(fetch, target_id)
                    if extra.id == target_id and getattr(getattr(extra, "guild", None), "id", None) == self.ctx.guild.id:
                        channels.value.append(extra)
                except _API_ERRORS:
                    metadata["verification_complete"] = False
                    metadata["limites"].append("L'accès au salon ou au fil demandé n'a pas pu être vérifié.")
        role_map = {role.id: role for role in roles.value}
        needed = _role_ids(actor.value) | _role_ids(bot.value) | {self.ctx.guild.id}
        if not needed <= role_map.keys():
            metadata["verification_complete"] = False
            metadata["limites"].append("Des rôles nécessaires au calcul des accès manquent dans la réponse Discord.")
            return [], metadata, None, None
        snapshot = copy(self.ctx.guild)
        snapshot._roles = role_map
        snapshot.owner_id = getattr(guild.value, "owner_id", None)
        prepared = []
        for channel in channels.value:
            cloned = copy(channel)
            cloned.guild = snapshot
            prepared.append(cloned)
        snapshot._channels = {channel.id: channel for channel in prepared}
        fresh_actor, fresh_bot = copy(actor.value), copy(bot.value)
        fresh_actor.guild, fresh_bot.guild = snapshot, snapshot
        console = resolve_console_channel(snapshot)
        visible = []
        for channel in prepared:
            if _protected(channel, console):
                continue
            if isinstance(channel, discord.Thread) and channel.parent is None:
                metadata["verification_complete"] = False
                metadata["limites"].append("Les permissions d'un fil sans salon parent vérifiable ne sont pas exposées.")
                continue
            if not all(channel.permissions_for(subject).view_channel for subject in (fresh_actor, fresh_bot)):
                continue
            if isinstance(channel, discord.Thread):
                if channel.is_private():
                    if not self.ctx.ephemeral and channel.id != self.ctx.channel.id:
                        continue
                    allowed = True
                    for subject in (fresh_actor, fresh_bot):
                        if channel.permissions_for(subject).manage_threads:
                            continue
                        try:
                            participant = await self.call(channel.fetch_member, subject.id)
                            allowed = allowed and participant.id == subject.id
                        except _API_ERRORS:
                            allowed = False
                    if not allowed:
                        continue
            if not self.ctx.ephemeral and channel.id != self.ctx.channel.id:
                if not _publicly_visible(channel):
                    continue
            visible.append(channel)
        return visible, metadata, fresh_actor, fresh_bot


async def member_info(ctx, nom="moi", recherche="", page=1):
    page, query = _page(page), _text(recherche)
    await ctx.ensure_access()
    reader = _Reader(ctx)
    member, ambiguous = await reader.resolve_member(nom)
    if ambiguous is not None:
        return ambiguous
    roles = await reader.roles()
    metadata = _metadata(member, roles)
    role_map = {role.id: role for role in roles.value}
    identifiers = _role_ids(member.value) - {ctx.guild.id, getattr(ctx.guild.default_role, "id", ctx.guild.id)}
    missing = identifiers - role_map.keys()
    if missing:
        metadata["verification_complete"] = False
        metadata["limites"].append("Certains rôles attribués ne figurent pas dans les définitions obtenues ; leur nom n'est pas inventé.")
    selected = [role_map[identifier] for identifier in identifiers if identifier in role_map]
    selected.sort(key=lambda role: (-getattr(role, "position", 0), role.id))
    matching = _filter(selected, query, "rôle")
    rows = [_role_row(role) for role in matching]
    if not query:
        rows.extend({"id": str(identifier), "nom": None, "etat": "role_non_resolu"} for identifier in sorted(missing))
    selected_rows, pagination = _pagination(rows, page, ROLE_PAGE_SIZE, metadata["verification_complete"])
    default = role_map.get(ctx.guild.id)
    return {
        **_member_row(member.value), "membre": clean(getattr(member.value, "display_name", member.value.name), 100),
        "pseudo": clean(getattr(member.value, "nick", ""), 100) or None,
        "date_creation_compte": _date(getattr(member.value, "created_at", None)),
        "date_arrivee_serveur": _date(getattr(member.value, "joined_at", None)),
        "roles": selected_rows, "role_par_defaut": _identity(default) if default else None,
        "nombre_roles": len(identifiers), "nombre_correspondants": len(rows),
        "recherche": query, **pagination, **metadata,
    }


async def roles_info(ctx, recherche="", page=1):
    page, query = _page(page), _text(recherche)
    await ctx.ensure_access()
    data = await _Reader(ctx).roles()
    rows = [_role_row(role) for role in sorted(_filter(data.value, query, "rôle"),
                                               key=lambda role: (-getattr(role, "position", 0), role.id))]
    metadata = _metadata(data)
    selected, pagination = _pagination(rows, page, ROLE_PAGE_SIZE, metadata["verification_complete"])
    return {"roles": selected, "recherche": query, **pagination, **metadata}


async def members_info(ctx, recherche="", page=1):
    page, query = _page(page), _text(recherche)
    await ctx.ensure_access()
    reader = _Reader(ctx)
    identifier = _identifier(query, "membre") if query else None
    if identifier is not None:
        member = await reader.member(identifier)
        data = _Data([member.value], member.fresh, member.complete, member.reason)
    else:
        data = await reader.members()
    metadata = _metadata(data)
    rows = [_member_row(member) for member in sorted(_filter(data.value, query, "membre"),
                                                      key=lambda member: member.id)]
    selected, pagination = _pagination(rows, page, MEMBER_PAGE_SIZE, metadata["verification_complete"])
    return {"membres": selected, "recherche": query, "nombre_membres_examines": len(data.value),
            **pagination, **metadata}


async def role_members(ctx, role, recherche="", page=1, *, _expected=None):
    page, query, target = _page(page), _text(recherche), _text(role)
    await ctx.ensure_access()
    reader = _Reader(ctx)
    roles = await reader.roles()
    match = resolve_entities(roles.value, target, "rôle")
    if match.selected is None or (match.method != "id" and not roles.fresh):
        status = match.status if roles.fresh else "partiel"
        message = {"introuvable": "Aucun rôle Discord correspondant dans la liste vérifiée.",
                   "ambigu": "Plusieurs rôles correspondent. Précise une mention ou un identifiant.",
                   "partiel": "Les rôles actuels n'ont pas pu être vérifiés. Précise une mention ou réessaie."}
        return {**_metadata(roles), "statut": status,
                "a_preciser": [_identity(item) for item in match.candidates[:20]], "message": message[status]}
    chosen = match.selected
    members = await reader.members()
    selected_members = _filter((member for member in members.value
                                if chosen.id == ctx.guild.id or chosen.id in _role_ids(member)), query, "membre")
    metadata = _metadata(roles, members)
    rows = [_member_row(member) for member in sorted(selected_members, key=lambda member: member.id)]
    if _expected is not None or callable(getattr(ctx, "validate_sources", None)):
        digest = hashlib.sha256(json_text([_identity(chosen), metadata["verification_complete"],
                                           metadata["cache_utilise"]]).encode())
        for row in rows:
            digest.update(json_text(row).encode())
        if _expected is not None:
            if digest.digest() != _expected:
                raise EvoError("La liste des membres du rôle a changé. Demande un nouvel aperçu avant publication.")
        else:
            if not hasattr(ctx, "_publication_role_sources"):
                ctx._publication_role_sources = {}
            ctx._publication_role_sources[(str(chosen.id), query)] = digest.digest()
    selected, pagination = _pagination(rows, page, MEMBER_PAGE_SIZE, metadata["verification_complete"])
    return {"role": _identity(chosen), "membres": selected, "recherche": query,
            "nombre_membres_examines": len(members.value), **pagination, **metadata}


async def revalidate_role_sources(ctx):
    for (role, query), expected in getattr(ctx, "_publication_role_sources", {}).items():
        result = await role_members(ctx, role, query, _expected=expected)
        if "role" not in result:
            raise EvoError("Le rôle source ne peut plus être vérifié. Demande un nouvel aperçu avant publication.")


def _channel_row(channel, visible_ids):
    category_id = getattr(channel, "category_id", None)
    return {
        **_identity(channel), "reference": f"<#{channel.id}>",
        "type": str(getattr(channel, "type", "inconnu")),
        "categorie_id": str(category_id) if category_id in visible_ids else None,
    }


async def channels_info(ctx, recherche="", page=1):
    page, query = _page(page), _text(recherche)
    await ctx.ensure_access()
    visible, metadata, _, _ = await _Reader(ctx).accessible_channels()
    visible_ids = {channel.id for channel in visible}
    rows = [_channel_row(channel, visible_ids)
            for channel in sorted(_filter(visible, query, "salon"),
                                  key=lambda channel: (getattr(channel, "position", 0), channel.id))]
    selected, pagination = _pagination(rows, page, CHANNEL_PAGE_SIZE, metadata["verification_complete"])
    selected_ids = {row["id"] for row in selected}
    _register_channels(ctx, [channel for channel in visible if str(channel.id) in selected_ids])
    return {"salons": selected, "recherche": query, **pagination, **metadata,
            "portee": "Salons accessibles à l'audience de cette réponse, hors fils de discussion et stockage du bot."}


async def _resolve_channel(ctx, reader, salon):
    query = _text(salon)
    identifier = _identifier(query, "salon")
    if not query or search_key(query) in {"ici", "ce salon", "salon actuel"}:
        identifier = ctx.channel.id
    visible, metadata, actor, _ = await reader.accessible_channels(identifier)
    match = resolve_entities(visible, str(identifier) if identifier else query, "salon")
    if match.selected is None:
        candidates = match.candidates[:20]
        _register_channels(ctx, candidates)
        return None, None, set(), {**metadata, "a_preciser": [_identity(c) for c in candidates],
                "statut": match.status if metadata["verification_complete"] else "partiel",
                "message": "Salon inaccessible ou non identifié de façon unique. Précise sa mention ou son identifiant."}
    channel = match.selected
    _register_channels(ctx, [channel])
    return channel, actor, {item.id for item in visible}, metadata


async def channel_info(ctx, salon="ici"):
    await ctx.ensure_access()
    channel, actor, visible_ids, metadata = await _resolve_channel(ctx, _Reader(ctx), salon)
    if channel is None:
        return metadata
    permissions = channel.permissions_for(actor)
    fields = {**_channel_row(channel, visible_ids),
              "sujet": clean(getattr(channel, "topic", ""), 700),
              "date_creation": _date(getattr(channel, "created_at", None)),
              "permissions_pour": _member_row(actor),
              "permissions_autorisees": [name for name, enabled in permissions if enabled],
              "permissions_refusees": [name for name, enabled in permissions if not enabled],
              **metadata}
    for attribute, key in (("slowmode_delay", "delai_messages_secondes"), ("bitrate", "debit_vocal"),
                           ("user_limit", "limite_membres_vocal"), ("nsfw", "contenu_adulte"),
                           ("archived", "archive"), ("locked", "verrouille")):
        value = getattr(channel, attribute, None)
        if type(value) in (int, bool):
            fields[key] = value
    return fields


async def channel_writers(ctx, salon="ici", page=1):
    page = _page(page)
    await ctx.ensure_access()
    reader = _Reader(ctx)
    channel, _, visible_ids, metadata = await _resolve_channel(ctx, reader, salon)
    if channel is None:
        return metadata
    thread = isinstance(channel, discord.Thread)
    directory = isinstance(channel, discord.CategoryChannel)
    blocked = thread and (channel.archived or channel.locked)
    action = "creer_une_publication" if isinstance(channel, discord.ForumChannel) else "envoyer_un_message"
    if directory or blocked:
        metadata["limites"].append("Une catégorie ne reçoit pas de messages." if directory else
                                   "Fil archivé ou verrouillé : l'écriture sans réouverture n'est pas vérifiée.")
        return {"salon": _channel_row(channel, visible_ids), "permission": action, "membres": [],
                **_pagination([], page, MEMBER_PAGE_SIZE, directory)[1],
                **metadata, "verification_complete": directory and metadata["verification_complete"]}
    participants = None
    if thread and channel.is_private():
        try:
            participants = {row.id for row in await reader.call(channel.fetch_members)}
        except _API_ERRORS:
            metadata["verification_complete"] = False
            metadata["limites"].append("Impossible de vérifier la liste des participants du fil privé.")
            participants = set()
    members = await reader.members()
    listing = _metadata(members)
    listing["limites"] = list(dict.fromkeys([*metadata["limites"], *listing["limites"]]))
    complete = metadata["verification_complete"] and listing["verification_complete"]
    snapshot = channel.guild
    known_roles = {role.id for role in snapshot.roles}
    rows = []
    for member in sorted(members.value if members.fresh else (), key=lambda member: member.id):
        if not _role_ids(member) <= known_roles:
            complete = False
            if "Rôles manquants pour certains membres." not in listing["limites"]:
                listing["limites"].append("Rôles manquants pour certains membres.")
            continue
        fresh = copy(member)
        fresh.guild = snapshot
        perms = channel.permissions_for(fresh)
        if (not perms.view_channel or not getattr(perms, "send_messages_in_threads" if thread else "send_messages")
                or getattr(fresh, "is_timed_out", lambda: False)()
                or participants is not None and fresh.id not in participants and not perms.manage_threads
                or isinstance(channel, (discord.VoiceChannel, discord.StageChannel)) and not perms.connect):
            continue
        rows.append(_member_row(fresh))
    selected, pagination = _pagination(rows, page, MEMBER_PAGE_SIZE, complete)
    return {"salon": _channel_row(channel, visible_ids), "permission": action, "membres": selected,
            "nombre_membres_examines": len(members.value), **pagination, **listing,
            "verification_complete": complete}


def _guild_summary(ctx, data, roles):
    guild = data.value
    approximate = getattr(guild, "approximate_member_count", None)
    count = approximate if type(approximate) is int else getattr(ctx.guild, "member_count", None)
    return {
        **_identity(guild), "description": clean(getattr(guild, "description", ""), 500),
        "date_creation": _date(getattr(guild, "created_at", None)),
        "proprietaire_id": str(guild.owner_id) if getattr(guild, "owner_id", None) else None,
        "nombre_membres_discord": count if type(count) is int else None,
        "comptage_membres": "estimation_discord" if type(approximate) is int else "compteur_gateway_en_cache",
        "comptage_membres_actualise": data.fresh and type(approximate) is int,
        "nombre_roles": len(roles.value),
        "niveau_verification": str(getattr(guild, "verification_level", "inconnu")),
        "niveau_boost": getattr(guild, "premium_tier", None),
        "nombre_boosts": getattr(guild, "premium_subscription_count", None),
        "langue": str(getattr(guild, "preferred_locale", "inconnue")),
        "fonctionnalites": [clean(value, 80) for value in getattr(guild, "features", ())][:50],
        **_metadata(data, roles),
        "note": "Le comptage inclut les bots. Les identités et rôles proviennent de Discord ; les profils de jeu déclarés sont une source distincte.",
    }


async def guild_info(ctx):
    await ctx.ensure_access()
    reader = _Reader(ctx)
    return _guild_summary(ctx, *await _read_together(reader.guild(), reader.roles()))


async def guild_overview(ctx):
    await ctx.ensure_access()
    reader = _Reader(ctx)
    state = await _read_together(reader.guild(), reader.roles())
    result = _guild_summary(ctx, *state)
    visible, metadata, _, _ = await reader.accessible_channels(server_state=state)
    public = [channel for channel in visible if isinstance(channel, discord.TextChannel)
              and _publicly_visible(channel) and ctx.readable_here(_cached_channel(ctx, channel.id))]
    selected, pagination = _pagination(public, 1, 12, metadata["verification_complete"])
    _register_channels(ctx, selected)
    result["salons_publics"] = [{"nom": clean(c.name, 100), "reference": f"<#{c.id}>"} for c in selected]
    result["couverture_salons"] = {**pagination, **metadata}
    members = getattr(ctx.guild, "members", ())
    count = getattr(ctx.guild, "member_count", None)
    if getattr(ctx.guild, "chunked", False) and len(members) == count:
        result["nombre_bots"] = sum(bool(member.bot) for member in members)
        result["nombre_humains"] = len(members) - result["nombre_bots"]
        result["source_comptage_humains_bots"] = "liste_gateway_en_cache"
    return result
