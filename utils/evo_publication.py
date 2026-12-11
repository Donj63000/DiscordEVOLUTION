from __future__ import annotations

import asyncio
from copy import copy, deepcopy
from dataclasses import dataclass, field
import hashlib
import os
import re
import unicodedata

import discord

from utils.channel_resolver import _normalize
from utils.evo_config import EvoError, resolve_console_channel
from utils.evo_messages import split_messages, utf16_length
from utils.evo_entity_resolver import resolve_entities
from utils.evo_media import validate_asset
from utils.evo_safety import ToolContext, clean, json_text, validate


PUBLICATION_TOOL = {
    "type": "function", "name": "publier_message_discord", "strict": True,
    "description": "Prépare le texte final à publier dans le salon explicitement demandé. "
                   "Reprends l'identifiant de destination fourni, sans changer de salon. "
                   "Le texte sera présenté intégralement avant confirmation, puis publié sans notifications de mentions. "
                   "Aucun envoi n'a lieu pendant cette préparation.",
    "parameters": {
        "type": "object", "properties": {
            "salon": {"type": "string", "maxLength": 120},
            "texte": {"type": "string", "minLength": 0, "maxLength": 6000},
        }, "required": ["salon", "texte"], "additionalProperties": False,
    },
}
PUBLICATION_READ_EXCLUDED = frozenset({
    "membre", "conversation_salon", "ma_session_fm", "salon_discord", "salons_discord",
})
_CANONICAL = {"guild", "actor", "channel", "target", "texte", "trigger", "request", "signature", "apercu_fichier"}
_IO_ERRORS = (discord.HTTPException, discord.ClientException, OSError)
_NO_MENTIONS = discord.AllowedMentions.none()


def _id(raw):
    match = re.fullmatch(r"(?:<#([0-9]{1,20})>|([0-9]{1,20}))", raw)
    if not match:
        return None
    result = int(match[1] or match[2])
    if not 0 < result < 2 ** 64:
        raise EvoError("Identifiant du salon invalide.")
    return result


def _text(value, *, image_only=False):
    if not isinstance(value, str):
        raise EvoError("Le texte à publier doit être une chaîne de caractères.")
    result = value.strip()
    if image_only and value == "":
        return "", [None]
    if (not result or len(result) > 6000 or clean(result, 6000) != result
            or any(unicodedata.category(char) in {"Cf", "Cs", "Cc", "Zl", "Zp"}
                   for char in result if char not in "\n\t") or utf16_length(result) > 6000):
        raise EvoError("Le texte à publier est vide, sensible, invalide ou dépasse 6000 caractères Discord.")
    try:
        parts = split_messages(result)
    except ValueError:
        raise EvoError("Ce texte ne peut pas être découpé en messages Discord valides.") from None
    if len(parts) > 4:
        raise EvoError("La publication dépasse quatre messages. Raccourcis le texte.")
    return result, parts


def _protect(ctx, channel):
    console = resolve_console_channel(ctx.guild)
    names = {_normalize(name) for name in (
        "console", os.getenv("CHANNEL_CONSOLE", ""), os.getenv("CONSOLE_CHANNEL_NAME", ""),
    ) if name}
    parent = channel.parent if isinstance(channel, discord.Thread) else None
    candidates = [channel, *([parent] if parent is not None else [])]
    configured = re.search(r"[0-9]{1,20}", os.getenv("CHANNEL_CONSOLE_ID", ""))
    if any(_normalize(item.name) in names or (console is not None and item.id in {
        console.id, getattr(console, "category_id", None),
    }) or configured and item.id == int(configured[0]) for item in candidates):
        raise EvoError("Le stockage du bot et sa catégorie ne sont pas des destinations de publication.")


@dataclass
class PublicationReadContext(ToolContext):
    _publication_read_channels: set[int] = field(default_factory=set)

    def _cached_source(self, identifier):
        getter = getattr(self.guild, "get_channel_or_thread", None)
        return getter(identifier) if callable(getter) else self.guild.get_channel(identifier)

    def _public_source(self, channel):
        if (channel is None or getattr(getattr(channel, "guild", None), "id", None) != self.guild.id
                or self._cached_source(channel.id) is not channel):
            return False
        parent = channel.parent if isinstance(channel, discord.Thread) else channel
        if parent is None or isinstance(channel, discord.Thread) and channel.is_private():
            return False
        member = self.guild.get_member(self.member.id)
        me = self.guild.me
        if member is None or member.bot or me is None:
            return False
        try:
            _protect(self, channel)
            if any(rule.view_channel is False for rule in getattr(parent, "overwrites", {}).values()):
                return False
            flag = discord.Permissions(view_channel=True).value
            if any(getattr(rule, "deny", 0) & flag for rule in getattr(parent, "_overwrites", ())):
                return False
            return all(channel.permissions_for(subject).view_channel
                       for subject in (member, me, self.guild.default_role))
        except (EvoError, discord.DiscordException, AttributeError, TypeError):
            return False

    def readable_here(self, channel):
        if not self._public_source(channel):
            return False
        self._publication_read_channels.add(channel.id)
        return True

    def validate_sources(self):
        from utils.evo_operations import check_sources

        if self.ephemeral is not False:
            raise EvoError("Les lectures destinées à cette publication doivent rester publiques.")
        self.check()
        if any(not self._public_source(self._cached_source(identifier))
               for identifier in self._publication_read_channels):
            raise EvoError("La visibilité d'une source de publication a changé. Demande un nouvel aperçu.")
        check_sources(self)


