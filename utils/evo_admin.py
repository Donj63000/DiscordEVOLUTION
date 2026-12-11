from __future__ import annotations

import asyncio
from datetime import timedelta
from functools import partial
import hashlib
import logging
import os
import re
import unicodedata

import discord

from utils.channel_resolver import _normalize
from utils.evo_config import EvoError, ids, resolve_console_channel
from utils.evo_entity_resolver import identifier, resolve_entities
from utils.evo_messages import utf16_length
from utils.evo_safety import clean, json_text, validate

log = logging.getLogger(__name__)

_MEMBER_RIGHTS = {
    "expulser": "kick_members", "bannir": "ban_members", "debannir": "ban_members",
    "isoler": "moderate_members", "lever_isolement": "moderate_members",
    "surnom": "manage_nicknames", "effacer_surnom": "manage_nicknames",
    "ajouter_role": "manage_roles", "retirer_role": "manage_roles",
    "deplacer_vocal": "move_members", "deconnecter": "move_members",
    "muet_vocal": "mute_members", "reactiver_micro": "mute_members",
}
_CHANNEL_CREATE = {
    "creer_texte": "create_text_channel", "creer_vocal": "create_voice_channel",
    "creer_categorie": "create_category", "creer_forum": "create_forum",
    "creer_texte_staff": "create_text_channel", "creer_vocal_staff": "create_voice_channel",
}
_PRIVILEGES = {
    "administrator", "kick_members", "ban_members", "moderate_members", "view_audit_log",
    "mention_everyone", "mute_members", "move_members", "deafen_members", "pin_messages",
    "bypass_slowmode", "view_guild_insights", "view_creator_monetization_analytics",
}
_ORDINARY = {
    "voir": "view_channel", "historique": "read_message_history", "ecrire": "send_messages",
    "reagir": "add_reactions", "liens_enrichis": "embed_links", "fichiers": "attach_files",
    "fils_publics": "create_public_threads", "ecrire_fils": "send_messages_in_threads",
    "messages_vocaux": "send_voice_messages", "sondages": "send_polls",
    "connecter": "connect", "parler": "speak", "video": "stream", "activation_vocale": "use_voice_activation",
}
_STATES = {"autoriser": True, "refuser": False, "heriter": None}


def _schema(name, description, actions, **fields):
    properties = {"action": {"type": "string", "enum": list(actions)}}
    properties.update({key: value if isinstance(value, dict) else {"type": "string", "maxLength": value}
                       for key, value in fields.items()})
    return {
        "type": "function", "strict": True, "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties,
                       "additionalProperties": False, "required": list(properties)},
    }


_RULES = {
    "type": "array", "minItems": 1, "maxItems": len(_ORDINARY),
    "items": {"type": "object", "properties": {
        "droit": {"type": "string", "enum": list(_ORDINARY)},
        "etat": {"type": "string", "enum": list(_STATES)},
    }, "required": ["droit", "etat"], "additionalProperties": False},
}

_SCHEMAS = [
    _schema("admin_membre", "Modérer sur demande directe. Membre par mention, ID ou nom exact unique. "
            "Débannir par ID. Valeur = durée en minutes (1 à 40320), rôle, surnom ou salon vocal cible "
            "selon l'action, sinon chaîne vide. Motif vide si absent. Confirmation obligatoire.",
            _MEMBER_RIGHTS, membre=120, valeur=120, motif=200),
    _schema("admin_salon", "Salon par mention, ID, nom exact ou ici. Pour créer, salon = nouveau nom, "
            "valeur = catégorie ou vide. Pour déplacer, valeur = catégorie ou racine. Sinon valeur = "
            "nom, sujet, secondes (ralenti), places (limite), vide pour supprimer ou (dé)verrouiller "
            "l'écriture de @everyone. Création privée uniquement via les actions staff. Confirmation obligatoire.",
            [*_CHANNEL_CREATE, "renommer", "sujet", "deplacer", "ralenti", "limite_vocal", "supprimer",
             "verrouiller", "deverrouiller"],
            salon=120, valeur=650),
    _schema("admin_message", "Salon par mention, ID, nom exact ou ici. Pour publier, texte à envoyer sans "
            "notification et message vide. Sinon message = ID ou lien du message et texte vide. Confirmation obligatoire.",
            ["publier", "supprimer", "epingler", "desepingler"], salon=120, message=150, texte=700),
    _schema("admin_role", "Rôle ordinaire par ID, mention ou nom exact. Création sans privilèges avec role "
            "= nouveau nom. Valeur = nouveau nom ou couleur hexadécimale #RRGGBB, sinon vide. Confirmation obligatoire.",
            ["creer", "renommer", "couleur", "supprimer"], role=120, valeur=100),
    _schema("admin_permissions", "Droits ordinaires d'un rôle nommé. Action role pour ses droits généraux, "
            "salon vide et pas d'héritage. Action salon pour ses exceptions dans un salon précis. "
            "Regroupe tous les changements d'une cible en un appel. Confirmation obligatoire.",
            ["role", "salon"], role=120, salon=120, regles=_RULES),
]
_PARAMS = {schema["name"]: schema["parameters"] for schema in _SCHEMAS}
_READ_SCHEMA = {
    "type": "function", "strict": True, "name": "etat_discord",
    "description": "Staff. Inventaire des rôles et droits généraux, salons administrables ou accès d'un rôle. "
                   "Recherche vide ou filtre par nom/ID. Pour acces, recherche = rôle exact et salon = nom ou ID, "
                   "sinon salon vide. Première page 1. Aucun membre exposé.",
    "parameters": {"type": "object", "additionalProperties": False,
                   "properties": {"section": {"type": "string", "enum": ["roles", "salons", "acces"]},
                                  "recherche": {"type": "string", "maxLength": 120},
                                  "salon": {"type": "string", "maxLength": 120},
                                  "page": {"type": "integer", "minimum": 1, "maximum": 100}},
                   "required": ["section", "recherche", "salon", "page"]},
}


