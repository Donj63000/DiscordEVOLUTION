"""Je conserve les contrôles des commandes texte lors d'un appel depuis le menu Discord."""

from __future__ import annotations

import asyncio
import copy
import logging
import re

import discord
from discord import app_commands
from discord.ext import commands
from discord.ext.commands.view import StringView

from utils.command_policy import retired_slash_reason, unavailable_reason
from utils.slash_errors import (
    ERROR_HANDLED_KEY, SlashInputError, error_message, log_command_error, send_interaction_error,
)

log = logging.getLogger(__name__)
ACTIVITY_COMMAND_TIMEOUT = 45.0
PRIVATE_WORKFLOWS = {
    "aide", "ticket", "event", "avis", "ia", "iaend", "profil set", "profil import",
    "warnings", "resetwarnings", "defenderstatus", "clear", "recrutement",
    "accueil", "accueil statut", "accueil relance", "accueil reset",
    "membre principal", "membre addmule", "membre delmule", "membre del",
    "profil delete", "stats reset", "stats on", "stats off",
    "annonce-list", "annonce-cancel", "annonce-verifier", "organisation-sync", "close_sondage", "sondage",
}


async def delete_invocation_message(ctx, **kwargs):
    """Je supprime uniquement le message réel d'une commande envoyée avec le préfixe."""
    if getattr(ctx, "interaction", None) is not None or isinstance(ctx, TextConfirmationContext):
        log.debug("Slash: skip_synthetic_message_delete command=%s", ctx.command)
        return
    await ctx.message.delete(**kwargs)


async def notify_private_workflow(ctx):
    """Je confirme l'ouverture des MP sans laisser le menu Discord en attente."""
    opened = (getattr(ctx, "slash_values", {}) or {}).get("_evo_private_opened")
    if isinstance(opened, asyncio.Event):
        opened.set()
    if getattr(ctx, "interaction", None) is not None and not getattr(ctx, "response_count", 0):
        try:
            await ctx.send("📩 La conversation privée est ouverte. Regarde tes messages privés.", ephemeral=True)
        except discord.HTTPException:
            log.debug("Slash: private_workflow_ack_failed command=%s", ctx.command, exc_info=True)


def interaction_command_path(interaction: discord.Interaction) -> tuple[str, ...]:
    """Je retrouve le chemin du menu avant la résolution de sa commande locale."""
    data = interaction.data or {}
    if data.get("type", 1) != discord.AppCommandType.chat_input.value:
        return ()
    path = [data.get("name", "")]
    options = data.get("options", [])
    while options:
        subcommand = next((option for option in options if option.get("type") in (1, 2)), None)
        if subcommand is None:
            break
        path.append(subcommand["name"])
        options = subcommand.get("options", [])
    return tuple(path)


class EvolutionCommandTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # Cette barrière couvre aussi les commandes natives et les anciens menus Discord.
        name = (interaction.data or {}).get("name", "")
        path = interaction_command_path(interaction)
        reason = retired_slash_reason(path) or unavailable_reason(name)
        if reason is not None:
            log.debug("Slash: unavailable_interaction path=%s", " ".join(path) or name)
            await send_interaction_error(interaction, reason)
            return False
        if interaction.guild is None:
            await send_interaction_error(interaction, "Utilise cette commande dans un salon du serveur.")
            return False
        return True

    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        # discord.py appelle aussi cet étage après les handlers du Cog.
        # Ne déduire ni succès ni traitement d'un simple defer/is_done().
        if getattr(interaction, "extras", {}).get(ERROR_HANDLED_KEY) is True:
            return
        name = getattr(interaction.command, "qualified_name", (interaction.data or {}).get("name", "inconnue"))
        message = (
            retired_slash_reason(interaction_command_path(interaction))
            or unavailable_reason(name) or error_message(error)
        )
        log_command_error(log, error, command=name)
        await send_interaction_error(interaction, message)


