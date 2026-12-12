"""Commandes manuelles de galerie et confirmations liées au membre et au salon."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from io import BytesIO
import logging
from pathlib import Path
import re
import time
from typing import Literal

import discord
from discord import app_commands

from utils.dofus_wiki import search_key
from utils.evo_admin import is_staff
from utils.evo_config import EvoError
from utils.evo_gallery_store import gallery_channel
from utils.evo_image_transport import ImageInput, normalize_image, prepare_attachment

log = logging.getLogger(__name__)
NONE = discord.AllowedMentions.none()
SAMPLES = ("activite.png", "entree.png", "welcome1.png", "perco1.png")
TYPES = {"personnage": "Personnage", "reference": "Référence de jeu", "style": "Style de guilde"}


def _scope(interaction):
    return interaction.guild_id, interaction.channel_id, interaction.user.id


@asynccontextmanager
async def _command(cog, interaction, *, staff=False):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        ctx = cog._context(interaction.guild, interaction.channel, interaction.user)
        ctx.ephemeral = True
        await ctx.ensure_access()
        await cog.bot.ensure_evo_leadership()
        if staff and not is_staff(ctx):
            raise EvoError("Cette opération de galerie est réservée au Staff.")
    except EvoError as exc:
        await interaction.edit_original_response(content=str(exc), allowed_mentions=NONE)
        yield None
        return
    try:
        yield ctx
    except EvoError as exc:
        log.debug("evo gallery command refused guild_id=%s", ctx.guild.id)
        await interaction.edit_original_response(content=str(exc), allowed_mentions=NONE)
    except (discord.HTTPException, OSError, TimeoutError) as exc:
        log.debug("evo gallery command interrupted type=%s", type(exc).__name__)
        await interaction.edit_original_response(
            content="L’accès Discord a été interrompu. Consulte /evo-galerie liste avant de réessayer.",
            allowed_mentions=NONE,
        )


async def _check_character(ctx, name, owner_id):
    """Je n'utilise les fiches du propriétaire que pour vérifier son propre dépôt."""
    member = ctx.guild.get_member(owner_id)
    if not member or member.bot:
        raise EvoError("Choisis un membre actuel de la guilde.")
    if owner_id != ctx.member.id:
        if not is_staff(ctx):
            raise EvoError("Tu peux uniquement proposer tes propres captures.")
        return
    key = search_key(name)
    aliases = {search_key(member.name), search_key(member.display_name)}
    players = ctx.bot.get_cog("PlayersCog")
    if len(ctx.bot.guilds) == 1 and getattr(players, "initialized", False):
        record = players.persos_data.get(str(owner_id), {})
        aliases.update(search_key(alias) for alias in (record.get("main"), *record.get("mules", [])) if alias)
    if key and key in aliases:
        return
    profiles = ctx.bot.get_cog("ProfilCog")
    if profiles is not None:
        rows = await profiles.store.search(ctx.guild.id, name, limit=100)
        if any(p.guild_id == ctx.guild.id and p.owner_id == owner_id
               and search_key(p.player_name) == key for p in rows):
            return
    raise EvoError("Je ne retrouve pas ce personnage parmi les tiens. Enregistre-le avec "
                   "/membre principal ou /membre ajouter-mule avant de partager sa capture.")


async def _preview(interaction, image, message, view=None):
    if len(image.data) > interaction.guild.filesize_limit:
        raise EvoError("Cette image dépasse la taille permise dans ce serveur.")
    file = discord.File(BytesIO(image.data), filename="apercu.png")
    try:
        await interaction.edit_original_response(content=message, attachments=[file], view=view,
                                                  allowed_mentions=NONE)
    finally:
        file.close()
        file.fp.close()


class MemberView(discord.ui.View):
    def __init__(self, cog, scope, timeout=900):
        super().__init__(timeout=timeout)
        self.cog = cog
        self.scope = scope
        self.version = cog._state_version

    async def interaction_check(self, interaction):
        if (self.is_finished() or self.cog._closed or self.version != self.cog._state_version
                or _scope(interaction) != self.scope):
            await interaction.response.send_message(
                "Ce bouton a expiré ou appartient à un autre membre ou salon.",
                ephemeral=True, allowed_mentions=NONE,
            )
            return False
        return True

    async def on_error(self, interaction, error, item):
        log.warning("evo gallery interaction failed type=%s", type(error).__name__)
        message = str(error) if isinstance(error, EvoError) else "Impossible de poursuivre. Réessaie depuis /evo-galerie."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True, allowed_mentions=NONE)
        else:
            await interaction.response.send_message(message, ephemeral=True, allowed_mentions=NONE)