def _staff_ids(guild):
    if os.getenv("EVO_STAFF_ROLE_IDS", "").strip():
        return ids("EVO_STAFF_ROLE_IDS")
    names = os.getenv("IASTAFF_ROLE", os.getenv("STAFF_ROLE_NAME", "Staff")).split(",")
    result = set()
    for key in (name.strip() for name in names):
        matches = [role for role in getattr(guild, "roles", ())
                   if key and (str(role.id) == key if key.isdecimal() else role.name == key)]
        if len(matches) == 1:
            result.add(matches[0].id)
    return result


def is_staff(ctx) -> bool:
    guild = getattr(ctx, "guild", None)
    if guild is None or guild.id != ctx.config.guild_id:
        return False
    member = guild.get_member(ctx.member.id)
    if not member or member.bot:
        return False
    try:
        staff = _staff_ids(guild)
    except EvoError:
        return False
    return any(role.id in staff and role.id != guild.id and role.id != guild.default_role.id
               and not getattr(role, "managed", False)
               for role in getattr(member, "roles", ()))


def admin_schemas(ctx) -> list[dict]:
    return _SCHEMAS.copy() if is_staff(ctx) else []


def admin_read_schemas(ctx) -> list[dict]:
    return [_READ_SCHEMA] if getattr(ctx, "ephemeral", False) and is_staff(ctx) else []


def _admit(ctx):
    ctx.check()
    if not is_staff(ctx):
        raise EvoError("Administration réservée au Staff autorisé.")


def _permission(ctx, *flags, channel=None):
    for member in (ctx.member, ctx.guild.me):
        perms = channel.permissions_for(member) if channel else member.guild_permissions
        if (channel and not perms.view_channel) or not all(getattr(perms, flag, False) for flag in flags):
            raise EvoError("Le Staff demandeur et le bot doivent tous deux avoir les permissions requises.")


def _below(ctx, role):
    if not role < ctx.guild.me.top_role or (ctx.member.id != ctx.guild.owner_id and not role < ctx.member.top_role):
        raise EvoError("La hiérarchie des rôles interdit cette opération.")


def _integer(value, low, high):
    if not re.fullmatch(r"[0-9]{1,20}", value) or not low <= int(value) <= high:
        raise EvoError(f"Indique un entier entre {low} et {high}.")
    return int(value)


def _string(value, limit, *, multiline=False):
    if (not value or clean(value, limit) != value
            or any(unicodedata.category(c) in {"Cf", "Cs", "Cc", "Zl", "Zp"}
                   for c in value if not (multiline and c == "\n"))
            or utf16_length(value) > limit):
        raise EvoError(f"Texte invalide, sensible ou trop long (maximum {limit}).")
    return value


def _empty(value):
    if value:
        raise EvoError("Paramètre superflu pour cette opération.")


def _pick(items, raw, kind):
    match = resolve_entities(items, raw, kind)
    if match.selected is None:
        raise EvoError(f"Cible ({kind}) absente ou ambiguë. Donne sa mention ou son identifiant Discord.")
    return match.selected