class SlashContext(commands.Context):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.response_count = 0
        self.private_response = False
        self.slash_error_handled = False
        self.slash_values: dict[str, object] = {}
        self._public_deferred = False
        self.followup_only = False

    async def send(self, content=None, **kwargs):
        """Explicitly finish a deferred original; never rely on the deprecated followup shortcut."""
        requested_private = kwargs.pop("ephemeral", False)
        private = self.private_response or self.command_failed or requested_private
        deferred = (
            not self.followup_only and self.response_count == 0
            and getattr(self.interaction.response, "type", None)
            is discord.InteractionResponseType.deferred_channel_message
        )
        if private and self.interaction.is_expired():
            kwargs.pop("reference", None)
            kwargs.pop("mention_author", None)
            message = await self.author.send(content, **kwargs)
        elif private and self._public_deferred and self.response_count == 0:
            await self.interaction.edit_original_response(
                content="Une réponse à cette commande t'est envoyée en privé.",
                embed=None, view=None, attachments=[],
                allowed_mentions=discord.AllowedMentions.none(),
            )
            self._public_deferred = False
            message = await super().send(content, ephemeral=True, **kwargs)
        elif deferred:
            attachments = kwargs.pop("files", None)
            file = kwargs.pop("file", None)
            if file is not None:
                attachments = [file]
            if attachments is not None:
                kwargs["attachments"] = attachments
            delete_after = kwargs.pop("delete_after", None)
            allowed = {"embed", "embeds", "attachments", "view", "allowed_mentions", "poll"}
            message = await self.interaction.edit_original_response(
                content=content, **{key: value for key, value in kwargs.items() if key in allowed},
            )
            self._public_deferred = False
            if delete_after is not None:
                await message.delete(delay=delete_after)
        else:
            message = await super().send(content, ephemeral=private, **kwargs)
        self.response_count += 1
        return message


def parse_message_reference(value: str, *, guild_id: int, channel_id: int) -> discord.MessageReference:
    text = value.strip()
    if len(text) > 200:
        raise SlashInputError("Le lien ou l'identifiant du message est trop long.")
    if text.isascii() and text.isdigit() and 0 < int(text) < 2**64:
        message_id = int(text)
    else:
        match = re.fullmatch(
            r"https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/channels/([0-9]+)/([0-9]+)/([0-9]+)/?",
            text,
        )
        if not match:
            raise SlashInputError("Indique le lien Discord ou l’identifiant du message à importer.")
        source_guild, source_channel, message_id = map(int, match.groups())
        if not all(0 < identifier < 2**64 for identifier in (source_guild, source_channel, message_id)):
            raise SlashInputError("Le lien contient un identifiant Discord invalide.")
        if (source_guild, source_channel) != (guild_id, channel_id):
            raise SlashInputError("Utilise cette commande dans le salon qui contient le message à importer.")
    return discord.MessageReference(
        message_id=message_id, guild_id=guild_id, channel_id=channel_id
    )


