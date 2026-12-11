from __future__ import annotations

import asyncio
import json
import logging
import re
from types import SimpleNamespace

import discord
from discord import app_commands

from utils.command_policy import retired_slash_reason, unavailable_reason
from utils.evo_admin import is_staff
from utils.evo_config import EvoError
from utils.evo_safety import clean, validate


log = logging.getLogger(__name__)
_MEMBER = {"exo", "perco", "evo-exo", "evo-oublier"}
_STAFF = {"organisation", "evo-budget", "enquete", "enquete-statut", "enquete-annuler", "enquete-purger"}


def native_commands(ctx):
    tree = getattr(ctx.bot, "tree", None)
    if not callable(getattr(tree, "get_command", None)):
        return {}
    allowed = _MEMBER | (_STAFF if is_staff(ctx) else set())
    available = {}
    for name in sorted(allowed):
        command = tree.get_command(name, guild=discord.Object(ctx.guild.id)) or tree.get_command(name)
        if not isinstance(command, app_commands.Command) or retired_slash_reason((name,)) or unavailable_reason(name):
            continue
        permissions = command.default_permissions
        if permissions is not None:
            effective = ctx.channel.permissions_for(ctx.member)
            if not effective.administrator and (not permissions.value or not effective.is_superset(permissions)):
                continue
        available[name] = command
    return available


def native_schema(ctx):
    commands = native_commands(ctx)
    if not commands:
        return None
    options = {name: [p.name + ("" if p.required else "?") for p in cmd.parameters]
               for name, cmd in commands.items()}
    return {"type": "function", "strict": True, "name": "commande_native",
            "description": "Prépare le parcours Discord d'origine. Le demandeur confirme en personne. "
                           "Options nommées disponibles : " + json.dumps(options, ensure_ascii=False),
            "parameters": {"type": "object", "additionalProperties": False, "required": ["commande", "options"],
                           "properties": {"commande": {"type": "string", "enum": list(commands)},
                                          "options": {"type": "array", "maxItems": 10, "items": {
                                              "type": "object", "required": ["nom", "valeur"],
                                              "additionalProperties": False, "properties": {
                                                  "nom": {"type": "string", "maxLength": 32},
                                                  "valeur": {"type": "string", "maxLength": 300}}}}}}}


def _value(ctx, parameter, value):
    kind = parameter.type
    if kind == discord.AppCommandOptionType.boolean:
        if value not in ("true", "false"):
            raise EvoError(f"{parameter.name} attend true ou false.")
        return value == "true"
    if kind == discord.AppCommandOptionType.integer:
        if not re.fullmatch(r"-?[0-9]{1,15}", value):
            raise EvoError(f"{parameter.name} attend un entier.")
        result = size = int(value)
    elif kind == discord.AppCommandOptionType.string:
        if not value or clean(value, 300) != value or "@everyone" in value or "@here" in value:
            raise EvoError("Ce texte ne peut pas être transmis à la commande.")
        result, size = value, len(value)
    elif kind == discord.AppCommandOptionType.attachment:
        source = getattr(ctx, "origin_message", None)
        attachment = next((a for a in getattr(source, "attachments", ()) if str(a.id) == value), None)
        if not attachment or source.author.id != ctx.member.id or source.channel.id != ctx.channel.id:
            raise EvoError("Joins le fichier au message d’origine ou utilise le champ fichier de la commande Discord.")
        return attachment
    else:
        raise EvoError("Ce paramètre nécessite une sélection dans le menu Discord.")
    if (parameter.min_value is not None and size < parameter.min_value
            or parameter.max_value is not None and size > parameter.max_value
            or parameter.choices and result not in {choice.value for choice in parameter.choices}):
        raise EvoError(f"Valeur hors des choix ou limites pour {parameter.name}.")
    return result