def _label(obj):
    name = " ".join(obj.name.split())
    return f"{name} ({obj.id})"


def _console_name(name):
    return _normalize(name) in {_normalize(item) for item in (
        "console", os.getenv("CHANNEL_CONSOLE"), os.getenv("CONSOLE_CHANNEL_NAME"),
    ) if item}


def _protect_console(channel, console):
    if _console_name(channel.name) or (console and channel.id in {console.id, getattr(console, "category_id", None)}):
        raise EvoError("Le stockage du bot et sa catégorie sont protégés.")


def _channel(ctx, raw, *flags):
    channel = _pick(ctx.guild.channels, str(ctx.channel.id) if raw == "ici" else raw, "salon")
    _protect_console(channel, resolve_console_channel(ctx.guild))
    _permission(ctx, *flags, channel=channel)
    return channel


def _admin_rights(ctx, channel, console):
    try:
        _protect_console(channel, console)
    except EvoError:
        return []
    pair = [channel.permissions_for(m) for m in (ctx.member, ctx.guild.me)]
    if not all(p.view_channel for p in pair):
        return []
    return [key for key in ("manage_channels", "manage_roles", "manage_messages")
            if all(getattr(p, key, False) for p in pair)]


def admin_read_valid(ctx) -> bool:
    try:
        _admit(ctx)
        console = resolve_console_channel(ctx.guild)
        channels = {c.id: c for c in ctx.guild.channels}
        return all(cid in channels and _admin_rights(ctx, channels[cid], console)
                   for cid in ctx.inspected_channels)
    except EvoError:
        return False


def _identity(item):
    return {"id": str(item.id), "nom": clean(item.name, 100)}


async def admin_read(ctx, **args) -> dict:
    if not ctx.ephemeral:
        raise EvoError("L'inventaire administratif détaillé nécessite /evo avec prive:true.")
    await ctx.ensure_access()
    _admit(ctx)
    try:
        validate(args, _READ_SCHEMA["parameters"])
    except (ValueError, TypeError, OverflowError):
        raise EvoError("Précise la section, le filtre et la page.") from None
    section = args["section"]
    search = args["recherche"].strip()
    page = args["page"]
    console = resolve_console_channel(ctx.guild)
    ctx.inspected_staff = True
    if section == "acces":
        role = _pick(ctx.guild.roles, search, "rôle")
        channel = _channel(ctx, args["salon"].strip())
        if not _admin_rights(ctx, channel, console):
            raise EvoError("Salon non administrable par le demandeur et le bot.")
        ctx.inspected_channels.add(channel.id)
        overwrite = channel.overwrites_for(role)
        permissions = channel.permissions_for(role)
        return {
            "role": _identity(role), "salon": _identity(channel),
            "exceptions": {key: value for key, value in overwrite if value is not None},
            "droits_role_avec_everyone": [key for key, enabled in permissions if enabled],
            "limite": "Hors autres rôles et dérogations individuelles de chaque membre.",
        }
    _empty(args["salon"].strip())
    key = search.strip("<>@&#").casefold()
    source = ctx.guild.roles if section == "roles" else ctx.guild.channels
    matches = []
    for item in source:
        if key and not (str(item.id) == key or key in item.name.casefold()):
            continue
        rights = _admin_rights(ctx, item, console) if section == "salons" else None
        if section == "roles" or rights:
            matches.append((item, rights))
    size = 5 if section == "roles" else 15
    rows = []
    for item, rights in matches[(page - 1) * size:page * size]:
        if section == "roles":
            rows.append({**_identity(item), "position": item.position, "integration": item.managed,
                         "permissions": [key for key, enabled in item.permissions if enabled]})
        else:
            ctx.inspected_channels.add(item.id)
            rows.append({**_identity(item), "type": str(item.type), "droits_communs": rights})
    return {section: rows, "total": len(matches), "page": page, "suite": page * size < len(matches)}


def _reserved_role(name):
    names = {"@everyone", "Staff"}
    for key in ("IASTAFF_ROLE", "STAFF_ROLE_NAME", "MUSIC_STAFF_ROLE", "ENQUETE_STAFF_ROLE_NAME", "UP_STAFF_ROLE_NAME"):
        names.update(os.getenv(key, "").split(","))
    return name.casefold() in {value.strip().casefold() for value in names}