class ResumeGallery(MemberView):
    def __init__(self, cog, key, pending):
        super().__init__(cog, key[:3], timeout=max(1, pending.expires - time.monotonic()))
        self.key = key
        self.token = pending.token

    @discord.ui.button(label="Reprendre la création", style=discord.ButtonStyle.primary)
    async def resume(self, interaction, button):
        ctx = self.cog._context(interaction.guild, interaction.channel, interaction.user)
        ctx.ephemeral = len(self.key) == 4
        pending = self.cog._gallery_pending.get(ctx.session_key)
        if not pending or pending.token != self.token or pending.expires <= time.monotonic():
            raise EvoError("Cette demande d’image a expiré ou a déjà été reprise.")
        await interaction.response.defer(thinking=True, ephemeral=ctx.ephemeral)
        await self.cog._run(ctx, "reprendre", interaction.id, self.cog._interaction_sender(interaction, ctx),
                            gallery_token=self.token)


class ConfirmGallery(MemberView):
    def __init__(self, cog, scope, *, addition=None, removal=None):
        super().__init__(cog, scope)
        self.addition = addition
        self.removal = removal
        if removal:
            self.confirm.label = "Retirer de la galerie"
            self.confirm.style = discord.ButtonStyle.danger

    @discord.ui.button(label="Autoriser le partage", style=discord.ButtonStyle.success)
    async def confirm(self, interaction, button):
        if self.is_finished() or _scope(interaction) != self.scope:
            raise EvoError("Cette confirmation n’est plus disponible.")
        self.stop()
        async with _command(self.cog, interaction) as ctx:
            if not ctx:
                return
            if self.removal:
                row = await self.cog.gallery_store.remove(ctx, self.removal)
                text = f"Référence retirée de la galerie · {row['name']}."
            else:
                if self.addition["kind"] == "personnage":
                    await _check_character(ctx, self.addition["name"], self.addition["owner_id"])
                row = await self.cog.gallery_store.add(ctx, **self.addition)
                text = f"Référence partagée · {row['name']} · code {row['id']}."
            await interaction.edit_original_response(content=text, allowed_mentions=NONE)

    @discord.ui.button(label="Annuler", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self.stop()
        await interaction.response.edit_message(content="Opération annulée.", view=None, attachments=[])


class OwnerRequest(MemberView):
    def __init__(self, cog, ctx, addition):
        super().__init__(cog, (ctx.guild.id, ctx.channel.id, addition["owner_id"]))
        self.addition = addition
        self.staff_id = ctx.member.id

    @discord.ui.button(label="Vérifier ma capture en privé", style=discord.ButtonStyle.primary)
    async def review(self, interaction, button):
        async with _command(self.cog, interaction) as ctx:
            if not ctx:
                return
            staff = ctx.guild.get_member(self.staff_id)
            if not staff or not is_staff(self.cog._context(ctx.guild, ctx.channel, staff)):
                raise EvoError("Le Staff à l’origine du partage ne peut plus le proposer.")
            await self.cog._offer_gallery(ctx, interaction, **self.addition)
            self.stop()


class GalleryCommands:
    gallery = app_commands.Group(name="evo-galerie", guild_only=True,
                                 description="Gérer les références visuelles partagées avec Evo.")

    async def _offer_gallery(self, ctx, interaction, kind, name, attachment, source_message=None, owner_id=None):
        name = " ".join(name.split())
        if not re.fullmatch(r"[\w][\w .’'()-]{0,79}", name) or not search_key(name):
            raise EvoError("Choisis un nom simple de 1 à 80 caractères, sans mention ni lien.")
        addition = dict(kind=kind, name=name, attachment=attachment,
                        source_message=source_message, owner_id=owner_id)
        if source_message is not None:
            current = (await self.gallery_store.snapshot(ctx))["channel_id"]
            if current != source_message.channel.id:
                raise EvoError("Le salon configuré a changé. Relance l’import.")
            gallery_channel(ctx, current)
        if kind == "personnage":
            await _check_character(ctx, name, owner_id)
            if owner_id != ctx.member.id:
                view = OwnerRequest(self, ctx, addition)
                await ctx.channel.send(
                    f"Le Staff propose une capture de **{name}** à <@{owner_id}> pour la galerie. "
                    "Seul son propriétaire peut la vérifier puis autoriser son utilisation.",
                    view=view, allowed_mentions=NONE,
                )
                await interaction.edit_original_response(
                    content="La proposition attend la validation du propriétaire dans ce salon pendant 15 minutes.",
                    allowed_mentions=NONE,
                )
                return
        elif kind not in TYPES or not is_staff(ctx):
            raise EvoError("Référence de guilde réservée au Staff.")
        image = attachment if isinstance(attachment, ImageInput) else await prepare_attachment(attachment)
        text = (f"**{TYPES[kind]} · {name}**\n"
                "La guilde pourra consulter cette image et l’utiliser pour des créations envoyées à OpenAI. "
                "Tu peux retirer ce partage avec /evo-galerie supprimer. "
                "Les illustrations déjà publiées resteront sur Discord.")
        await _preview(interaction, image, text, ConfirmGallery(self, _scope(interaction), addition=addition))

    @gallery.command(name="configurer", description="Staff · Choisir le salon à parcourir pour les références.")
    async def configure_gallery(self, interaction: discord.Interaction, salon: discord.TextChannel):
        async with _command(self, interaction, staff=True) as ctx:
            if ctx:
                await self.gallery_store.configure(ctx, salon)
                await interaction.edit_original_response(
                    content=f"Salon de galerie enregistré · <#{salon.id}>. Utilise /evo-galerie importer pour classer les images.",
                    allowed_mentions=NONE,
                )

    @gallery.command(name="importer", description="Staff · Classer les images d’un salon, par pages de 100 messages.")
    @app_commands.describe(message="Identifiant facultatif d’un message précis du salon configuré.")
    async def import_gallery(self, interaction: discord.Interaction, message: str | None = None):
        from utils.evo_gallery_import import browse_import

        async with _command(self, interaction, staff=True) as ctx:
            if ctx:
                if message and (not re.fullmatch(r"[0-9]{1,20}", message) or not 0 < int(message) < 2**64):
                    raise EvoError("Indique l’identifiant numérique du message Discord.")
                await browse_import(self, ctx, interaction, self._offer_gallery,
                                    message_id=int(message) if message else None)

    @gallery.command(name="personnage", description="Proposer une capture de ton personnage à la guilde.")
    @app_commands.describe(joueur="Staff · Proposer la capture à son propriétaire pour validation.")
    async def gallery_character(self, interaction: discord.Interaction, nom: str, image: discord.Attachment,
                                joueur: discord.Member | None = None):
        async with _command(self, interaction) as ctx:
            if ctx:
                await self._offer_gallery(ctx, interaction, "personnage", nom, image, owner_id=(joueur or ctx.member).id)

    @gallery.command(name="style", description="Staff · Proposer une illustration pour le style de la guilde.")
    async def gallery_style(self, interaction: discord.Interaction, nom: str, image: discord.Attachment | None = None,
                            modele: Literal["activite.png", "entree.png", "welcome1.png", "perco1.png"] | None = None):
        async with _command(self, interaction, staff=True) as ctx:
            if ctx:
                if bool(image) == bool(modele):
                    raise EvoError("Choisis soit une image jointe, soit une illustration proposée.")
                if modele:
                    if modele not in SAMPLES:
                        raise EvoError("Modèle absent de la sélection.")
                    path = Path(__file__).resolve().parents[1] / modele
                    image = await normalize_image(await asyncio.to_thread(path.read_bytes), modele)
                await self._offer_gallery(ctx, interaction, "style", nom, image)

    @gallery.command(name="reference", description="Staff · Proposer une monture, un familier ou un objet de jeu.")
    async def gallery_reference(self, interaction: discord.Interaction, nom: str, image: discord.Attachment):
        async with _command(self, interaction, staff=True) as ctx:
            if ctx:
                await self._offer_gallery(ctx, interaction, "reference", nom, image)

    @gallery.command(name="liste", description="Consulter les références et leurs codes par pages de 10.")
    async def list_gallery(self, interaction: discord.Interaction, page: app_commands.Range[int, 1, 10000] = 1):
        async with _command(self, interaction) as ctx:
            if ctx:
                rows = (await self.gallery_store.snapshot(ctx))["entries"][::-1]
                pages = max(1, (len(rows) + 9) // 10)
                if page > pages:
                    raise EvoError(f"Choisis une page entre 1 et {pages}.")
                lines = [f"**Galerie Evolution · {page}/{pages}**"]
                for row in rows[(page - 1) * 10:page * 10]:
                    lines.append(f"{TYPES[row['kind']]} · {row['name']} · {row['id']}")
                if not rows:
                    lines.append("Aucune référence ici. Ajoute une capture avec /evo-galerie personnage.")
                await interaction.edit_original_response(content="\n".join(lines), allowed_mentions=NONE)

    @gallery.command(name="voir", description="Voir une référence par son nom ou son code, en privé.")
    async def show_gallery(self, interaction: discord.Interaction, nom: str):
        async with _command(self, interaction) as ctx:
            if ctx:
                rows = (await self.gallery_store.snapshot(ctx))["entries"]
                found = [e for e in rows if e["id"] == nom or search_key(e["name"]) == search_key(nom)]
                if not found:
                    raise EvoError("Aucune référence accessible sous ce nom.")
                if len(found) > 1:
                    raise EvoError("Plusieurs références correspondent. Utilise un code de /evo-galerie liste.")
                image = await self.gallery_store.load(ctx, found[0])
                await self.gallery_store.validate(ctx, found)
                await _preview(interaction, image, found[0]["name"])

    @gallery.command(name="supprimer", description="Retirer une référence avec son code de /evo-galerie liste.")
    async def remove_gallery(self, interaction: discord.Interaction, code: str):
        async with _command(self, interaction) as ctx:
            if ctx:
                rows = (await self.gallery_store.snapshot(ctx))["entries"]
                row = next((e for e in rows if e["id"] == code), None)
                if not row or (row["owner_id"] != ctx.member.id and not is_staff(ctx)):
                    raise EvoError("Référence absente ou retrait non autorisé.")
                await interaction.edit_original_response(
                    content=f"Retirer **{row['name']}** ({code}) de la galerie ? Les publications existantes restent visibles.",
                    view=ConfirmGallery(self, _scope(interaction), removal=code), allowed_mentions=NONE,
                )
