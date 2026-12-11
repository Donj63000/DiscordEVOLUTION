from __future__ import annotations

import asyncio
from copy import copy
from dataclasses import dataclass
import json
import logging
import re
import time

import discord

from utils.dofus_wiki import search_key
from utils.evo_admin import (
    admin_read, admin_read_schemas, admin_read_valid, admin_schemas, execute_admin, is_staff, prepare_admin,
)
from utils.evo_commands import command_schemas, execute_command, prepare_command
from utils.evo_config import EvoError
from utils.evo_digest import digest_channels, digest_valid, guild_digest, read_discord_message, search_discord_messages
from utils.evo_discord_info import native_reads_valid
from utils.evo_discord_reading import NATIVE_READS, native_question
from utils.evo_messages import utf16_length
from utils.evo_routing import is_writing_request, publication_target
from utils.evo_publication import PUBLICATION_TOOL, execute_publication, prepare_publication
from utils.evo_safety import clean, json_text, output_text, parse_arguments
from utils.evo_tools import number, text, tool
from utils.evo_trace import details_view, observed, selected

log = logging.getLogger(__name__)
NO_MENTIONS = discord.AllowedMentions.none()
READS = {
    spec["schema"]["name"]: spec["schema"]
    for spec in (
        tool("actualites_discord", "Discussions Discord, annonces et faits récents. Par défaut 3 jours, "
             "recherche et salon vides pour l'ensemble. Au-delà de 30 jours, cible un salon ou des mots-clés. "
             "La collecte indique ses limites et sa couverture.",
             {"jours": number(1, 365), "recherche": text(maximum=120), "salon": text(maximum=100)}),
        tool("lire_message_discord", "Lit directement le message dont le membre fournit le lien Discord, "
             "même ancien. Inclut texte des embeds. Le salon doit être accessible ici.", {"lien": text(maximum=240)}),
        tool("rechercher_messages_discord", "Recherche dans l'index Discord les messages contenant les mots demandés, "
             "jusqu'à 365 jours. recherche obligatoire, salon vide pour les salons autorisés. "
             "25 résultats par page, commence page 1. Le total est estimé ; une page vide ou courte ne prouve pas une absence.",
             {"recherche": text(maximum=120), "salon": text(maximum=100), "jours": number(1, 365), "page": number(1, 400)}),
        tool("plan_discord", "Organisation du serveur et salons lisibles, par pages de 40. "
             "Utilise une recherche vide pour tout voir.", {"recherche": text(maximum=80), "page": number(1, 30)}),
    )
}
_RECAP = re.compile(
    r"\b(?:quoi (?:de )?neuf|quoi de nouveau|rat[eé] quoi|qu est ce que j ai (?:loupe|rate)|"
    r"que s est il passe|qu est ce qui s est passe|recap(?:itulatif)?|resume|synthese|dernieres nouvelles|"
    r"nouveautes (?:du|sur le) (?:didi|serveur|discord)|"
    r"(?:messages|discussions|conversations|salons|canaux|didi|discord|serveur|guilde)\b.*"
    r"(?:derniers jours|depuis|cette semaine|important|en ce moment)|"
    r"(?:resume|synthese|bilan|actualites|infos|nouvelles)\b.*"
    r"(?:messages|discussions|conversations|salons?|canaux|didi|discord|serveur|guilde))\b"
)


def recap_request(question):
    key = search_key(question)
    if re.match(r"^(?:corrige|traduis|reformule|reecris)\b", key):
        return False
    if re.search(r"\b(?:recap(?:itulatif)?|resume|synthese|bilan)\b.*\b(?:derniers jours|cette semaine|depuis hier)\b", key):
        return True
    return bool(_RECAP.search(key) and (
        re.search(r"\b(?:didi|discord|guilde|serveur|salons?|canaux|ici|messages|discussions|conversations)\b", key)
        or re.fullmatch(
            r"(?:(?:bonjour|salut|evo|alors) )*(?:quoi (?:de )?neuf|quoi de nouveau|"
            r"que s est il passe|qu est ce qui s est passe|j ai rate quoi|qu est ce que j ai rate)"
            r"(?: (?:en ce moment|depuis hier|hier|aujourd hui|ces (?:\d+ )?derniers jours|cette semaine|stp|svp))*", key)
    ))