def _role(ctx, raw):
    role = _pick(ctx.guild.roles, raw, "rôle")
    _below(ctx, role)
    if (role.is_default() or role.managed or _reserved_role(role.name)
            or role.id in _staff_ids(ctx.guild) | ids("ENQUETE_STAFF_ROLE_IDS")
            or any(enabled and (key.startswith("manage_") or key in _PRIVILEGES)
                   for key, enabled in role.permissions)
            or any(not role.permissions <= m.guild_permissions for m in (ctx.member, ctx.guild.me))):
        raise EvoError("Ce rôle est protégé ou doté de privilèges.")
    console = resolve_console_channel(ctx.guild)
    for channel in ctx.guild.channels:
        overwrite = channel.overwrites_for(role)
        if not overwrite.is_empty():
            _protect_console(channel, console)
            _permission(ctx, "manage_roles", channel=channel)
            if any(enabled is not None and (key.startswith("manage_") or key in _PRIVILEGES)
                   for key, enabled in overwrite):
                raise EvoError("Ce rôle modifie des privilèges dans un salon.")
    return role


def _reason(ctx, motive=""):
    base = f"Evo / Staff {ctx.member.id} / requête {ctx.trigger_id}"
    return f"{base} — {_string(motive, 200)}" if motive else base


async def _moderation_target(ctx, raw):
    target = identifier(raw, "membre")
    if target is None:
        if getattr(ctx.guild, "chunked", False) is not True:
            raise EvoError("L’inventaire Discord des membres est partiel. Précise une mention ou un identifiant vérifié.")
        return _pick(ctx.guild.members, raw, "membre")
    member = ctx.guild.get_member(target) or await ctx.guild.fetch_member(target)
    if member is None or member.id != target:
        raise EvoError("L’identité du membre demandé n’est pas confirmée par Discord.")
    return member


def _moderate(ctx, data, banned, member):
    action, value = data["action"], data["valeur"]
    reason = _reason(ctx, data["motif"])
    if data["motif"] and data["motif"] not in ctx.request_text:
        raise EvoError("Le motif doit reprendre les mots du demandeur.")
    _permission(ctx, _MEMBER_RIGHTS[action])
    if action == "debannir":
        _empty(value)
        return _label(banned), partial(ctx.guild.unban, banned, reason=reason)
    data["membre"] = str(member.id)
    if (member.bot or member.id in {ctx.guild.owner_id, ctx.member.id}
            or member.guild_permissions.administrator or any(r.id in _staff_ids(ctx.guild) for r in member.roles)):
        raise EvoError("Ce membre est protégé.")
    _below(ctx, member.top_role)
    label = _label(member)
    if action == "isoler":
        minutes = _integer(value, 1, 40320)
        return f"{label} • {minutes} min", partial(member.timeout, timedelta(minutes=minutes), reason=reason)
    if action in {"ajouter_role", "retirer_role"}:
        role = _role(ctx, value)
        data["valeur"] = str(role.id)
        if (role in member.roles) == (action == "ajouter_role"):
            raise EvoError("Ce membre a déjà le statut demandé pour ce rôle.")
        method = member.add_roles if action == "ajouter_role" else member.remove_roles
        return f"{label} • {_label(role)}", partial(method, role, reason=reason, atomic=True)
    if action == "surnom":
        return f"{label} → {value}", partial(member.edit, nick=_string(value, 32), reason=reason)
    if action in {"deplacer_vocal", "deconnecter", "muet_vocal", "reactiver_micro"}:
        if member.voice is None or member.voice.channel is None:
            raise EvoError("Ce membre n’est pas en vocal.")
        source = _channel(ctx, str(member.voice.channel.id), _MEMBER_RIGHTS[action])
        label += f" • {_label(source)}"
        if action == "deplacer_vocal":
            dest = _channel(ctx, value, "move_members", "connect")
            if not isinstance(dest, discord.VoiceChannel) or not dest.permissions_for(member).connect:
                raise EvoError("Choisis un salon vocal accessible au membre.")
            data["valeur"] = str(dest.id)
            return f"{label} → {_label(dest)}", partial(member.move_to, dest, reason=reason)
    _empty(value)
    methods = {
        "expulser": partial(member.kick, reason=reason),
        "bannir": partial(member.ban, delete_message_seconds=0, reason=reason),
        "lever_isolement": partial(member.timeout, None, reason=reason),
        "effacer_surnom": partial(member.edit, nick=None, reason=reason),
        "deconnecter": partial(member.move_to, None, reason=reason),
        "muet_vocal": partial(member.edit, mute=True, reason=reason),
        "reactiver_micro": partial(member.edit, mute=False, reason=reason),
    }
    return label, methods[action]