def _prepare(ctx, args):
    if ctx.ephemeral and getattr(ctx, "origin_message", None) is not None:
        raise EvoError("Ouvre /evo en privé dans le salon du serveur pour utiliser ce parcours Discord.")
    schema = native_schema(ctx)
    if not schema:
        raise EvoError("Aucune commande native disponible.")
    try:
        validate(args, schema["parameters"])
    except (ValueError, TypeError):
        raise EvoError("Commande Discord ou paramètres indisponibles.") from None
    name = args["commande"]
    cmd = native_commands(ctx)[name]
    supplied = {row["nom"]: row["valeur"] for row in args["options"]}
    params = {p.name: p for p in cmd.parameters}
    if (len(supplied) != len(args["options"]) or supplied.keys() - params.keys()
            or any(p.required and p.name not in supplied for p in params.values())):
        raise EvoError("Précise les paramètres obligatoires de la commande Discord.")
    if name.startswith("enquete") and not ctx.ephemeral:
        raise EvoError("La préparation d'une enquête exige une conversation /evo privée.")
    if name == "perco" and "etat" in supplied and not is_staff(ctx):
        raise EvoError("Seul le Staff peut modifier le statut des percepteurs.")
    values = {params[key].display_name: _value(ctx, params[key], value) for key, value in supplied.items()}
    label = "Ouvrir /" + name + "".join(f"\n{key} = {discord.utils.escape_markdown(value)}"
                                        for key, value in supplied.items())
    if len(label.encode("utf-16-le")) > 2200:
        raise EvoError("Les paramètres sont trop longs pour un aperçu complet.")
    return cmd, values, {"apercu": label, "parametres": args, "serveur": str(ctx.guild.id),
                         "salon": str(ctx.channel.id), "membre": str(ctx.member.id), "demande": str(ctx.trigger_id)}


def native_plan(ctx, args):
    return _prepare(ctx, args)[2]


async def _check_discord_policy(ctx, name):
    permissions = ctx.channel.permissions_for(ctx.member)
    if not permissions.use_application_commands:
        raise EvoError("Le demandeur ne peut pas utiliser les commandes Discord dans ce salon.")
    if permissions.administrator:
        return
    try:
        async with asyncio.timeout(2):
            rules = await ctx.bot.http.get_guild_application_command_permissions(ctx.bot.application_id, ctx.guild.id)
            if rules:
                guild_commands = await ctx.bot.tree.fetch_commands(guild=ctx.guild)
                remote = next((cmd for cmd in guild_commands if cmd.name == name), None)
                if remote is None:
                    remote = next((cmd for cmd in await ctx.bot.tree.fetch_commands() if cmd.name == name), None)
                if remote is None or any(int(rule["id"]) in {remote.id, ctx.bot.application_id}
                                         and rule.get("permissions") for rule in rules):
                    raise EvoError(f"Discord gère des dérogations pour cette commande. Utilise /{name} dans ce salon.")
    except (discord.HTTPException, TimeoutError):
        raise EvoError(f"Les droits propres à cette commande ne sont pas vérifiables. Utilise /{name}.") from None


async def confirm_native(approval, interaction):
    from utils.evo_trace import observed

    if len(approval.plan.steps) != 1 or approval.plan.steps[0][0] != "commande_native":
        return False
    approval._claim()
    ctx = approval.ctx
    try:
        if (interaction.user.id != ctx.member.id or interaction.guild_id != ctx.guild.id
                or interaction.channel_id != ctx.channel.id):
            raise EvoError("Ce parcours appartient au demandeur dans son salon d’origine.")
        await ctx.bot.ensure_evo_leadership()
        await ctx.ensure_access()
        plan = json.loads(approval.plan.steps[0][1])
        cmd, values, current = _prepare(ctx, plan["parametres"])
        if plan != current or not await ctx.bot.tree.interaction_check(interaction):
            raise EvoError("La commande ou les droits ont changé depuis l’aperçu.")
        await _check_discord_policy(ctx, cmd.name)
        interaction.extras["evo_confirmed_workflow"] = True
        async with asyncio.timeout(240):
            await cmd._invoke_with_namespace(interaction, SimpleNamespace(**values))
        observed(ctx, "commande_native", {"statut": "parcours Discord transmis"})
        summary = f"Parcours /{cmd.name} transmis. Le résultat est fourni par la commande Discord."
    except (EvoError, app_commands.AppCommandError, discord.HTTPException, TimeoutError) as exc:
        log.debug("evo native workflow ended error=%s", type(exc).__name__)
        summary = str(exc) if isinstance(exc, EvoError) else "Parcours interrompu. Consulte le dernier retour Discord."
        observed(ctx, "commande_native", {"erreur": summary})
        if not interaction.response.is_done():
            await interaction.response.send_message(summary, ephemeral=True)
    from utils.evo_trace import details_view
    await approval.message.edit(content=summary, view=details_view(ctx), allowed_mentions=discord.AllowedMentions.none())
    return True
