import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord import app_commands

from slash_commands import SlashCommandsCog
from test_slash_commands import EVALUATE_ANNOTATION, IS_INSIDE_CLASS, load_command_inventory, slash_bot
from tests_evo.test_agent_commands import agent
from utils.evo_commands import (
    _ACTIVITY_ROUTES, _MEMBER, _STAFF, command_inventory, command_schemas, prepare_command, execute_command,
)
from utils.evo_config import EvoError
from utils.evo_native import _MEMBER as NATIVE_MEMBER, _STAFF as NATIVE_STAFF, confirm_native
from utils.evo_private_flow import cancel_workflows
from utils.evo_trace import details_view, intent, observed, selected
from utils.slash_support import notify_private_workflow


@pytest.fixture(autouse=True)
def real_discord_schemas(monkeypatch, _patch_discord_utils):
    monkeypatch.setattr(discord.utils, "evaluate_annotation", EVALUATE_ANNOTATION)
    monkeypatch.setattr(discord.utils, "is_inside_class", IS_INSIDE_CLASS)


@pytest.mark.asyncio
async def test_every_installed_command_has_an_adapter_or_an_existing_policy(slash_bot, monkeypatch):
    from enquete import EnqueteCog
    from evo import EvoCog

    monkeypatch.delenv("ENABLE_AI_COMMANDS", raising=False)
    monkeypatch.setenv("EVO_ENABLED", "1")
    load_command_inventory(slash_bot)
    for cls in (EnqueteCog, EvoCog):
        for cmd in cls.__cog_app_commands__:
            slash_bot.tree.add_command(cmd, override=True)
    cog = SlashCommandsCog(slash_bot)
    cog.register_commands()
    routes = {" ".join(path) for path in cog.routes}
    from utils.command_policy import MANUAL_GALLERY_COMMANDS, MANUAL_STAFF_COMMANDS

    assert routes <= _MEMBER | _STAFF | _ACTIVITY_ROUTES | MANUAL_STAFF_COMMANDS
    assert not MANUAL_STAFF_COMMANDS.intersection(_MEMBER | _STAFF | _ACTIVITY_ROUTES | NATIVE_STAFF | NATIVE_MEMBER)
    native = {cmd.qualified_name for cmd in slash_bot.tree.walk_commands()
              if isinstance(cmd, app_commands.Command) and cmd.qualified_name not in routes}
    assert MANUAL_GALLERY_COMMANDS == {name for name in native if name.startswith("evo-galerie ")}
    assert MANUAL_GALLERY_COMMANDS.isdisjoint(NATIVE_MEMBER | NATIVE_STAFF)
    assert native - {"evo"} - MANUAL_GALLERY_COMMANDS <= NATIVE_MEMBER | NATIVE_STAFF
    assert {"profil importer", "ticket", "avis", "clear console"} <= routes
    assert {"perco", "organisation", "exo", "enquete", "evo-budget", "evo-oublier", "evo-exo"} <= native
    assert cog.activity_context_menu.name == "Créer une activité"
    cog.cog_unload()


@pytest.mark.asyncio
async def test_staff_can_find_but_never_delegate_manual_announcement_verification(agent):
    from slash_commands import generic_route

    ctx, _, _ = agent

    @ctx.bot.command(name="annonce-verifier")
    async def verify(call, announce_id: str, message_id: int):
        pytest.fail("La vérification de l’annonce doit être lancée directement par le Staff.")

    catalog = ctx.bot.get_cog("SlashCommandsCog")
    catalog._register_route(generic_route(verify))
    assert command_inventory(ctx, recherche="annonce-verifier")["total"] == 0
    ctx.member._roles.append(201)
    row, = command_inventory(ctx, recherche="annonce-verifier")["commandes"]
    assert row["commande"] == "/annonce-verifier" and "manuelle" in row["parcours"]
    assert "annonce-verifier" not in json.dumps(command_schemas(ctx))
    options = {"commande": "annonce-verifier", "options": ["a", "456"]}
    with pytest.raises(EvoError):
        await prepare_command(ctx, "commande_discord", options)
    with pytest.raises(EvoError):
        await execute_command(ctx, "commande_discord", {"parametres": options})