async def invoke_from_slash(
    bot: commands.Bot,
    interaction: discord.Interaction,
    target: str,
    arguments: str,
    *,
    values: dict[str, object] | None = None,
    message_reference: str | None = None,
    private: bool = False,
    defer_response: bool = True,
) -> SlashContext | None:
    """J'exécute conversions, permissions, cooldowns et hooks avant le traitement existant."""
    reason = unavailable_reason(target)
    if reason is not None:
        await send_interaction_error(interaction, reason)
        return None
    command = bot.get_command(target)
    if command is None:
        await interaction.response.send_message(
            "Cette commande est temporairement indisponible.", ephemeral=True
        )
        return None
    if interaction.guild is None:
        await interaction.response.send_message(
            "Utilise cette commande depuis un salon du serveur.", ephemeral=True
        )
        return None
    reference = None
    if message_reference is not None:
        reference = parse_message_reference(
            message_reference, guild_id=interaction.guild_id, channel_id=interaction.channel_id
        )
    private_response = private or target in PRIVATE_WORKFLOWS
    if defer_response:
        if private_response:
            await interaction.response.defer(thinking=True, ephemeral=True)
        else:
            await interaction.response.defer(thinking=True)
    ctx = await SlashContext.from_interaction(interaction)
    ctx.private_response = private_response
    ctx._public_deferred = defer_response and not private_response
    ctx.slash_values = dict(values or {})
    ctx.command = command
    ctx.invoked_with = command.name
    ctx.invoked_parents = [parent.name for parent in reversed(command.parents)]
    ctx.view = StringView(arguments)
    ctx.message.content = f"/{target} {arguments}".rstrip()
    ctx.message.reference = reference
    members = {
        value.id: value for value in (values or {}).values() if isinstance(value, discord.Member)
    }
    for member_id in re.findall(r"<@!?(\d+)>", arguments):
        member = interaction.guild.get_member(int(member_id))
        if member is not None:
            members[member.id] = member
    ctx.message.mentions = list(members.values())
    log.debug(
        "Slash: invoke target=%s guild_id=%s channel_id=%s user_id=%s",
        target, interaction.guild_id, interaction.channel_id, interaction.user.id,
    )
    return await _invoke_checked_context(bot, command, ctx)


async def _activity_deadline(operation):
    """Discord's command wrapper may swallow cancellation; a missed deadline is still an error."""
    worker = asyncio.create_task(operation)
    worker.add_done_callback(lambda done: None if done.cancelled() else done.exception())
    try:
        completed, _ = await asyncio.wait({worker}, timeout=ACTIVITY_COMMAND_TIMEOUT)
        if not completed:
            worker.cancel()
            await asyncio.wait({worker}, timeout=1)
            raise asyncio.TimeoutError()
        return await worker
    finally:
        if not worker.done():
            worker.cancel()


async def _invoke_checked_context(bot, command, ctx):
    """Conserve conversions, contrôles, hooks et événements sans doubler les erreurs."""
    bot.dispatch("command", ctx)
    async def run():
        if not await bot.can_run(ctx, call_once=True):
            raise commands.CheckFailure("Le contrôle global a refusé cette commande.")
        for parent in reversed(command.parents):
            if not await parent.can_run(ctx):
                raise commands.CheckFailure("Le contrôle du groupe a refusé cette commande.")
        await commands.Command.invoke(command, ctx)

    try:
        if command.qualified_name in {"activite", "calendrier"}:
            await _activity_deadline(run())
        else:
            await run()
    except Exception as failure:
        if isinstance(failure, asyncio.TimeoutError):
            text = (
                "Ta modification est enregistrée. L'affichage ou le rôle est encore en attente ; "
                "le bot réessaiera automatiquement. Ne recrée pas l'activité."
                if getattr(ctx, "activity_committed", False) else
                "Discord met trop de temps à répondre. L'attente est arrêtée. "
                "Vérifie /activite liste avant de réessayer."
            )
            error = commands.CommandInvokeError(SlashInputError(text))
        else:
            error = failure if isinstance(failure, commands.CommandError) else commands.CommandInvokeError(failure)
        ctx.command_failed = True
        ctx.slash_error_handled = True
        before = ctx.response_count
        log_command_error(log, error, command=command.qualified_name)
        try:
            # Les gestionnaires métiers gardent la priorité. Le gestionnaire global
            # de main.py ignore cette erreur, déjà prise en charge par le pont.
            await asyncio.wait_for(command.dispatch_error(ctx, error), timeout=10)
        except Exception as handler_error:
            log_command_error(log, handler_error, command=command.qualified_name)
        if ctx.response_count == before:
            try:
                await asyncio.wait_for(ctx.send(error_message(error)), timeout=10)
            except (discord.HTTPException, asyncio.TimeoutError):
                log.warning("Slash : réponse d'erreur impossible pour %s.", command.qualified_name,
                            exc_info=True)
    else:
        bot.dispatch("command_completion", ctx)
        if ctx.response_count == 0:
            await ctx.send("Commande terminée.")
    return ctx


