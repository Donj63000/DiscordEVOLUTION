from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import re
from types import SimpleNamespace
import unicodedata

import discord

from utils.activity_data import ActivityError, PARIS, apply_draft, change_roster, validate_draft
from utils.channel_resolver import resolve_text_channel
from utils.command_policy import MANUAL_STAFF_COMMANDS, retired_slash_reason, unavailable_reason
from utils.evo_admin import is_staff
from utils.evo_config import EvoError, resolve_console_channel
from utils.evo_intents import normalized_when, words
from utils.evo_private_flow import PRIVATE_FORMS, run_private_workflow
from utils.evo_media import check_attachment_rights, validate_asset
from utils.evo_safety import clean, supplied_text_links, validate
from utils.slash_catalog import format_arguments, validate_values
from utils.slash_errors import SlashInputError
from utils.slash_support import PRIVATE_WORKFLOWS, invoke_from_component, invoke_from_confirmation_message, parse_message_reference


_MEMBER = frozenset({
    "aide", "ping", "regles", "staff", "calendrier", "objet", "recette", "equipement", "monstre",
    "rune aide", "rune calculer", "job aide", "job mes-metiers", "job liste", "job metiers",
    "job joueur", "job rechercher", "job ajouter", "job supprimer",
    "membre voir", "membre moi", "membre liste", "membre principal", "membre ajouter-mule", "membre retirer-mule",
    "profil voir", "profil rechercher", "profil score", "profil supprimer", "ladder",
    "stats voir", "stats tout", "stats membres", "stats presence",
    "sondage", "close_sondage", "activite aide", "activite liste", "activite info",
    "ticket", "avis", "profil modifier", "profil importer", "scan",
})
_STAFF = frozenset({
    "recrutement", "veteran", "accueil aide", "accueil statut", "accueil relance", "accueil reset",
    "warnings", "resetwarnings", "stats activer", "stats desactiver", "stats reinitialiser",
    "stats messages", "stats modifications", "stats suppressions", "stats reactions", "stats vocal",
    "defenderstatus", "job nettoyer", "organisation-sync", "musique", "annonce-list", "annonce-cancel",
    "membre supprimer", "clear aide", "clear console",
})
_ACTIONS = ("creer", "modifier", "annuler", "rejoindre", "quitter")
_ACTIVITY_ROUTES = frozenset("activite " + action for action in _ACTIONS)
_FIELDS = ("titre", "date", "lieu", "description", "capacite", "duree")
_RANGES = {"niveau": (1, 200), "niveau_min": (1, 200), "quantite": (1, 10000), "jet": (1, 10000)}


def _staff_access(ctx):
    return is_staff(ctx)


def _routes(ctx, *, include_manual=False):
    catalog = ctx.bot.get_cog("SlashCommandsCog")
    if catalog is None or len(ctx.bot.guilds) != 1 or ctx.bot.guilds[0].id != ctx.guild.id:
        return {}
    allowed = _MEMBER | _ACTIVITY_ROUTES
    if _staff_access(ctx):
        allowed |= _STAFF
        if include_manual:
            allowed |= MANUAL_STAFF_COMMANDS
    routes = {}
    for path, route in catalog.routes.items():
        name = " ".join(path)
        if name not in allowed or route.path != path or retired_slash_reason(path) or unavailable_reason(route.target):
            continue
        command = ctx.bot.get_command(route.target)
        if (command is None or command.qualified_name != route.target or route.target.split()[0] != path[0]
                or any(not item.enabled or item.hidden for item in [command, *command.parents])):
            continue
        routes[name] = route
    return routes


def _schema(name, description, properties):
    return {
        "type": "function", "name": name, "description": description, "strict": True,
        "parameters": {"type": "object", "additionalProperties": False,
                       "properties": properties, "required": list(properties)},
    }


def _optional_text(length):
    return {"type": ["string", "null"], "maxLength": length}