@pytest.mark.asyncio
async def test_evo_only_delegates_ordinary_announcement_cancellations(agent):
    from slash_commands import generic_route

    ctx, _, _ = agent
    ctx.member._roles.append(201)
    restrictions = []

    @ctx.bot.command(name="annonce-cancel")
    async def cancel(call, announce_id: str):
        restrictions.append(call.slash_values["_evo_cancel_scheduled_only"])
        await call.send("Annulation traitée.")

    ctx.bot.get_cog("SlashCommandsCog")._register_route(generic_route(cancel))
    _, plan = await prepare_command(ctx, "commande_discord", {"commande": "annonce-cancel", "options": ["a"]})
    await execute_command(ctx, "commande_discord", plan)
    assert restrictions == [True]


@pytest.mark.asyncio
async def test_ticket_acknowledgement_is_sent_only_after_native_dm_opens(agent):
    ctx, _, _ = agent
    ctx.ephemeral = False
    pending = asyncio.Event()
    scope = []

    @ctx.bot.command(name="ticket")
    async def ticket(call):
        scope.append((call.author.id, call.private_response))
        await notify_private_workflow(call)
        await pending.wait()

    from slash_commands import generic_route
    catalog = ctx.bot.get_cog("SlashCommandsCog")
    catalog._register_route(generic_route(ticket))
    args = {"commande": "ticket", "options": []}
    _, plan = await prepare_command(ctx, "commande_discord", args)
    assert scope == []
    try:
        receipt = await execute_command(ctx, "commande_discord", plan)
        assert receipt["statut"] == "en attente"
        assert scope == [(ctx.member.id, True)]
        with pytest.raises(EvoError, match="déjà en cours"):
            await execute_command(ctx, "commande_discord", plan)
    finally:
        await cancel_workflows(ctx.bot)


@pytest.mark.asyncio
async def test_scan_only_receives_author_supplied_url(agent):
    from slash_commands import generic_route

    ctx, _, _ = agent
    requested = "https://example.org/annonce"
    ctx.request_text = f"Vérifie le lien {requested}"
    calls = []

    @ctx.bot.command(name="scan")
    async def scan(call, *, url: str):
        calls.append(url)
        await call.send("Vérification terminée")

    ctx.bot.get_cog("SlashCommandsCog")._register_route(generic_route(scan))
    args = {"commande": "scan", "options": ["https://example.org/autre"]}
    with pytest.raises(EvoError, match="fourni explicitement"):
        await prepare_command(ctx, "commande_discord", args)
    args["options"] = [requested]
    _, plan = await prepare_command(ctx, "commande_discord", args)
    assert not calls
    receipt = await execute_command(ctx, "commande_discord", plan)
    assert receipt["commande_executee"] and calls == [requested]


@pytest.mark.asyncio
async def test_perco_native_checks_options_and_requires_original_actor(agent, monkeypatch):
    ctx, _, _ = agent
    calls = []

    @ctx.bot.tree.command(name="perco")
    @app_commands.check(lambda interaction: interaction.user.id == ctx.member.id)
    async def perco(interaction: discord.Interaction, etat: str = ""):
        calls.append(etat)
        await interaction.response.send_message("Statut", ephemeral=True)

    assert command_inventory(ctx, recherche="perco")["total"] == 1
    with pytest.raises(EvoError, match="Staff"):
        await prepare_command(ctx, "commande_native", {"commande": "perco", "options": [{"nom": "etat", "valeur": "full"}]})
    args = {"commande": "perco", "options": []}
    _, plan = await prepare_command(ctx, "commande_native", args)
    approval = SimpleNamespace(ctx=ctx, plan=SimpleNamespace(steps=[("commande_native", json.dumps(plan))]),
                               _claim=Mock(), message=SimpleNamespace(edit=AsyncMock()))
    ctx.bot.ensure_evo_leadership = AsyncMock()
    ctx.interaction.extras = {}
    ctx.interaction.response.send_message = AsyncMock()
    monkeypatch.setattr(type(ctx.bot.http), "get_guild_application_command_permissions", AsyncMock(return_value=[]))
    role = ctx.guild.default_role
    monkeypatch.setattr(role, "_permissions", role.permissions.value | discord.Permissions(use_application_commands=True).value)
    assert await confirm_native(approval, ctx.interaction)
    assert calls == [""]
    approval._claim.assert_called_once()
    ctx.interaction.response.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_details_are_private_revalidated_and_hide_payloads(agent):
    ctx, _, _ = agent
    intent(ctx, "Compter les membres du rôle")
    selected(ctx, "membres_role_discord")
    observed(ctx, "membres_role_discord", {"total": 42, "membres": ["nom confidentiel"]})
    view = details_view(ctx)
    button = view.children[0]
    interaction = ctx.interaction
    interaction.response.send_message = AsyncMock()
    interaction.response.defer = AsyncMock()
    await button.callback(interaction)
    delivered = interaction.followup.send.call_args
    assert delivered.kwargs["ephemeral"]
    assert "total 42" in delivered.args[0] and "nom confidentiel" not in delivered.args[0]
    interaction.user = SimpleNamespace(id=9999)
    await button.callback(interaction)
    interaction.response.send_message.assert_awaited_once()
    assert interaction.followup.send.await_count == 1
    view.stop()