def simple_digest(question):
    key = search_key(question)
    if re.fullmatch(
        r"(?:(?:bonjour|salut|evo|alors) )*(?:quoi (?:de )?neuf|quoi de nouveau|j ai rate quoi|"
        r"que s est il passe|qu est ce qui s est passe)(?: (?:en ce moment|ces derniers jours|"
        r"sur (?:le |notre )?(?:didi|discord|serveur)|dans la guilde|ici|stp|svp))*", key,
    ):
        return {"jours": 3, "recherche": "", "salon": ""}
    return None


def discord_task(question):
    if publication_target(question) is not None:
        return True
    key = search_key(question)
    if re.search(r"\b(?:supprime|efface|retire|epingle|desepingle)\b.*\bmessage\b", key):
        return bool(re.search(r"discord\.com/channels/|\b\d{15,20}\b", question))
    return bool(re.search(
        r"\b(?:bannis|bannir|debannis|kick|ban|expulse|isole|timeout|mute|demute|deconnecte|"
        r"organise|programme|planifie|renomme|deplace|verrouille|deverrouille|"
        r"(?:ajoute|retire|donne|cree|ouvre|ferme|supprime|modifie|annule|lance|publie|envoie)"
        r"\b.{0,80}\b(?:salon|canal|categorie|role|activite|sortie|donjon|sondage|vocal|forum|message))\b", key,
    ))


def private_by_default(ctx, question):
    return False


def history_plan(question, cursor=None):
    if not isinstance(question, str) or discord_task(question):
        return None
    key = search_key(question)
    cursor = cursor if isinstance(cursor, dict) else {}
    name, previous = cursor.get("outil"), cursor.get("parametres", {})
    if name in {"rechercher_messages_discord", "plan_discord"} and isinstance(previous, dict):
        page = re.fullmatch(r"(?:la )?(?:page )?(\d{1,3})(?: stp| svp)?", key)
        following = re.fullmatch(r"(?:et )?(?:la )?(?:suite|page suivante|continue|continuer|continue la liste|les autres)(?: stp| svp)?", key)
        if type(previous.get("page")) is int and (page or following):
            target_page = int(page[1]) if page else previous["page"] + 1
            maximum = 400 if name == "rechercher_messages_discord" else 30
            if not 1 <= target_page <= maximum:
                raise EvoError(f"Choisis une page entre 1 et {maximum}.")
            return name, {**previous, "page": target_page}
    links = re.findall(r"https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/channels/\d{1,20}/\d{1,20}/\d{1,20}", question)
    if len(links) != 1 or question.lstrip().startswith(('"', "'", "«", ">", "`")):
        return None
    remaining = question.replace(links[0], "")
    instruction = search_key(remaining)
    if (re.search(r"\b(?:et|puis|ensuite|ainsi que)\b", instruction)
            or re.search(r"\b(?:roles?|membres?|permissions?|droits)\b", instruction)):
        return None
    read_intent = re.match(r"^(?:(?:evo|bonjour|salut|stp|svp|peux tu|tu peux|pourrais tu|tu pourrais|me|m) )*"
                           r"(?:lis|lire|consulte|montre|resume|resumer|analyse|explique)\b", instruction)
    if is_writing_request(question) and (not read_intent or re.search(r'["«»“”\n]', remaining)):
        return None
    if not instruction or read_intent or re.search(r"\b(?:contient|dit)\b", instruction):
        return "lire_message_discord", {"lien": links[0]}
    return None