def _schemas(routes):
    schemas = []
    actions = [action for action in _ACTIONS if "activite " + action in routes]
    if actions:
        schemas.append(_schema(
            "commande_sortie",
            "Prépare une sortie/donjon après confirmation. Pour créer, demande titre et horaire de Paris "
            "(demain 21h, vendredi 20h30 ou JJ/MM/AAAA HH:MM). Sinon activite = ID ou titre exact. "
            "Durée en minutes. Mets null pour les champs absents. N'invente pas de date.",
            {"action": {"type": "string", "enum": actions}, "activite": _optional_text(90),
             "titre": _optional_text(85), "date": _optional_text(80), "lieu": _optional_text(120),
             "description": _optional_text(600),
             "capacite": {"type": ["integer", "null"], "minimum": 1, "maximum": 100},
             "duree": {"type": ["integer", "null"], "minimum": 1, "maximum": 10080}},
        ))
    names = sorted(routes.keys() - _ACTIVITY_ROUTES)
    if names:
        formats = []
        for name in names:
            options = [o.name + ("?" if o.default is not ... else "") for o in routes[name].options]
            if options:
                formats.append(f"{name}({','.join(options)})")
        schemas.append(_schema(
            "commande_discord",
            "Exécute après validation une commande du bot en tant que demandeur. Options en ordre, "
            "chaînes, ? facultatif, membre par ID Discord, sinon []. Sondage choix séparés par |, "
            "durée JJ:HH:MM. " + ", ".join(formats),
            {"commande": {"type": "string", "enum": names},
             "options": {"type": "array", "maxItems": 4, "items": {"type": "string", "maxLength": 800}}},
        ))
    return schemas


def command_schemas(ctx):
    from utils.evo_native import native_schema

    schemas = _schemas(_routes(ctx))
    native = native_schema(ctx)
    if native:
        schemas.append(native)
    return schemas


def command_inventory(ctx, *, page=1, recherche=""):
    from utils.evo_native import native_commands

    query = words(recherche)
    rows = {
        name: (route.description, "commande manuelle du Staff" if name in MANUAL_STAFF_COMMANDS else "commande confirmée")
        for name, route in _routes(ctx, include_manual=True).items()
    }
    for name, cmd in native_commands(ctx).items():
        rows[name] = (cmd.description, "parcours Discord")
    catalog = ctx.bot.get_cog("SlashCommandsCog")
    menu = getattr(catalog, "activity_context_menu", None)
    if menu is not None and "activite creer" in rows:
        rows[menu.name] = ("Proposer une activité à partir du message sélectionné.", "menu contextuel Discord")
    selected = [{"commande": name if mode == "menu contextuel Discord" else "/" + name,
                 "description": clean(description, 100), "parcours": mode}
                for name, (description, mode) in sorted(rows.items())
                if not query or query in words(name + " " + description)]
    start = (page - 1) * 20
    return {"commandes": selected[start:start + 20], "page": page, "total": len(selected),
            "suite": start + 20 < len(selected)}


def _safe_text(text):
    if (clean(text, 1200) != text or re.search(r"@|<[#:]|[\r\n\t]", text)
            or any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in text)):
        raise EvoError("Retire les mentions, secrets et caractères de contrôle avant de confirmer.")
    return text.strip()


def _visible(ctx, channel):
    console = resolve_console_channel(ctx.guild)
    return bool(
        channel and getattr(channel.guild, "id", None) == ctx.guild.id
        and channel.id != getattr(console, "id", None)
        and (getattr(ctx, "ephemeral", False) or ctx.readable_here(channel))
        and all(channel.permissions_for(who).view_channel and channel.permissions_for(who).read_message_history
                for who in (ctx.member, ctx.guild.me))
    )


def _publication(ctx, channel):
    if not _visible(ctx, channel) or not all(
        channel.permissions_for(who).send_messages for who in (ctx.member, ctx.guild.me)
    ):
        raise EvoError("Salon de publication introuvable ou permissions de publication insuffisantes.")
    return str(channel.id)