def _change_role(ctx, data):
    _permission(ctx, "manage_roles")
    action, value = data["action"], data["valeur"]
    reason = _reason(ctx)
    if action in {"creer", "renommer"}:
        name = _string(data["role"] if action == "creer" else value, 100)
        if _reserved_role(name) or any(role.name.casefold() == name.casefold() for role in ctx.guild.roles):
            raise EvoError("Ce nom de rôle est réservé ou déjà utilisé.")
        if action == "creer":
            _empty(value)
            return name, partial(ctx.guild.create_role, name=name, permissions=discord.Permissions.none(), reason=reason)
    role = _role(ctx, data["role"])
    data["role"] = str(role.id)
    label = _label(role)
    if action == "renommer":
        return f"{label} → {value}", partial(role.edit, name=value, reason=reason)
    if action == "couleur":
        if not re.fullmatch("#[0-9A-Fa-f]{6}", value):
            raise EvoError("Indique la couleur au format #RRGGBB.")
        return f"{label} → {value}", partial(role.edit, colour=discord.Colour(int(value[1:], 16)), reason=reason)
    _empty(value)
    return f"{label} • suppression définitive pour tous ses membres", partial(role.delete, reason=reason)


def _change_permissions(ctx, data):
    _permission(ctx, "manage_roles")
    role = _role(ctx, data["role"])
    if any(role in member.roles for member in (ctx.member, ctx.guild.me)):
        raise EvoError("Impossible de modifier les droits d’un rôle porté par le demandeur ou par le bot.")
    data["role"] = str(role.id)
    channel = None
    if data["action"] == "salon":
        channel = _channel(ctx, data["salon"], "manage_roles")
        if not isinstance(channel, (discord.TextChannel, discord.ForumChannel, discord.VoiceChannel)):
            raise EvoError("Choisis un salon texte, forum ou vocal. Les catégories entières sont protégées.")
        data["salon"] = str(channel.id)
        changes = discord.PermissionOverwrite.from_pair(*channel.overwrites_for(role).pair())
    else:
        _empty(data["salon"])
        changes = discord.Permissions(role.permissions.value)
    seen, details = set(), []
    states = {True: "autorisé", False: "refusé" if channel else "non accordé", None: "hérité"}
    for rule in data["regles"]:
        flag = _ORDINARY[rule["droit"]]
        state = _STATES[rule["etat"]]
        if flag in seen:
            raise EvoError("Un même droit ne peut être demandé qu’une seule fois.")
        seen.add(flag)
        if not channel and state is None:
            raise EvoError("L’héritage ne s’applique qu’aux exceptions d’un salon.")
        if channel and flag in {"connect", "speak", "stream", "use_voice_activation"} and not isinstance(
            channel, discord.VoiceChannel,
        ):
            raise EvoError("Ce droit exige un salon vocal.")
        _permission(ctx, flag, channel=channel)
        previous = getattr(changes, flag)
        if state is previous:
            continue
        if not channel and flag == "view_channel" and state:
            for candidate in ctx.guild.channels:
                if (candidate.overwrites_for(ctx.guild.default_role).view_channel is not False
                        and candidate.overwrites_for(role).view_channel is None
                        and not candidate.permissions_for(ctx.guild.default_role).view_channel):
                    raise EvoError("Cette visibilité générale pourrait ouvrir un salon privé. Cible un salon précis.")
        setattr(changes, flag, state)
        details.append(f"{rule['droit'].replace('_', ' ')} • {states[previous]} → {states[state]}")
    if not details:
        raise EvoError("Tous ces droits sont déjà dans l’état demandé.")
    note = "Sur le serveur • les autres rôles et exceptions restent applicables"
    if channel:
        note = f"Dans {_label(channel)} • les autres exceptions restent applicables"
        operation = partial(channel.set_permissions, role, overwrite=None if changes.is_empty() else changes,
                            reason=_reason(ctx))
    else:
        operation = partial(role.edit, permissions=changes, reason=_reason(ctx))
    return "\n".join([_label(role), note, *details]), operation