def operations(ctx, question):
    if recap_request(question):
        selected = [READS["actualites_discord"]]
        if re.search(r"\b(?:retrouve|cherche|recherche|historique|anciens?)\b|discord(?:app)?\.com/channels/", question, re.I):
            selected.extend(READS[name] for name in ("rechercher_messages_discord", "lire_message_discord"))
        if native_question(question):
            selected.extend(NATIVE_READS.values())
        return selected
    return [*READS.values(), *command_schemas(ctx), *admin_read_schemas(ctx), *admin_schemas(ctx)]


def confirmation_choice(content):
    key = " ".join(content.strip().casefold().rstrip(".!").split())
    if key in {"confirme", "je confirme", "oui je confirme", "oui, je confirme", "valide", "je valide"}:
        return True
    if key in {"annule", "j’annule", "j'annule", "non annule", "non, annule", "abandonne"}:
        return False
    return None


def check_sources(ctx):
    if not native_reads_valid(ctx):
        raise EvoError("Les permissions de lecture Discord ont changé. Consultation interrompue.")
    if ctx.inspected_staff and not (ctx.ephemeral and is_staff(ctx) and admin_read_valid(ctx)):
        raise EvoError("Les permissions administratives ont changé. Consultation interrompue.")
    if ctx.digest_channels and not digest_valid(ctx):
        raise EvoError("Les droits de lecture ont changé. Synthèse interrompue.")


def _inventory(ctx, recherche, page):
    key = search_key(recherche)
    channels = [c for c in digest_channels(ctx) if key in search_key(c.name)]
    selected = channels[(page-1)*40:page*40]
    ctx.digest_channels.update(channel.id for channel in selected)
    ctx.digest_report = f"Plan du serveur · page {page} · {len(channels)} salons et fils accessibles correspondant à la recherche"
    return {
        "total": len(channels), "page": page, "suite": len(channels) > 40 * page,
        "salons": [{"nom": clean(c.name, 75), "id": str(c.id), "type": str(getattr(c, "type", "texte"))}
                   for c in selected],
    }


async def discord_read(ctx, name, arguments):
    selected(ctx, name)
    try:
        result = await _read(ctx, name, arguments)
    except (EvoError, TimeoutError):
        observed(ctx, name, {"erreur": "Consultation interrompue"})
        raise
    observed(ctx, name, result)
    return result


async def _read(ctx, name, arguments):
    await ctx.ensure_access()
    if name == "actualites_discord":
        result = await guild_digest(ctx, **arguments)
    elif name == "lire_message_discord":
        result = await read_discord_message(ctx, **arguments)
    elif name == "rechercher_messages_discord":
        result = await search_discord_messages(ctx, **arguments)
    elif name == "etat_discord":
        if not ctx.ephemeral or not is_staff(ctx):
            raise EvoError("Lecture administrative réservée au Staff.")
        ctx.inspected_staff = True
        result = await admin_read(ctx, **arguments)
    elif name == "plan_discord":
        result = _inventory(ctx, **arguments)
    else:
        raise EvoError("Lecture Discord non disponible.")
    check_sources(ctx)
    return result


def digest_answer(ctx, result, rendered):
    check_sources(ctx)
    links = [row["source"] for row in reversed(result.get("messages", ()))
             if row.get("source") in ctx.sources]
    extra = ""
    if links and not any(link in rendered for link in links):
        extra = "\nMessages sources · " + " · ".join(
            f"[{index}]({link})" for index, link in enumerate(links[:3], start=1)
        )
    footer = extra + ("\n\n" + ctx.digest_report if ctx.digest_report else "")
    return output_text(rendered, ctx.sources, ctx.config.response_chars - utf16_length(footer)) + footer


@dataclass(frozen=True)
class Proposal:
    steps: tuple[tuple[str, str], ...]
    preview: str
    body: str = ""


async def prepare_image_only(ctx):
    from utils.evo_publication import resolve_destination

    channel = await resolve_destination(ctx, ctx.media_intent["destination"])
    ctx.publication_target = str(channel.id)
    ctx.image_only = True
    name = PUBLICATION_TOOL["name"]
    call = {"name": name, "arguments": json_text({"salon": str(channel.id), "texte": ""})}
    selected(ctx, name)
    return await prepare_proposal(ctx, [call], {name: PUBLICATION_TOOL})