def _record(ctx, cog, query):
    text = (query or "").strip().removeprefix("#")
    if not words(text):
        raise EvoError("Indique le numéro de la sortie à modifier.")
    choices = []
    for record in cog.events_for_guild(ctx.guild.id).values():
        identifier = str(record["id"])
        match = identifier == text if text.isdigit() else words(record["titre"]) == words(text)
        if not match or record.get("cancelled") or not record.get("message_id"):
            continue
        if not text.isdigit() and datetime.fromisoformat(record["starts_at"]) <= cog.now():
            continue
        if _visible(ctx, ctx.guild.get_channel(int(record.get("channel_id") or 0))):
            choices.append(record)
    if len(choices) != 1:
        raise EvoError("Sortie introuvable ou ambiguë. Indique son numéro dans /activite liste.")
    return choices[0]


def _date(record):
    return datetime.fromisoformat(record["starts_at"]).astimezone(PARIS).strftime("%d/%m/%Y %H:%M")


def _activity_plan(ctx, args):
    cog = ctx.bot.get_cog("ActiviteCog")
    if cog is None:
        raise EvoError("Calendrier des sorties indisponible.")
    actor = SimpleNamespace(guild=ctx.guild, author=ctx.member)
    cog._guard(actor)
    action = args["action"]
    if action in {"creer", "rejoindre"}:
        cog._require_validated(actor)
    params = dict(args)
    values = {}
    for key in _FIELDS:
        value = params[key]
        if value is not None:
            params[key] = values[key] = _safe_text(value) if isinstance(value, str) else value
    state = {}
    label = ""
    if action == "creer":
        if args["activite"] is not None or not values.get("titre") or not values.get("date"):
            raise EvoError("Pour créer un donjon, précise son titre et son horaire.")
    else:
        record = _record(ctx, cog, args["activite"])
        params["activite"] = str(record["id"])
        state.update(revision=int(record.get("revision", 0)), source=str(record["message_id"]),
                     salon=str(record["channel_id"]), createur=str(record["creator_id"]))
        label = f" #{params['activite']} · {clean(record['titre'], 85)} · {_date(record)} Paris"
        if action in {"modifier", "annuler"}:
            if (record["creator_id"] != ctx.member.id and not _staff_access(ctx)) or not cog.can_modify(actor, record):
                raise EvoError("Seuls le créateur de cette sortie et le Staff peuvent la modifier ou l’annuler.")
        if action != "modifier" and values:
            raise EvoError("Cette action attend uniquement le numéro ou le titre exact de la sortie.")
        if action in {"rejoindre", "quitter"}:
            change_roster(deepcopy(record), ctx.member.id, "join" if action == "rejoindre" else "leave", now=cog.now())
        if action == "modifier":
            if not values:
                raise EvoError("Indique les changements souhaités.")
            values = {
                "titre": record["titre"], "lieu": record.get("lieu", ""), "date": _date(record),
                "capacite": record.get("capacity", 8), "duree": record.get("duration_minutes", 180),
                "description": record.get("description", ""), **values,
            }
    if action in {"creer", "modifier", "annuler"}:
        state["destination"] = _publication(ctx, cog._resolve_organisation_channel(ctx.guild))
        label += f" · publication dans <#{state['destination']}>"
    if getattr(ctx, "media_intent", None) or getattr(ctx, "media_asset", None):
        if action != "creer":
            raise EvoError("Cette affiche est prévue pour la création d’une sortie.")
        target = cog._resolve_organisation_channel(ctx.guild)
        check_attachment_rights(ctx, target)
        asset = getattr(ctx, "media_asset", None)
        if asset:
            state["affiche"] = asset.digest
            label += f" · affiche jointe {asset.image.filename}"
    if action in {"modifier", "annuler"}:
        label += " · notification des inscrits et de la liste d’attente"
    if action in {"creer", "modifier"}:
        values["date"] = normalized_when(values["date"])
        draft = validate_draft(values, now=cog.now())
        if action == "modifier":
            apply_draft(deepcopy(record), draft, revision=state["revision"])
        values["date"] = params["date"] = _date(draft)
        values["capacite"] = draft["capacity"]
        values["duree"] = draft["duration_minutes"]
        label += (f"\n{draft['titre']} · {values['date']} Paris · {draft['capacity']} places · "
                  f"{draft['duration_minutes']} min")
        for key in ("lieu", "description"):
            if params[key] is not None:
                label += f"\n{key} = {params[key] or '(effacer)'}"
    route_name = "activite " + action
    arguments = action + (f" {params['activite']}" if params["activite"] else "")
    return route_name, label, params, state, arguments, values