async def _refresh_permissions(ctx, data):
    role = _role(ctx, data["role"])
    local = {r.id: r for member in (ctx.member, ctx.guild.me) for r in member.roles}
    local[role.id] = role
    remote = {r.id: r for r in await ctx.guild.fetch_roles()}
    for rid, cached in local.items():
        latest = remote.get(rid)
        if (latest is None or latest.permissions != cached.permissions or latest.position != cached.position
                or latest.name != cached.name or latest.managed != cached.managed):
            raise EvoError("Les rôles ont changé sur Discord. Renouvelle la demande.")
    if data["action"] == "salon":
        channel = _channel(ctx, data["salon"], "manage_roles")
        fresh = await ctx.guild.fetch_channel(channel.id)
        if (fresh.id != channel.id or fresh.name != channel.name
                or fresh.overwrites_for(role).pair() != channel.overwrites_for(role).pair()
                or any(fresh.permissions_for(member) != channel.permissions_for(member)
                       for member in (ctx.member, ctx.guild.me))):
            raise EvoError("Les droits du salon ont changé sur Discord. Renouvelle la demande.")


def _change_channel(ctx, data):
    action, value = data["action"], data["valeur"]
    reason = _reason(ctx)
    if action in _CHANNEL_CREATE or action == "renommer":
        name = _string(value if action == "renommer" else data["salon"], 100)
        if _console_name(name) or any(_normalize(channel.name) == _normalize(name) and _normalize(name)
                                      for channel in ctx.guild.channels):
            raise EvoError("Ce nom de salon est réservé ou déjà utilisé.")
    if action in _CHANNEL_CREATE:
        _permission(ctx, "manage_channels")
        create = getattr(ctx.guild, _CHANNEL_CREATE[action])
        if action == "creer_categorie":
            _empty(value)
            return name, partial(create, name, reason=reason)
        category = _channel(ctx, value, "manage_channels") if value else None
        if category and not isinstance(category, discord.CategoryChannel):
            raise EvoError("Choisis une catégorie pour le nouveau salon.")
        data["valeur"] = str(category.id) if category else ""
        label = _label(category) if category else "racine"
        if action.endswith("_staff"):
            _permission(ctx, "manage_roles")
            if category:
                _permission(ctx, "manage_roles", channel=category)
            staff_ids = _staff_ids(ctx.guild)
            roles = [role for role in ctx.guild.roles if role.id in staff_ids and not role.managed
                     and not role.is_default()]
            if not roles or len(roles) != len(staff_ids):
                raise EvoError("Vérifie la liste des rôles du Staff avant de créer un salon privé.")
            overwrites = {ctx.guild.default_role: discord.PermissionOverwrite(view_channel=False)}
            overwrites.update({item: discord.PermissionOverwrite(view_channel=True) for item in [*roles, ctx.guild.me]})
            audience = ", ".join(_label(role) for role in roles)
            return f"{name} • {label} • accès limité à {audience}, bot et administrateurs", partial(
                create, name, category=category, overwrites=overwrites, reason=reason,
            )
        return f"{name} • droits hérités de {label}", partial(create, name, category=category, reason=reason)
    channel = _channel(ctx, data["salon"], "manage_channels")
    data["salon"] = str(channel.id)
    label = _label(channel)
    if action == "supprimer":
        _empty(value)
        if (channel.id in {ctx.channel.id, getattr(ctx.channel, "parent_id", None)}
                or (isinstance(channel, discord.CategoryChannel) and channel.channels)):
            raise EvoError("Impossible de supprimer le salon de la demande ou une catégorie non vide.")
        return f"{label} • suppression définitive, historique inclus", partial(channel.delete, reason=reason)
    if action == "renommer":
        return f"{label} → {name}", partial(channel.edit, name=name, reason=reason)
    if action in {"verrouiller", "deverrouiller"} and isinstance(channel, discord.TextChannel):
        _empty(value)
        _permission(ctx, "manage_roles", channel=channel)
        everyone = ctx.guild.default_role
        overwrite = channel.overwrites_for(everyone)
        if action == "verrouiller":
            if overwrite.send_messages is not None:
                raise EvoError("L’écriture de @everyone est déjà réglée explicitement dans ce salon.")
            overwrite.send_messages = False
            change = "interdire"
        else:
            if overwrite.send_messages is not False:
                raise EvoError("L’écriture de @everyone n’est pas verrouillée ici.")
            overwrite.send_messages = None
            change = "rétablir par héritage"
        return f"{label} • {change} l’écriture de @everyone, exceptions de rôles conservées", partial(
            channel.set_permissions, everyone, overwrite=None if overwrite.is_empty() else overwrite, reason=reason,
        )
    if action == "deplacer" and not isinstance(channel, discord.CategoryChannel):
        if value == "racine":
            _permission(ctx, "manage_channels")
            parent = None
        else:
            parent = _channel(ctx, value, "manage_channels")
            if not isinstance(parent, discord.CategoryChannel):
                raise EvoError("Choisis une catégorie cible.")
            data["valeur"] = str(parent.id)
        dest = _label(parent) if parent else "racine"
        return f"{label} → {dest} • droits conservés", partial(
            channel.edit, category=parent, sync_permissions=False, reason=reason,
        )
    if action == "sujet" and isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
        topic = _string(value, 650, multiline=True) if value else None
        return f"{label} → {topic or 'effacer le sujet'}", partial(channel.edit, topic=topic, reason=reason)
    if action == "ralenti" and isinstance(channel, (discord.TextChannel, discord.ForumChannel, discord.VoiceChannel)):
        seconds = _integer(value, 0, 21600)
        return f"{label} → {seconds} s", partial(channel.edit, slowmode_delay=seconds, reason=reason)
    if action == "limite_vocal" and isinstance(channel, discord.VoiceChannel):
        places = _integer(value, 0, 99)
        return f"{label} → {places or 'sans limite'}", partial(channel.edit, user_limit=places, reason=reason)
    raise EvoError("Opération incompatible avec ce type de salon.")