def publication_read_context(ctx):
    return PublicationReadContext(
        ctx.bot, ctx.guild, ctx.channel, ctx.member, ctx.config,
        request_text=ctx.request_text, trigger_id=ctx.trigger_id, ephemeral=False,
    )


async def _together(*operations):
    tasks = [asyncio.create_task(operation) for operation in operations]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _fresh(ctx, identifier):
    await ctx.ensure_access()
    bot_member = ctx.guild.me
    if bot_member is None:
        raise EvoError("L'identité du bot n'est plus disponible sur ce serveur.")
    try:
        async with asyncio.timeout(12):
            channel, roles, member, me, remote_guild = await _together(
                ctx.guild.fetch_channel(identifier), ctx.guild.fetch_roles(),
                ctx.guild.fetch_member(ctx.member.id), ctx.guild.fetch_member(bot_member.id),
                ctx.bot.fetch_guild(ctx.guild.id, with_counts=False),
            )
            if (not isinstance(channel, (discord.TextChannel, discord.Thread))
                    or channel.id != identifier or channel.guild.id != ctx.guild.id):
                raise EvoError("Choisis un salon textuel, un salon d'annonces ou un fil de ce serveur.")
            if (member.id != ctx.member.id or me.id != bot_member.id or remote_guild.id != ctx.guild.id
                    or member.guild.id != ctx.guild.id or me.guild.id != ctx.guild.id
                    or member.bot or not me.bot):
                raise EvoError("Les identités Discord de cette publication ne sont pas confirmées.")
            role_map = {role.id: role for role in roles}
            needed = set(member._roles) | set(me._roles) | {ctx.guild.id}
            if not needed <= role_map.keys() or any(role.guild.id != ctx.guild.id for role in roles):
                raise EvoError("Les rôles nécessaires au contrôle de publication sont incomplets.")
            snapshot = copy(ctx.guild)
            snapshot._roles = role_map
            snapshot.owner_id = remote_guild.owner_id
            snapshot._channels = dict(ctx.guild._channels)
            member, me, channel = copy(member), copy(me), copy(channel)
            member.guild = me.guild = channel.guild = snapshot
            if isinstance(channel, discord.Thread):
                parent = await ctx.guild.fetch_channel(channel.parent_id)
                if parent.id != channel.parent_id or parent.guild.id != ctx.guild.id:
                    raise EvoError("Le salon parent du fil n'est pas confirmé.")
                parent = copy(parent)
                parent.guild = snapshot
                snapshot._channels[parent.id] = parent
                if channel.archived or channel.locked:
                    raise EvoError("Rouvre et déverrouille ce fil avant d'y publier.")
                if channel.is_private():
                    participants = await _together(channel.fetch_member(member.id), channel.fetch_member(me.id))
                    if [item.id for item in participants] != [member.id, me.id]:
                        raise EvoError("Le demandeur et le bot doivent appartenir au fil privé.")
            else:
                snapshot._channels[channel.id] = channel
            _protect(ctx, channel)
            rights = [channel.permissions_for(subject) for subject in (member, me)]
            send_flag = "send_messages_in_threads" if isinstance(channel, discord.Thread) else "send_messages"
            if any(not perms.view_channel or not getattr(perms, send_flag) for perms in rights):
                raise EvoError("Le demandeur et le bot doivent pouvoir voir ce salon et y envoyer des messages.")
            if getattr(ctx, "media_intent", None) or getattr(ctx, "media_asset", None):
                if any(not perm.attach_files for perm in rights):
                    raise EvoError("Le demandeur et le bot doivent pouvoir joindre des fichiers dans le salon cible.")
            if member.is_timed_out() or me.is_timed_out():
                raise EvoError("Un isolement Discord empêche cette publication.")
    except _IO_ERRORS:
        raise EvoError("Discord n'a pas confirmé la destination ou les droits de publication. Étape interrompue.") from None
    await ctx.ensure_access()
    fingerprint = [str(channel.id), channel.name, str(channel.type), getattr(channel, "parent_id", None),
                   getattr(channel, "category_id", None), snapshot.owner_id,
                   list(member._roles), list(me._roles), *[permissions.value for permissions in rights]]
    return channel, fingerprint