def _option(ctx, route, option, value):
    if option.annotation is discord.Member:
        match = re.fullmatch(r"(?:<@!?([0-9]{1,20})>|([0-9]{1,20}))", value)
        member = ctx.guild.get_member(int(match[1] or match[2])) if match else None
        if member is None:
            raise EvoError("Indique l’identifiant Discord exact d’un membre de ce serveur.")
        return member
    value = _safe_text(value)
    if option.name in _RANGES:
        low, high = _RANGES[option.name]
        if route.target == "job":
            high = 100
        if not re.fullmatch(r"[0-9]{1,5}", value) or not low <= int(value) <= high:
            raise EvoError(f"{option.name} doit être compris entre {low} et {high}.")
        return int(value)
    if option.annotation is not str:
        raise EvoError("Paramètre non pris en charge par cette commande.")
    return value


def _discord_plan(ctx, routes, args):
    from slash_commands import generic_arguments

    name = args["commande"]
    route = routes[name]
    if route.target in PRIVATE_WORKFLOWS - {"ticket", "avis", "profil set"} and not ctx.ephemeral:
        raise EvoError("Cette commande demande une réponse privée. Utilise /evo prive:true pour la demander.")
    if len(args["options"]) > len(route.options):
        raise EvoError("Trop de paramètres pour cette commande.")
    supplied = {
        option.name: _option(ctx, route, option, value)
        for option, value in zip(route.options, args["options"])
    }
    values = validate_values(route, supplied)
    if name == "clear console":
        confirmation = supplied.get("confirmation", "")
        console = resolve_console_channel(ctx.guild)
        if (not confirmation or confirmation not in ctx.request_text or console is None
                or not all(console.permissions_for(who).manage_messages
                           and console.permissions_for(who).view_channel for who in (ctx.member, ctx.guild.me))):
            raise EvoError("Le nettoyage exige la confirmation explicite du demandeur et les droits sur la console.")
    if name == "scan" and values.get("lien") not in supplied_text_links(ctx.request_text):
        raise EvoError("Le scan nécessite un lien fourni explicitement par le demandeur.")
    if route.mode == "message_reference":
        if not _visible(ctx, ctx.channel):
            raise EvoError("L'historique du salon doit être accessible au membre et au bot.")
        values["_evo_reference"] = parse_message_reference(
            values["message"], guild_id=ctx.guild.id, channel_id=ctx.channel.id,
        )
    if route.mode == "generic":
        arguments = generic_arguments(ctx.bot.get_command(route.target), route, values)
    else:
        arguments = format_arguments(route, values)
    if name == "job rechercher" and (
        words(values["metier"]).split(" ", 1)[0] in {"add", "del", "prune", "me", "liste"}
        or not re.fullmatch(r"[A-Za-zÀ-ÖØ-öø-ÿŒœ ’'-]+", values["metier"])
    ):
        raise EvoError("Indique un nom de métier.")
    if name == "profil supprimer" and arguments and not _staff_access(ctx):
        raise EvoError("Pour supprimer ton propre profil, ne donne aucun nom.")
    if name == "musique" and arguments != "stop" and not re.fullmatch(
        r"https://(?:(?:www\.|music\.)?youtube\.com/(?:watch|playlist)\?|youtu\.be/)[A-Za-z0-9_&=?-]+", arguments
    ):
        raise EvoError("Indique un lien YouTube HTTPS ou stop.")
    state = {}
    label = ""
    if name == "profil supprimer":
        label = " · profil du personnage indiqué" if arguments else " · ton propre profil"
    if name in {"sondage", "close_sondage"}:
        from sondage import ANNONCE_CHANNEL_FALLBACK, POLL_STORAGE

        if name == "sondage":
            destination = resolve_text_channel(
                ctx.guild, id_env="ANNONCE_CHANNEL_ID", name_env="ANNONCE_CHANNEL_NAME",
                default_name=ANNONCE_CHANNEL_FALLBACK,
            )
            state["destination"] = _publication(ctx, destination)
        else:
            poll = POLL_STORAGE.get(int(values["message"]))
            if (not poll or poll.get("guild_id", ctx.guild.id) != ctx.guild.id
                    or (poll.get("author_id") != ctx.member.id and not _staff_access(ctx))
                    or not _visible(ctx, ctx.guild.get_channel(poll["channel_id"]))):
                raise EvoError("Sondage inaccessible ou clôture non autorisée.")
            state["destination"] = str(poll["channel_id"])
        label += f" · salon <#{state['destination']}>"
    params = {"commande": name, "options": []}
    for key, value in supplied.items():
        canonical = str(value.id if isinstance(value, discord.Member) else value)
        params["options"].append(canonical)
        label += f"\n{key} = {canonical}"
    return name, label, params, state, arguments, values


