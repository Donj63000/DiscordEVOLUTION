"""J'explique localement comment joindre Evo et ce qu'il peut proposer dans ce salon."""

from __future__ import annotations

import logging
import re

from utils.evo_config import EvoError, NANO, ids
from utils.evo_digest import digest_channels
from utils.evo_image_config import ImageConfig
from utils.evo_images import words
from utils.evo_operations import operations
from utils.evo_tools import available_schemas

log = logging.getLogger(__name__)

ROLE_HELP = (
    "👋 Tu as mentionné mon rôle. Pour me parler, mentionne directement **Evo.AI Bot Evolution** "
    "ou commence ton message par **Evo,** suivi de ta demande. "
    "Par exemple, écris `Evo, liste tes outils`."
)
QUESTION_HELP = (
    "Dans `/evo`, sélectionne le champ **question** et écris ta demande. "
    "Essaie `/evo question:liste tes outils` ou écris simplement `Evo, liste tes outils` "
    "dans le salon. Pour une retouche, tu peux aussi joindre une capture dans **image1**."
)
MENTION_HELP = (
    "Je suis là 🙂 Pose-moi ta question sur Dofus Rétro ou la guilde. "
    "Écris `Evo, liste tes outils` pour voir ce que je peux faire."
)
PLAIN_EVO = re.compile(r"^\s*/evo(?:\s+(?:question\s*:\s*)?(.*))?\s*$", re.I | re.S)
_ROLE = re.compile(r"^\s*<@&([0-9]{1,20})>")
_TOOLS = re.compile(
    r"(?:(?:salut|bonjour|evo|stp|svp) )*"
    r"(?:(?:peux tu|tu peux|pourrais tu|tu pourrais) (?:me )?)?"
    r"(?:(?:(?:liste[rz]?|donne[rz]?|montre[rz]?|affiche[rz]?|presente[rz]?)(?: moi)? "
    r"|quels? sont |quelles sont |c est quoi )?"
    r"(?:la liste (?:de |des ))?(?:(?:tous|toutes) )?(?:(?:tes|les|des) )?"
    r"(?:outils|capacites|fonctionnalites)(?: disponibles?)?"
    r"|quels outils (?:as tu|tu as|peux tu utiliser|utilises tu)"
    r"|que (?:sais|peux) tu faire|tu (?:sais|peux) faire quoi|ce que tu (?:sais|peux) faire)"
    r"(?: stp| svp| s il te plait)?"
)


def addresses_help_role(guild, content: str) -> bool:
    """Je n'utilise jamais le nom d'un rôle pour identifier le bot."""
    match = _ROLE.match(content)
    if not match:
        return False
    identifier = int(match[1])
    if identifier in {0, guild.id, guild.default_role.id}:
        return False
    if identifier == getattr(getattr(guild, "self_role", None), "id", None):
        return True
    try:
        configured = ids("EVO_HELP_ROLE_ID")
    except (EvoError, ValueError):
        log.debug("evo help role ignored reason=invalid_id guild_id=%s", guild.id)
        return False
    if len(configured) > 1:
        log.debug("evo help role ignored reason=multiple_ids guild_id=%s", guild.id)
    return configured == {identifier}


def help_request(question: str, *, prompt_if_empty=False) -> str | None:
    """Une demande composée ou une citation suit le parcours habituel."""
    if len(question) > 1200:
        return None
    raw = question.strip()
    if not raw or prompt_if_empty and not raw.strip(" !?."):
        return "mention" if prompt_if_empty else "question"
    if raw.startswith(('"', "'", "«", ">", "`")):
        return None
    key = words(raw)
    if key in {"aide", "aide evo", "help"}:
        return "question"
    return "tools" if _TOOLS.fullmatch(key) else None


def _image_settings(config, service=None, data=None):
    """Je compare la réservation intégrale aux mêmes plafonds que le compteur."""
    try:
        settings = getattr(service, "settings", None) or ImageConfig.from_env()
    except EvoError as exc:
        log.debug("evo image diagnostic unavailable reason=invalid_config")
        return None, str(exc)
    if not settings.enabled:
        return settings, "désactivées par le Staff"
    if settings.request_nano > config.daily_nano:
        return settings, "réservation impossible, EVO_IMAGE_REQUEST_USD dépasse EVO_DAILY_USD"
    if settings.request_nano > config.monthly_nano:
        return settings, "réservation impossible, EVO_IMAGE_REQUEST_USD dépasse EVO_MONTHLY_USD"
    if data:
        if data["blocked"] or settings.request_nano + data["used_nano"] > config.monthly_nano:
            return settings, "budget mensuel insuffisant ou bloqué"
        if settings.request_nano + data["day_nano"] > config.daily_nano:
            return settings, "budget journalier restant insuffisant"
    return settings, None