async def _destination_id(ctx, raw):
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 120:
        raise EvoError("Précise le salon de publication avec sa mention, son nom ou son identifiant.")
    raw = raw.strip()
    identifier = _id(raw)
    if _normalize(raw) in {"ici", "ce-salon", "cette-conversation", "ce-fil"}:
        identifier = ctx.channel.id
    if identifier is None:
        if raw.startswith(("<", "@")):
            raise EvoError("La destination doit désigner un salon de ce serveur.")
        await ctx.ensure_access()
        try:
            async with asyncio.timeout(8):
                channels = list(await ctx.guild.fetch_channels())
        except _IO_ERRORS:
            raise EvoError("La liste des salons n'a pas pu être vérifiée. Utilise une mention exacte.") from None
        channels.extend(getattr(ctx.guild, "threads", ()))
        candidates = [channel for channel in channels
                      if isinstance(channel, (discord.TextChannel, discord.Thread)) and channel.guild.id == ctx.guild.id
                      and all(channel.permissions_for(who).view_channel for who in (ctx.member, ctx.guild.me))]
        normalized = _normalize(raw.removeprefix("#"))
        if normalized in {"annonce", "annonces"}:
            family = [channel for channel in candidates if _normalize(channel.name) in {"annonce", "annonces"}]
            if len(family) > 1:
                raise EvoError("Le salon de publication est ambigu. Donne sa mention exacte.")
        match = resolve_entities(candidates, raw.removeprefix("#"), "salon")
        if match.selected is None:
            raise EvoError("Le salon de publication est introuvable ou ambigu. Donne sa mention exacte.")
        identifier = match.selected.id
    return identifier


async def resolve_destination(ctx, raw):
    channel, _ = await _fresh(ctx, await _destination_id(ctx, raw))
    return channel


def _canonical(ctx, channel, fingerprint, body, file_preview):
    result = {
        "guild": str(ctx.guild.id), "actor": str(ctx.member.id), "channel": str(ctx.channel.id),
        "target": str(channel.id), "texte": body, "trigger": str(ctx.trigger_id),
        "request": hashlib.sha256(ctx.request_text.encode()).hexdigest(), "apercu_fichier": file_preview,
    }
    asset = getattr(ctx, "media_asset", None)
    if asset:
        result["affiche"] = asset.digest
    result["signature"] = hashlib.sha256(json_text([result, fingerprint]).encode()).hexdigest()
    return result


async def prepare_publication(ctx, args):
    try:
        validate(args, PUBLICATION_TOOL["parameters"])
    except (TypeError, ValueError, OverflowError):
        raise EvoError("Paramètres de publication invalides.") from None
    bound = getattr(ctx, "publication_target", None)
    if not isinstance(bound, str) or _id(bound) is None:
        raise EvoError("La destination doit d'abord être identifiée dans ta demande.")
    identifier = await _destination_id(ctx, args["salon"])
    if str(identifier) != bound:
        raise EvoError("La publication doit utiliser exactement le salon demandé. Aucun envoi lancé.")
    body, parts = _text(args["texte"], image_only=getattr(ctx, "image_only", False))
    channel, fingerprint = await _fresh(ctx, identifier)
    prepare = getattr(ctx, "prepare_media", None)
    if prepare:
        await prepare(body)
    await validate_asset(ctx, identifier)
    label = f"Publication dans <#{channel.id}> · {clean(channel.name, 80)} · {len(parts)} message{'s' if len(parts) > 1 else ''}"
    inline = f"{label}\n\n{body}" if body else label
    file_preview = utf16_length(inline) > 1420
    asset = getattr(ctx, "media_asset", None)
    preview = (f"{label}\nTexte intégral dans le fichier joint. Les notifications de mentions sont désactivées."
               if file_preview else inline)
    if asset:
        preview += "\nAffiche jointe à publier : " + asset.image.filename
    return preview, _canonical(ctx, channel, fingerprint, body, file_preview)


def _receipt(target, links, expected, *, failure="", uncertain=False):
    complete = not failure and len(links) == expected
    if complete:
        heading = f"Publication confirmée dans <#{target}>."
    elif links:
        heading = f"Publication partielle dans <#{target}> : {len(links)}/{expected} messages confirmés."
    elif uncertain:
        heading = f"Résultat de publication incertain dans <#{target}>."
    else:
        heading = f"Publication interrompue dans <#{target}> avant tout envoi confirmé."
    text = "\n".join([heading, *[f"[Message {index}]({url})" for index, url in enumerate(links, 1)],
                      *([failure] if failure else [])])
    return {"action_effectuee": True if links else None if uncertain else False,
            "publication_complete": complete, "resultat_incertain": uncertain,
            "messages_confirmes": len(links), "messages_prevus": expected, "sources": list(links), "message": text}