def _resolve(ctx, name, args):
    routes = _routes(ctx)
    schema = next((item for item in _schemas(routes) if item["name"] == name), None)
    if schema is None or type(ctx.trigger_id) is not int:
        raise EvoError("Commande indisponible dans ce contexte.")
    try:
        validate(args, schema["parameters"])
        if name == "commande_sortie":
            result = _activity_plan(ctx, args)
        else:
            result = _discord_plan(ctx, routes, args)
    except (ActivityError, SlashInputError) as exc:
        raise EvoError(str(exc)) from None
    except (ValueError, OverflowError, TypeError, KeyError):
        raise EvoError("Commande ou paramètres invalides. Vérifie les options proposées.") from None
    route_name, label, params, state, arguments, values = result
    preview = f"/{route_name}" + discord.utils.escape_markdown(label)
    if len(preview.encode("utf-16-le")) > 2100:
        raise EvoError("Raccourcis les paramètres pour afficher une confirmation complète.")
    route = routes[route_name]
    plan = {
        "outil": name, "parametres": params, "etat": state, "cible": route.target,
        "serveur": str(ctx.guild.id), "salon": str(ctx.channel.id), "membre": str(ctx.member.id),
        "demande": str(ctx.trigger_id), "apercu": preview,
    }
    return plan, arguments, values


async def prepare_command(ctx, name, args):
    await ctx.ensure_access()
    if name == "commande_native":
        from utils.evo_native import native_plan

        plan = native_plan(ctx, args)
        return plan["apercu"], plan
    plan, _, _ = _resolve(ctx, name, args)
    if name == "commande_sortie" and getattr(ctx, "prepare_media", None):
        from utils.evo_publication import resolve_destination

        target = await resolve_destination(ctx, plan["etat"]["destination"])
        await ctx.prepare_media(plan["apercu"])
        await validate_asset(ctx, target.id)
        plan, _, _ = _resolve(ctx, name, args)
    return plan["apercu"], plan


def _message_source_valid(ctx, source):
    if (not isinstance(source, discord.Message) or source.guild is None
            or source.guild.id != ctx.guild.id or source.channel.id != ctx.channel.id
            or source.author.id != ctx.member.id or source.author.bot or source.webhook_id is not None
            or source.type not in {discord.MessageType.default, discord.MessageType.reply}
            or source.edited_at is not None or type(ctx.trigger_id) is not int):
        return False
    if ctx.ephemeral and source is ctx.origin_message:
        return source.id == ctx.trigger_id
    age = (discord.utils.utcnow() - source.created_at).total_seconds()
    return source.id > ctx.trigger_id and -10 <= age <= 120