async def prepare_proposal(ctx, calls, offered):
    if not calls or len(calls) > min(3, ctx.config.max_tools):
        raise EvoError("Précise au maximum trois actions administratives ou une commande à la fois.")
    if len(calls) > 1 and not all(call["name"].startswith("admin_") for call in calls):
        raise EvoError("Demande une commande à la fois. Aucune action effectuée.")
    steps, previews, body = [], [], ""
    for call in calls:
        name = call["name"]
        media = getattr(ctx, "media_intent", None)
        if media and name != ("commande_sortie" if media["operation"] == "activite" else PUBLICATION_TOOL["name"]):
            raise EvoError("Cette opération ne correspond pas à la demande avec affiche.")
        if name not in offered or not (name.startswith(("admin_", "commande_")) or name == PUBLICATION_TOOL["name"]):
            raise EvoError("Opération indisponible pour ce membre ou dans ce salon.")
        await ctx.ensure_access()
        args = parse_arguments(call["arguments"], offered[name]["parameters"],
                               max_bytes=40000 if name == PUBLICATION_TOOL["name"] else 4096)
        if name == PUBLICATION_TOOL["name"]:
            preview, canonical = await prepare_publication(ctx, args)
            if canonical.get("apercu_fichier"):
                body = canonical["texte"]
        elif name.startswith("admin_"):
            if not is_staff(ctx):
                raise EvoError("Administration réservée au Staff autorisé.")
            preview, canonical = await prepare_admin(ctx, name, args)
        else:
            preview, canonical = await prepare_command(ctx, name, args)
        step = name, json_text(canonical)
        if step in steps:
            raise EvoError("Opération répétée. Aucune action effectuée.")
        steps.append(step)
        previews.append(f"{len(steps)}. {preview}")
    warning = "\nExécution dans cet ordre, arrêt au premier échec sans annuler les étapes réussies." if len(steps) > 1 else ""
    prompt = ("Réponds à ce message par « confirme » ou « annule »."
              if ctx.origin_message is not None else "Tu peux aussi me dire « confirme » ou « annule » via /evo dans ce salon.")
    preview = ("**Evo · Confirmation requise**\n" + "\n".join(previews) + warning
               + "\nValable deux minutes. Rien n’a encore été exécuté. " + prompt)
    if utf16_length(preview) > 1850 or clean(preview, 2000) != preview:
        raise EvoError("Aperçu trop long ou contenant des caractères sensibles. Simplifie ta demande.")
    ctx.proposal = Proposal(tuple(steps), preview, body)
    return preview