@pytest.mark.asyncio
async def test_details_in_direct_message_require_original_private_channel(agent, monkeypatch):
    ctx, _, _ = agent
    ctx.origin_message = ctx.interaction.message
    intent(ctx, "Consulter mes rôles")
    view = details_view(ctx)
    click = ctx.interaction
    click.guild_id, click.channel_id = None, 433
    click.response.defer, click.response.send_message = AsyncMock(), AsyncMock()
    monkeypatch.setattr(discord.Member, "dm_channel", property(lambda _: SimpleNamespace(id=433)))
    await view.children[0].callback(click)
    assert click.followup.send.await_args.kwargs["ephemeral"]
    click.channel_id = 434
    await view.children[0].callback(click)
    click.response.send_message.assert_awaited_once()
    assert click.followup.send.await_count == 1
    view.stop()


@pytest.mark.asyncio
async def test_native_command_permissions_are_rechecked_before_callback(agent, monkeypatch):
    from utils.evo_native import _check_discord_policy, native_commands

    ctx, _, _ = agent

    @ctx.bot.tree.command(name="perco")
    @app_commands.default_permissions()
    async def perco(interaction: discord.Interaction):
        pytest.fail("Cette commande exige un administrateur.")

    assert "perco" not in native_commands(ctx)
    with pytest.raises(EvoError, match="utiliser les commandes"):
        await _check_discord_policy(ctx, "perco")
    role = ctx.guild.default_role
    monkeypatch.setattr(role, "_permissions", role.permissions.value | discord.Permissions(use_application_commands=True).value)
    monkeypatch.setattr(type(ctx.bot.http), "get_guild_application_command_permissions",
                        AsyncMock(return_value=[{"id": "456", "permissions": [{"permission": False}]}]))
    monkeypatch.setattr(ctx.bot.tree, "fetch_commands", AsyncMock(return_value=[SimpleNamespace(name="perco", id=456)]))
    with pytest.raises(EvoError, match="dérogations"):
        await _check_discord_policy(ctx, "perco")


@pytest.mark.asyncio
async def test_organisation_confirmed_in_evo_uses_original_form_and_local_draft(agent, monkeypatch):
    import organisation

    ctx, _, _ = agent
    cog = organisation.OrganisationCog(ctx.bot)
    monkeypatch.setattr(cog, "_is_staff", lambda member: True)
    monkeypatch.setattr(cog, "_find_organisation_channel", lambda guild: ctx.channel)
    ctx.interaction.extras = {"evo_confirmed_workflow": True}
    ctx.interaction.response.send_modal = AsyncMock()
    await cog.organisation_slash.callback(cog, ctx.interaction)
    form = ctx.interaction.response.send_modal.await_args.args[0]
    assert form.use_legacy_ai is False
    monkeypatch.setattr(organisation, "AI_ENABLED", True)
    monkeypatch.setattr(organisation, "ai_service_enabled", lambda _: True)
    monkeypatch.setattr(cog, "_client", object())
    paid = AsyncMock()
    monkeypatch.setattr(cog, "_call_openai_json", paid)
    draft = organisation.OrganisationDraft("id", ctx.member.id, ctx.guild.id, "PvP", "", "Arène", 5,
                                           "Rejoignez-nous", use_legacy_ai=form.use_legacy_ai)
    await cog._generate_announcement(draft)
    assert "PvP" in draft.title and draft.body
    paid.assert_not_awaited()