def image_diagnostic(config, data, service=None) -> str:
    settings, reason = _image_settings(config, service, data)
    log.debug("evo image diagnostic enabled=%s available=%s",
              bool(settings and settings.enabled), reason is None)
    if settings is None:
        return f"Images · configuration invalide. {reason}"
    status = reason or "configuration compatible, sous réserve des quotas individuels"
    return (
        f"Images · {status}\n"
        f"{settings.model} · réservation de {settings.request_nano / NANO:.6f} USD "
        f"· {_reference_limit(settings.max_inputs)}"
    )


def _reference_limit(count: int) -> str:
    return f"{count} référence{'s' if count > 1 else ''} au maximum"


def tool_inventory(ctx, *, service=None, deepen=False) -> str:
    """Je reprends les schémas autorisés sans appeler le modèle ni exécuter un outil."""
    tools = set(available_schemas())
    tools.update(spec["name"] for spec in operations(ctx, ""))
    lines = ["**Mes outils dans ce salon**"]

    def category(title, *options):
        labels = [label for name, label in options if name in tools and label]
        if labels:
            lines.append(f"• **{title}** · " + ", ".join(labels) + ".")

    config = ctx.config
    category("Discord", ("membres_discord", "membres"), ("roles_discord", "rôles"),
             ("salons_discord", "salons visibles"), ("salon_discord", "tes permissions"))
    if digest_channels(ctx):
        category("Discussions", ("actualites_discord", "résumés"),
                 ("rechercher_messages_discord", "recherche dans les messages accessibles"))
    single_guild = len(ctx.bot.guilds) == 1 and ctx.bot.guilds[0].id == ctx.guild.id
    jobs = single_guild and getattr(ctx.bot.get_cog("JobCog"), "initialized", False)
    directory = jobs and (config.public_member_data or config.public_job_data)
    category("Guilde", ("connaissances_guilde", "informations validées"),
             ("membre", "profils déclarés" if config.public_member_data else "ton profil"),
             ("definir_mon_metier", jobs and "tes métiers"),
             ("artisans", directory and "annuaire des artisans"))
    if getattr(ctx.bot.get_cog("ActiviteCog"), "initialized", False):
        category("Sorties", ("activites", "calendrier"), ("inscriptions_activite", "inscriptions"),
                 ("commande_sortie" if "commande_sortie" in tools else "creer_activite", "organisation"))
    wiki = ctx.bot.get_cog("DofusWikiCog")
    if wiki is not None and not getattr(wiki, "_closed", False):
        category("Dofus Rétro", ("fiche_objet", "objets"), ("recette", "recettes"),
                 ("monstre", "monstres"), ("sources_drop", "drops"),
                 ("chercher_equipements", "recherche et comparaison d’équipements"))
    atelier = not getattr(ctx.bot.get_cog("ExoCog"), "closed", True)
    category("Forgemagie", ("guide_fm", "conseils sur les runes"),
             ("ma_session_fm", atelier and "simulation dans ton atelier partagé"))
    calls = config.deep_max_calls if deepen else config.max_calls
    web = config.web_search_unavailable_reason(call_limit=calls) is None
    category("Sources", ("consulter_site", "consultation des sites autorisés"),
             ("rechercher_web", web and "recherche Web"))
    settings, reason = _image_settings(config, service)
    can_attach = ctx.ephemeral or getattr(ctx.channel.permissions_for(ctx.guild.me), "attach_files", False)
    if reason is None and can_attach:
        lines.append("• **Images** · création, retouche d’un avatar Discord ou d’une image, montage avec "
                     f"{_reference_limit(settings.max_inputs)}.")
    elif settings and settings.enabled and reason:
        lines.append("• **Images** · génération indisponible avec les réglages actuels.")
    if getattr(ctx, "gallery_store", None):
        category("Galerie", ("rechercher_personnage_visuel", "personnages partagés"),
                 ("rechercher_visuels_guilde", "visuels de guilde"),
                 ("rechercher_reference_jeu", "références du jeu"),
                 ("rechercher_personnage_visuel", "dépôt avec `/evo-galerie personnage`"))
    category("Commandes", ("catalogue_commandes", "aide sur tes commandes"),
             ("commande_discord", "préparation de commandes autorisées"),
             ("commande_native", "parcours Discord"))
    category("Staff selon les permissions", ("admin_membre", "modération"), ("admin_salon", "salons"),
             ("admin_role", "rôles"), ("admin_permissions", "permissions"),
             ("admin_message", "gestion des messages"),
             ("admin_message", getattr(ctx, "gallery_store", None) and "`/evo-galerie importer`"),
             ("etat_discord", "inventaire administratif privé"))
    lines.append("Je peux aussi préparer une annonce. Tu valides son aperçu avant publication.")
    log.debug("evo local tool inventory channel_id=%s categories=%s web=%s",
              ctx.channel.id, len(lines) - 2, web)
    return "\n".join(lines)
