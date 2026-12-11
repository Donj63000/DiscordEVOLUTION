from __future__ import annotations

from dataclasses import dataclass, field
import inspect
import logging

import discord

from utils.evo_config import EvoError
from utils.evo_safety import clean


log = logging.getLogger(__name__)


@dataclass
class RequestTrace:
    intention: str = ""
    choices: list[str] = field(default_factory=list)
    results: list[str] = field(default_factory=list)


def _trace(ctx):
    trace = getattr(ctx, "request_trace", None)
    if trace is None:
        trace = ctx.request_trace = RequestTrace()
    return trace


def intent(ctx, label):
    _trace(ctx).intention = clean(label, 180)


def selected(ctx, name):
    choices = _trace(ctx).choices
    name = clean(name, 70)
    if name not in choices and len(choices) < 32:
        choices.append(name)


def observed(ctx, name, result, *, cached=False):
    trace = _trace(ctx)
    if len(trace.results) >= 48:
        return
    result = result if isinstance(result, dict) else {}
    if result.get("erreur"):
        state = "échec · " + clean(result["erreur"], 160)
    elif result.get("resultat_incertain"):
        state = "effet incertain"
    elif "a_preciser" in result or "clarification" in result:
        state = "précision nécessaire"
    elif result.get("publication_complete") is False:
        state = "publication incomplète"
    elif result.get("action_effectuee") is True:
        state = "action confirmée"
    elif result.get("action_effectuee") is False:
        state = "action incomplète"
    elif result.get("verification_complete") is False:
        state = "lecture partielle"
    elif result.get("image_preparee"):
        state = "affiche préparée"
    else:
        state = clean(result.get("statut") or "résultat reçu", 90)
    counts = []
    for key in ("total", "nombre_observe", "nombre_membres_examines", "page"):
        if type(result.get(key)) is int:
            counts.append(f"{key.replace('_', ' ')} {result[key]}")
    detail = " · ".join([state, *counts])
    trace.results.append(f"{clean(name, 70)} — {'cache · ' if cached else ''}{detail}")
    log.debug("evo trace tool=%s cached=%s partial=%s error=%s", name, cached,
              result.get("verification_complete") is False, bool(result.get("erreur")))


def _render(ctx):
    trace = _trace(ctx)
    intention = trace.intention or clean(getattr(ctx, "request_text", ""), 180) or "Demande Evo"
    selected_tools = ", ".join(trace.choices) or "Aucun"
    lines = ["**Demande**", intention, "**Outils sélectionnés**", selected_tools,
             "**Exécution, résultats et limites**", *(trace.results or ["Aucun appel enregistré."])]
    return "\n".join(lines)


class Details(discord.ui.Button):
    def __init__(self, ctx):
        super().__init__(label="Détails", style=discord.ButtonStyle.secondary)
        self.ctx = ctx

    async def callback(self, interaction):
        from utils.evo_operations import check_sources
        from utils.evo_messages import split_messages

        ctx = self.ctx
        private_message = ctx.ephemeral and getattr(ctx, "origin_message", None) is not None
        if private_message:
            dm = getattr(ctx.member, "dm_channel", None)
            same_channel = interaction.guild_id is None and dm is not None and interaction.channel_id == dm.id
        else:
            same_channel = interaction.guild_id == ctx.guild.id and interaction.channel_id == ctx.channel.id
        if interaction.user.id != ctx.member.id or not same_channel:
            await interaction.response.send_message("Ces détails sont réservés au demandeur dans ce salon.",
                                                    ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            for part in split_messages(_render(ctx)):
                await ctx.ensure_access()
                check_sources(ctx)
                if ctx.before_publish:
                    check = ctx.before_publish()
                    if inspect.isawaitable(check):
                        await check
                await interaction.followup.send(part, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except (EvoError, discord.Forbidden):
            await interaction.followup.send("Les droits pour consulter ces détails ont changé.", ephemeral=True)


def add_details(view, ctx):
    if getattr(ctx, "request_trace", None) is not None:
        view.add_item(Details(ctx))
    return view


def details_view(ctx):
    return (add_details(discord.ui.View(timeout=ctx.config.session_seconds), ctx)
            if getattr(ctx, "request_trace", None) is not None else None)