def _message_channel(ctx, data):
    rights = {
        "publier": ("send_messages",),
        "supprimer": ("read_message_history", "manage_messages"),
        "epingler": ("read_message_history", "pin_messages"),
        "desepingler": ("read_message_history", "pin_messages"),
    }
    channel = _channel(ctx, data["salon"], *rights[data["action"]])
    if not isinstance(channel, (discord.TextChannel, discord.VoiceChannel)):
        raise EvoError("Choisis un salon textuel ou vocal.")
    data["salon"] = str(channel.id)
    return channel


async def _fetch_message(ctx, data):
    channel = _message_channel(ctx, data)
    _empty(data["texte"])
    raw = data["message"]
    link = re.fullmatch(r"https://(?:(?:canary|ptb)\.)?discord\.com/channels/([0-9]+)/([0-9]+)/([0-9]+)", raw)
    if link and (link[1], link[2]) != (str(ctx.guild.id), str(channel.id)):
        raise EvoError("Ce lien pointe vers un autre salon ou serveur.")
    identifier = _integer(link[3] if link else raw, 1, 2 ** 64 - 1)
    if not re.search(rf"(?<![0-9]){identifier}(?![0-9])", ctx.request_text):
        raise EvoError("Indique le lien ou l’identifiant du message dans ta demande.")
    data["message"] = str(identifier)
    return await channel.fetch_message(identifier)


def _change_message(ctx, data, message):
    channel = _message_channel(ctx, data)
    label = _label(channel)
    action = data["action"]
    if action == "publier":
        _empty(data["message"])
        text = _string(data["texte"], 700, multiline=True)
        return f"{label} • sans mentions\n{text}", partial(channel.send, text, allowed_mentions=discord.AllowedMentions.none())
    if message.channel.id != channel.id or str(message.id) != data["message"]:
        raise EvoError("Le message a changé de cible.")
    detail = f"{label} • message {message.id} de {_label(message.author)}"
    if action == "supprimer":
        return f"{detail} • suppression définitive", message.delete
    if (action == "epingler") == message.pinned:
        raise EvoError("Le message est déjà dans l’état demandé.")
    method = message.pin if action == "epingler" else message.unpin
    return detail, partial(method, reason=_reason(ctx))


async def _refresh(ctx, name, data):
    targets = {ctx.member.id, ctx.guild.me.id}
    target_id = None
    if name == "admin_membre" and data["action"] != "debannir":
        target_id = _integer(data["membre"], 1, 2 ** 64 - 1)
        targets.add(target_id)
    identifiers = sorted(targets)
    fresh = await asyncio.gather(*(ctx.guild.fetch_member(identifier) for identifier in identifiers))
    target = None
    for expected, member in zip(identifiers, fresh):
        cached = ctx.guild.get_member(expected)
        if member is None or member.id != expected or (cached is None and expected != target_id):
            raise EvoError("Discord ne confirme plus l’identité du membre. Renouvelle ta demande.")
        if cached is not None and (member.roles != cached.roles or member.is_timed_out() != cached.is_timed_out()):
            raise EvoError("Les droits ont changé. Renouvelle ta demande.")
        if expected == target_id:
            target = member
    return target