class Approval(discord.ui.View):
    def __init__(self, cog, ctx):
        super().__init__(timeout=120)
        self.cog = cog
        self.ctx = ctx
        self.plan = ctx.proposal
        self.version = cog._state_version
        self.key = ctx.session_key
        self.deadline = time.monotonic() + 120
        self.message = None
        self.claimed = False
        self.direct = ctx.ephemeral and ctx.origin_message is not None

    def discard(self):
        if self.cog._proposals.get(self.key) is self:
            self.cog._proposals.pop(self.key)
        if not self.claimed:
            self.ctx.media_asset = None
        self.stop()

    async def on_timeout(self):
        self.discard()
        if self.message is not None and not self.claimed:
            try:
                await self.message.edit(content="Proposition expirée. Aucune action effectuée.", view=None,
                                        allowed_mentions=NO_MENTIONS)
            except discord.DiscordException as exc:
                log.debug("evo approval expiry failed type=%s", type(exc).__name__)

    def _valid(self, member_id):
        return (not self.claimed and not self.is_finished() and self.message is not None
                and self.cog._proposals.get(self.key) is self and self.key[2] == member_id
                and self.version == self.cog._state_version and time.monotonic() < self.deadline)

    def _authorized(self, interaction):
        return (self._valid(interaction.user.id)
                and interaction.guild_id == (None if self.direct else self.key[0])
                and interaction.channel_id == (self.message.channel.id if self.direct else self.ctx.channel.id)
                and getattr(interaction.message, "id", None) == self.message.id)

    def _claim(self, approve=True):
        if not approve:
            self.ctx.media_asset = None
        self.claimed = True
        self.discard()

    async def text_decision(self, message, approve, *, addressed=False):
        if (not self._valid(message.author.id) or message.author.bot or message.webhook_id
                or message.id <= self.message.id or getattr(message, "edited_at", None) is not None):
            return False
        reply_to = getattr(message.reference, "message_id", None)
        if message.guild is None:
            if not self.direct or message.channel.id != self.message.channel.id or reply_to != self.message.id:
                return False
        elif (message.guild.id != self.key[0] or message.channel.id != self.ctx.channel.id
              or (reply_to != self.message.id and (not addressed or reply_to is not None))):
            return False
        if approve and self.plan.steps[0][0] == "commande_native":
            await message.reply("Utilise le bouton de confirmation sur l’aperçu pour ouvrir le parcours Discord.",
                                mention_author=False, allowed_mentions=NO_MENTIONS)
            return True
        self._claim(approve)
        if not approve:
            await self.message.edit(content="Proposition annulée. Aucune action effectuée.", view=None,
                                    allowed_mentions=NO_MENTIONS)
            return True
        await self.message.edit(content="Demande confirmée. Vérification des droits en cours…", view=None,
                                allowed_mentions=NO_MENTIONS)
        source = message if message.guild is not None else self.ctx.origin_message
        summary = await self.execute(None, source)
        await self.message.edit(content=summary, view=details_view(self.ctx), allowed_mentions=NO_MENTIONS)
        return True

    async def slash_decision(self, interaction, approve):
        if (not self._valid(interaction.user.id) or interaction.guild_id != self.key[0]
                or interaction.channel_id != self.ctx.channel.id):
            return False
        if approve and self.plan.steps[0][0] == "commande_native":
            await interaction.response.send_message(
                "Utilise le bouton de confirmation sur l’aperçu pour ouvrir le parcours Discord.",
                ephemeral=True, allowed_mentions=NO_MENTIONS,
            )
            return True
        self._claim(approve)
        await interaction.response.defer(ephemeral=self.ctx.ephemeral, thinking=True)
        if not approve:
            summary = "Proposition annulée. Aucune action effectuée."
        else:
            await interaction.edit_original_response(content="Vérification des droits en cours…",
                                                     allowed_mentions=NO_MENTIONS)
            if self.direct:
                summary = await self.execute(None, self.ctx.origin_message)
            else:
                current = copy(interaction)
                current.message = self.message
                summary = await self.execute(current)
        await interaction.edit_original_response(content=summary, allowed_mentions=NO_MENTIONS)
        try:
            await self.message.edit(content=summary, view=details_view(self.ctx), allowed_mentions=NO_MENTIONS)
        except discord.DiscordException:
            log.debug("evo closed confirmation message unavailable")
        return True

    async def decide(self, interaction, approve):
        if not self._authorized(interaction):
            await interaction.response.send_message("Cette confirmation ne t’appartient pas ou a expiré.",
                                                    ephemeral=True, allowed_mentions=NO_MENTIONS)
            return
        if approve and self.plan.steps[0][0] == "commande_native":
            from utils.evo_native import confirm_native

            if await confirm_native(self, interaction):
                return
        self._claim(approve)
        await interaction.response.defer()
        if not approve:
            await interaction.edit_original_response(content="Proposition annulée. Aucune action effectuée.",
                                                     view=None, allowed_mentions=NO_MENTIONS)
            return
        await interaction.edit_original_response(content="Demande confirmée. Vérification des droits en cours…",
                                                 view=None, allowed_mentions=NO_MENTIONS)
        summary = (await self.execute(None, self.ctx.origin_message) if self.direct
                   else await self.execute(interaction))
        await interaction.edit_original_response(content=summary, view=details_view(self.ctx), allowed_mentions=NO_MENTIONS)

    async def execute(self, interaction, confirmation_message=None):
        receipts, sources = [], set()
        for index, (name, encoded) in enumerate(self.plan.steps, 1):
            selected(self.ctx, name)
            try:
                async with asyncio.timeout(90):
                    await self.ctx.bot.ensure_evo_leadership()
                    if (self.version != self.cog._state_version or self.cog._closed
                            or time.monotonic() >= self.deadline):
                        raise EvoError("La session a expiré. Étape non exécutée.")
                    guild = self.ctx.bot.get_guild(self.key[0])
                    channel = guild.get_channel_or_thread(self.ctx.channel.id) if guild else None
                    member = guild.get_member(self.key[2]) if guild else None
                    if channel is None or member is None:
                        raise EvoError("Le salon ou le membre n’est plus accessible.")
                    fresh = self.cog._context(guild, channel, member)
                    fresh.ephemeral = self.ctx.ephemeral
                    fresh.request_text = self.ctx.request_text
                    fresh.trigger_id = self.ctx.trigger_id
                    fresh.interaction = interaction
                    fresh.origin_message = self.ctx.origin_message
                    fresh.confirmation_message = confirmation_message
                    fresh.publication_target = getattr(self.ctx, "publication_target", "")
                    fresh.media_asset = getattr(self.ctx, "media_asset", None)
                    fresh.media_intent = getattr(self.ctx, "media_intent", None)
                    if name == PUBLICATION_TOOL["name"] and self.ctx.before_publish:
                        access = fresh.ensure_access
                        guard = self.ctx.before_publish

                        async def checked_access():
                            await access()
                            guard()

                        fresh.ensure_access = checked_access
                    await fresh.ensure_access()
                    if name == PUBLICATION_TOOL["name"]:
                        fresh.revalidate_publication_source = getattr(self.ctx, "revalidate_publication_source", None)
                        result = await execute_publication(fresh, json.loads(encoded))
                        for url in result.get("sources", ()):
                            validated = fresh.source(url)
                            if validated:
                                sources.add(validated)
                    elif name.startswith("admin_"):
                        if not is_staff(fresh):
                            raise EvoError("Les permissions du Staff ne sont plus confirmées.")
                        result = await execute_admin(fresh, name, json.loads(encoded))
                    else:
                        result = await execute_command(fresh, name, json.loads(encoded))
                    observed(self.ctx, name, result)
                    for url in result.get("sources", ()):
                        if fresh.source(url):
                            sources.add(url)
                    detail = result.get("message") or result.get("detail")
                    if not detail:
                        raise EvoError("Aucun reçu disponible. Vérifie le résultat avant de recommencer.")
                    receipts.append(f"{index}. {clean(detail, 1400 if name == PUBLICATION_TOOL['name'] else 450)}")
                    log.info("evo confirmation guild=%s actor=%s trigger=%s tool=%s step=%s",
                             self.key[0], self.key[2], fresh.trigger_id, name, index)
                    if result.get("action_effectuee") is False or result.get("resultat_incertain") or result.get("publication_complete") is False:
                        break
            except EvoError as exc:
                observed(self.ctx, name, {"erreur": "Opération interrompue"})
                receipts.append(f"{index}. {clean(exc, 400)}")
                break
            except Exception as exc:
                observed(self.ctx, name, {"resultat_incertain": True})
                log.warning("evo action uncertain type=%s trigger=%s tool=%s", type(exc).__name__,
                            self.ctx.trigger_id, name)
                receipts.append(f"{index}. Résultat incertain. Vérifie sur Discord avant toute nouvelle demande.")
                break
        if len(receipts) < len(self.plan.steps):
            receipts.append("Étapes suivantes non lancées.")
        self.ctx.media_asset = None
        return output_text("\n".join(receipts), sources, 1800)

    @discord.ui.button(label="Confirmer", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.decide(interaction, True)

    @discord.ui.button(label="Annuler", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.decide(interaction, False)