class ComponentContext(SlashContext):
    async def send(self, content=None, **kwargs):
        kwargs["ephemeral"] = self.private_response or kwargs.pop("ephemeral", False)
        kwargs["allowed_mentions"] = discord.AllowedMentions.none()
        return await super().send(content, **kwargs)


async def invoke_from_component(
    bot: commands.Bot, interaction: discord.Interaction, target: str, arguments: str,
    *, values: dict[str, object] | None = None, defer_response: bool = True,
    include_actor_mention: bool = True, followup_only: bool = False, private_response: bool = True,
) -> SlashContext | None:
    """Exécute la commande avec les droits du membre qui clique, jamais ceux du bot."""
    reason = unavailable_reason(target)
    if reason is not None:
        await send_interaction_error(interaction, reason)
        return None
    command = bot.get_command(target)
    if command is None or interaction.guild is None or interaction.message is None:
        message = "Cette action est temporairement indisponible. Rouvre la commande depuis le menu /."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
        return None
    if defer_response and not interaction.response.is_done():
        await interaction.response.defer()
    return await _invoke_confirmed(
        bot, command, interaction.message, interaction.user, arguments, values,
        interaction=interaction, include_actor_mention=include_actor_mention, followup_only=followup_only,
        private_response=private_response,
    )


class TextConfirmationContext(SlashContext):
    delivery_failed = False

    async def send(self, content=None, **kwargs):
        self.response_count += 1
        if self.delivery_failed:
            return None
        private = kwargs.pop("ephemeral", False) or self.private_response
        for key in ("reference", "mention_author"):
            kwargs.pop(key, None)
        kwargs["allowed_mentions"] = discord.AllowedMentions.none()
        try:
            async with asyncio.timeout(10):
                if private:
                    return await self.author.send(content, **kwargs)
                source = getattr(self, "confirmation_source", self.message)
                return await source.reply(content, mention_author=False, **kwargs)
        except (discord.HTTPException, TimeoutError) as exc:
            self.delivery_failed = True
            log.warning("Confirmed command receipt failed command=%s type=%s", self.command, type(exc).__name__)
            return None


async def invoke_from_confirmation_message(
    bot: commands.Bot, source: discord.Message, target: str, arguments: str,
    *, values: dict[str, object] | None = None, private_response: bool = True,
) -> TextConfirmationContext | None:
    command = bot.get_command(target)
    if (command is None or unavailable_reason(target) or source.guild is None
            or source.webhook_id is not None or source.author.bot):
        return None
    actor = source.guild.get_member(source.author.id)
    if actor is None or actor.bot:
        return None
    return await _invoke_confirmed(bot, command, source, actor, arguments, values,
                                   private_response=private_response)


async def _invoke_confirmed(bot, command, source, actor, arguments, values, *, interaction=None,
                            include_actor_mention=False, followup_only=False, private_response: bool = True):
    message = copy.copy(source)
    message.author = actor
    message.content = f"/{command.qualified_name} {arguments}"
    if interaction is None:
        message.reference = None
    if (values or {}).get("_evo_reference") is not None:
        message.reference = values["_evo_reference"]
    members = {actor.id: actor} if include_actor_mention else {}
    members.update({value.id: value for value in (values or {}).values() if isinstance(value, discord.Member)})
    message.mentions = list(members.values())
    context_type = ComponentContext if interaction is not None else TextConfirmationContext
    ctx = context_type(
        bot=bot, message=message, view=StringView(arguments),
        interaction=interaction, prefix="/", command=command,
        invoked_with=command.name, invoked_parents=[p.name for p in reversed(command.parents)],
    )
    ctx.private_response = private_response
    ctx.confirmation_source = source
    ctx.followup_only = followup_only
    ctx.slash_values = dict(values or {})
    log.debug("Confirmed command target=%s guild_id=%s user_id=%s",
              command.qualified_name, getattr(ctx.guild, "id", None), actor.id)
    return await _invoke_checked_context(bot, command, ctx)