async def _plan(ctx, name, args, *, refresh=False):
    _admit(ctx)
    try:
        validate(args, _PARAMS[name])
        data = {key: value.strip() if isinstance(value, str) else value for key, value in args.items()}
    except (TypeError, ValueError, KeyError, OverflowError):
        raise EvoError("Paramètres d’administration invalides.") from None
    action = data["action"]
    banned = message = member = None
    if name == "admin_membre" and action == "debannir":
        _permission(ctx, "ban_members")
        identifier = _integer(data["membre"], 1, 2 ** 64 - 1)
        banned = (await ctx.guild.fetch_ban(discord.Object(id=identifier))).user
    elif name == "admin_membre" and not refresh:
        _permission(ctx, _MEMBER_RIGHTS[action])
        member = await _moderation_target(ctx, data["membre"])
    if name == "admin_message" and action != "publier":
        message = await _fetch_message(ctx, data)
    if refresh:
        member = await _refresh(ctx, name, data)
        if name == "admin_permissions":
            await _refresh_permissions(ctx, data)
    await ctx.ensure_access()
    _admit(ctx)
    if name == "admin_membre":
        detail, operation = _moderate(ctx, data, banned, member)
    elif name == "admin_salon":
        detail, operation = _change_channel(ctx, data)
    elif name == "admin_message":
        detail, operation = _change_message(ctx, data, message)
    elif name == "admin_permissions":
        detail, operation = _change_permissions(ctx, data)
    else:
        detail, operation = _change_role(ctx, data)
    if data.get("motif"):
        detail += f"\nMotif fourni • {data['motif']}"
    label = f"{name.removeprefix('admin_')} • {action.replace('_', ' ')}"
    preview = f"{label}\n{detail}"
    fingerprint = [preview, ctx.trigger_id, ctx.request_text]
    if member is not None:
        fingerprint.extend([sorted(role.id for role in member.roles), member.is_timed_out()])
    if message:
        fingerprint.extend([message.content, str(message.edited_at), [item.id for item in message.attachments]])
    canonical = {
        "guild": str(ctx.guild.id), "actor": str(ctx.member.id), "channel": str(ctx.channel.id),
        "name": name, "params": data, "signature": hashlib.sha256(json_text(fingerprint).encode()).hexdigest(),
    }
    display = clean(preview, 1600).replace("`", "ˋ").replace("@", "＠")
    display = "".join(c for c in display if unicodedata.category(c) != "Cf")
    if utf16_length(display) > 1550:
        raise EvoError("L’aperçu dépasse la taille autorisée. Raccourcis le texte.")
    return f"\n```\n{display}\n```", canonical, operation


async def prepare_admin(ctx, name, args) -> tuple[str, dict]:
    try:
        async with asyncio.timeout(15):
            preview, canonical, _ = await _plan(ctx, name, args)
    except (TimeoutError, discord.HTTPException):
        raise EvoError("Discord n’a pas pu vérifier la cible ou les permissions.") from None
    return preview, canonical


async def execute_admin(ctx, name, args) -> dict:
    if not isinstance(args, dict) or (
        args.get("guild"), args.get("actor"), args.get("channel"), args.get("name")
    ) != (str(ctx.guild.id), str(ctx.member.id), str(ctx.channel.id), name):
        raise EvoError("Cette proposition ne correspond pas à ta demande.")
    try:
        async with asyncio.timeout(15):
            preview, current, operation = await _plan(ctx, name, args.get("params"), refresh=True)
    except (TimeoutError, discord.HTTPException):
        raise EvoError("Vérification Discord impossible. Aucune opération lancée.") from None
    if current != args:
        raise EvoError("La cible ou la demande a changé. Demande un nouvel aperçu.")
    action = current["params"]["action"]
    log.info("evo admin start guild=%s actor=%s trigger=%s tool=%s action=%s",
             ctx.guild.id, ctx.member.id, ctx.trigger_id, name, action)
    try:
        async with asyncio.timeout(25):
            result = await operation()
    except (discord.Forbidden, discord.NotFound):
        raise EvoError("Discord refuse l’opération ou la cible n’existe plus.") from None
    except (TimeoutError, OSError, discord.HTTPException):
        raise EvoError("Résultat incertain. Vérifie Discord avant toute nouvelle tentative.") from None
    log.info("evo admin done guild=%s actor=%s trigger=%s tool=%s action=%s",
             ctx.guild.id, ctx.member.id, ctx.trigger_id, name, action)
    receipt = {"action_effectuee": True, "action": action}
    confirmation = "Discord a confirmé l’opération."
    if getattr(result, "id", None):
        receipt["id"] = str(result.id)
        confirmation += f" ID {result.id}."
    receipt["message"] = confirmation + (preview if len(preview) <= 355 else f" • {action.replace('_', ' ')}")
    return receipt