async def execute_command(ctx, name, args):
    if not isinstance(args, dict) or not isinstance(args.get("parametres"), dict):
        raise EvoError("Plan de commande invalide.")
    interaction = getattr(ctx, "interaction", None)
    source = getattr(ctx, "confirmation_message", None)
    delivery = "en MP" if ctx.ephemeral and interaction is None else "en privé" if ctx.ephemeral else "dans cette conversation"

    async def revalidate():
        await ctx.ensure_access()
        if interaction is None:
            if not _message_source_valid(ctx, source):
                raise EvoError("Confirmation écrite absente, expirée ou étrangère à cette demande.")
        elif (source is not None or interaction.user.id != ctx.member.id
                or interaction.guild_id != ctx.guild.id or interaction.channel_id != ctx.channel.id
                or interaction.message is None or interaction.is_expired()
                or interaction.message.channel.id != ctx.channel.id):
            raise EvoError("Confirmation absente, expirée ou étrangère à cette demande.")
        plan, arguments, values = _resolve(ctx, name, args["parametres"])
        if plan != args:
            raise EvoError("La cible ou son état a changé. Vérifie les données et refais ta demande.")
        if name == "commande_sortie" and args["etat"].get("affiche"):
            from utils.evo_publication import resolve_destination

            target = await resolve_destination(ctx, args["etat"]["destination"])
            await validate_asset(ctx, target.id)
        return arguments, values

    arguments, values = await revalidate()
    if name == "commande_sortie":
        async def guard():
            try:
                await revalidate()
            except EvoError as exc:
                raise ActivityError(str(exc)) from None

        key = f"evo:{ctx.guild.id}:{ctx.member.id}:{ctx.trigger_id}"
        values.update(_before_activity_write=guard, _creation_key=key, _membership_key=key,
                      _revision=args["etat"].get("revision"))
        if args["etat"].get("affiche"):
            values["_media_asset"] = ctx.media_asset
    async def invoke():
        private = ctx.ephemeral or args["cible"] in PRIVATE_FORMS
        if args["cible"] == "annonce-cancel":
            values["_evo_cancel_scheduled_only"] = True
        if interaction is None:
            return await invoke_from_confirmation_message(
                ctx.bot, source, args["cible"], arguments, values=values, private_response=private,
            )
        return await invoke_from_component(
            ctx.bot, interaction, args["cible"], arguments, values=values, defer_response=False,
            include_actor_mention=False, followup_only=True,
            private_response=private,
        )
    if args["cible"] in PRIVATE_FORMS:
        result = await run_private_workflow(ctx, args["cible"], values, invoke)
        if isinstance(result, dict):
            return result
    else:
        result = await invoke()
    delivery_failed = getattr(result, "delivery_failed", False)
    if getattr(result, "activity_committed", False):
        message = "Modification enregistrée dans le calendrier."
        if result.command_failed:
            message += " Vérifie la publication et les notifications avant toute autre action."
        if delivery_failed:
            message += f" Envoi du reçu {delivery} impossible. Vérifie le calendrier."
        receipt = {"action_effectuee": True, "message": message}
        if args["parametres"].get("action") == "creer":
            link = getattr(result, "activity_publication_link", None)
            url = ctx.source(link) if isinstance(link, str) else ""
            receipt.update(publication_complete=bool(url), sources=[url] if url else [])
            receipt["message"] += f" Fiche publiée : {url}" if url else " Publication de la fiche en attente de confirmation."
        return receipt
    if delivery_failed:
        raise EvoError(f"Impossible de transmettre le résultat {delivery}. Vérifie l’état de la commande avant de réessayer.")
    if result is None or result.command_failed or name == "commande_sortie":
        raise EvoError("La commande n’a pas confirmé le résultat. Consulte son retour avant de réessayer.")
    destination = "sa réponse privée" if ctx.ephemeral else "sa réponse dans cette conversation"
    return {"commande_executee": True,
            "message": f"Commande /{args['parametres']['commande']} transmise. Consulte {destination}."}