async def _execute(ctx, plan, body, parts, progress):
    links = progress["links"]
    sending = False
    try:
        async with asyncio.timeout(60):
            revalidate = getattr(ctx, "revalidate_publication_source", None)
            if revalidate is not None:
                await revalidate()
            for index, part in enumerate(parts):
                channel, fingerprint = await _fresh(ctx, int(plan["target"]))
                current = _canonical(ctx, channel, fingerprint, body, plan["apercu_fichier"])
                if current != plan:
                    raise EvoError("La destination, la demande ou les droits ont changé. Demande un nouvel aperçu.")
                await validate_asset(ctx, channel.id)
                sending = True
                progress["sending"] = True
                nonce = hashlib.sha256(f"{plan['signature']}:{index}".encode()).hexdigest()[:24]
                asset = getattr(ctx, "media_asset", None)
                attachment = asset.file() if index == 0 and asset else None
                try:
                    async with asyncio.timeout(15):
                        options = {"file": attachment} if attachment else {}
                        sent = await channel.send(part, allowed_mentions=_NO_MENTIONS, suppress_embeds=True, nonce=nonce, **options)
                finally:
                    if attachment:
                        attachment.close()
                        attachment.fp.close()
                sending = False
                progress["sending"] = False
                identifier = getattr(sent, "id", None)
                sent_channel = getattr(getattr(sent, "channel", None), "id", None)
                if type(identifier) is not int or not 0 < identifier < 2 ** 64 or sent_channel != channel.id:
                    return _receipt(plan["target"], links, len(parts), uncertain=True,
                                    failure="Discord n'a pas fourni un reçu exploitable. Vérifie le salon avant toute nouvelle demande.")
                url = f"https://discord.com/channels/{ctx.guild.id}/{channel.id}/{identifier}"
                links.append(url)
                ctx.source(url)
                if index == 0 and asset and not any(
                    item.filename == asset.image.filename and item.size == len(asset.image.data)
                    for item in getattr(sent, "attachments", ())
                ):
                    return _receipt(plan["target"], links, len(parts), uncertain=True,
                                    failure="Le message est publié. Discord n’a pas confirmé la pièce jointe attendue.")
    except (discord.Forbidden, discord.NotFound):
        return _receipt(plan["target"], links, len(parts), failure="Discord a refusé la publication. Les messages déjà confirmés restent publiés.")
    except EvoError as exc:
        return _receipt(plan["target"], links, len(parts), failure=clean(str(exc), 300))
    except _IO_ERRORS:
        return _receipt(plan["target"], links, len(parts), uncertain=sending,
                        failure="La publication a été interrompue. Vérifie le salon avant de recommencer ; aucun nouvel essai automatique.")
    return _receipt(plan["target"], links, len(parts))


async def execute_publication(ctx, canonical):
    expected = _CANONICAL | ({"affiche"} if getattr(ctx, "media_asset", None) is not None else set())
    if (not isinstance(canonical, dict) or set(canonical) != expected
            or (canonical.get("guild"), canonical.get("actor"), canonical.get("channel"), canonical.get("trigger"))
            != (str(ctx.guild.id), str(ctx.member.id), str(ctx.channel.id), str(ctx.trigger_id))
            or not isinstance(canonical.get("target"), str) or _id(canonical["target"]) is None
            or type(canonical.get("apercu_fichier")) is not bool):
        raise EvoError("Cette publication ne correspond pas à la demande confirmée.")
    body, parts = _text(canonical.get("texte"), image_only=bool(getattr(ctx, "media_asset", None)))
    signature = canonical.get("signature")
    if not isinstance(signature, str) or not re.fullmatch(r"[0-9a-f]{64}", signature):
        raise EvoError("Signature de publication invalide.")
    executions = getattr(ctx, "_publication_executions", None)
    if executions is None:
        executions = ctx._publication_executions = {}
    if signature in executions:
        return deepcopy(await asyncio.shield(executions[signature]))
    future = asyncio.get_running_loop().create_future()
    executions[signature] = future
    progress = {"links": [], "sending": False}
    try:
        result = await _execute(ctx, canonical, body, parts, progress)
    except BaseException:
        future.set_result(_receipt(canonical["target"], progress["links"], len(parts), uncertain=progress["sending"],
                                   failure="La publication a été interrompue. Vérifie le salon avant de recommencer."))
        raise
    future.set_result(deepcopy(result))
    return result
