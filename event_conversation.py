# coding: utf-8
"""
Cog : EventConversation – version « rôle & salon privés par événement »
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import dateparser
import discord


def _ensure_utils() -> None:
    utils = getattr(discord, "utils", None)
    if utils is None:
        return
    if not hasattr(utils, "is_inside_class"):

        def _is_inside_class(obj: Any) -> bool:
            qualname = getattr(obj, "__qualname__", "")
            return "." in qualname and "<locals>" not in qualname

        try:
            setattr(utils, "is_inside_class", _is_inside_class)
        except Exception:
            return
    if not hasattr(utils, "evaluate_annotation"):

        def _evaluate_annotation(
            annotation: Any,
            globalns: Optional[Dict[str, Any]] = None,
            localns: Optional[Dict[str, Any]] = None,
            cache: Optional[Dict[str, Any]] = None,
        ):
            if isinstance(annotation, str):
                try:
                    return eval(annotation, globalns or {}, localns or {})
                except Exception:
                    return annotation
            return annotation

        try:
            setattr(utils, "evaluate_annotation", _evaluate_annotation)
        except Exception:
            return


_ensure_utils()
from discord.ext import commands
from utils.slash_support import delete_invocation_message, notify_private_workflow
from zoneinfo import ZoneInfo

from models import EventData
from models.event_data import event_capacity
from utils.console_store import ConsoleStore
from utils.storage import EventStore
from utils.datetime_utils import parse_french_datetime
from utils.channel_resolver import resolve_text_channel

__all__ = ["setup"]

# --------------------------------------------------------------------------- #
# Configuration générale                                                      #
# --------------------------------------------------------------------------- #

LOCAL_TZ = ZoneInfo("Europe/Paris")
DM_TIMEOUT = 15 * 60
MIN_DELTA = timedelta(minutes=5)
MAX_DESC_LEN = 1_000

SYSTEM_PROMPT = (
    "Tu es EvolutionBOT et tu aides à créer un événement Discord. "
    "À partir de la conversation suivante, fournis UNIQUEMENT un JSON strict "
    'avec les clés : name, description, start_time, end_time, location, max_slots, dungeon_name. '
    "Les dates sont au format JJ/MM/AAAA HH:MM. Mets null si information manquante."
)

EMBED_COLOR_PREVIEW = 0x3498DB
EMBED_COLOR_ANNOUNCE = 0x1ABC9C

STAFF_ROLE_NAME = "Staff"               # rôle qui doit voir le salon privé
EVENT_CAT_NAME = "Événements"           # catégorie où créer les salons privés


# --------------------------------------------------------------------------- #
# Utils                                                                       #
# --------------------------------------------------------------------------- #

_slug_re = re.compile(r"[^a-z0-9-]+")


def slugify(txt: str) -> str:
    """event name -> 'tournoi-among-us' (max 90 car)."""
    slug = _slug_re.sub("-", txt.lower()).strip("-")
    return slug[:90] if slug else "event"


# --------------------------------------------------------------------------- #
# Data : EventDraft                                                           #
# --------------------------------------------------------------------------- #

@dataclass(slots=True)
class EventDraft:
    name: str
    description: str
    start_time: datetime                 # UTC aware
    end_time: datetime                   # UTC aware
    location: Optional[str] = None
    max_slots: Optional[int] = None
    dungeon_name: str = "Donjon"

    # ---------- helpers date --------------------------------------------- #
    @staticmethod
    def _parse_dt(raw: str | datetime | None) -> Optional[datetime]:
        if raw is None:
            return None
        if isinstance(raw, datetime):
            dt = raw
        else:
            try:
                dt = datetime.fromisoformat(raw.strip())
            except ValueError:
                try:
                    dt = datetime.strptime(raw, "%d/%m/%Y %H:%M")
                except ValueError:
                    dt = dateparser.parse(
                        raw,
                        languages=["fr"],
                        settings={
                            "TIMEZONE": str(LOCAL_TZ),
                            "RETURN_AS_TIMEZONE_AWARE": True,
                            "PREFER_DATES_FROM": "future",
                        },
                    )
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=LOCAL_TZ)
        return dt.astimezone(timezone.utc)

    # ---------- from JSON ------------------------------------------------- #
    @classmethod
    def from_json(cls, obj: Dict[str, Any]) -> "EventDraft":
        start = cls._parse_dt(obj.get("start_time"))
        end = cls._parse_dt(obj.get("end_time"))
        if start is None:
            raise ValueError("La date de début est manquante ou mal comprise.")
        if end is None:
            end = start + timedelta(hours=1)
        if end <= start:
            raise ValueError("L’heure de fin doit être après l’heure de début.")
        return cls(
            name=str(obj.get("name") or "Événement")[:100],
            description=str(obj.get("description") or "Aucune description")[:MAX_DESC_LEN],
            start_time=start,
            end_time=end,
            location=str(obj["location"]) if obj.get("location") else None,
            max_slots=event_capacity(obj.get("max_slots")),
            dungeon_name=str(obj.get("dungeon_name") or "Donjon"),
        )

    # ---------- embeds ---------------------------------------------------- #
    def _fmt_dt(self, dt: datetime) -> str:
        return dt.strftime("%d/%m/%Y %H:%M UTC")

    def to_preview_embed(self) -> discord.Embed:
        e = discord.Embed(title=f"📅 {self.name}", description=self.description, colour=EMBED_COLOR_PREVIEW)
        e.add_field(name="Début", value=self._fmt_dt(self.start_time), inline=False)
        e.add_field(name="Fin", value=self._fmt_dt(self.end_time), inline=False)
        if self.location:
            e.add_field(name="Lieu", value=self.location, inline=False)
        e.add_field(name="Donjon", value=self.dungeon_name, inline=False)
        if self.max_slots is not None:
            e.add_field(name="Places dispo", value=str(self.max_slots), inline=False)
        return e

    def to_announce_embed(self) -> discord.Embed:
        e = discord.Embed(title=f"📣 {self.name}", description=self.description, colour=EMBED_COLOR_ANNOUNCE)
        e.add_field(
            name="Quand",
            value=f"{self._fmt_dt(self.start_time)} • <t:{int(self.start_time.timestamp())}:R>",
            inline=False,
        )
        e.add_field(name="Fin", value=self._fmt_dt(self.end_time), inline=False)
        if self.location:
            e.add_field(name="Lieu", value=self.location, inline=False)
        e.add_field(name="Donjon", value=self.dungeon_name, inline=False)
        if self.max_slots is not None:
            e.add_field(name="Places dispo", value=str(self.max_slots), inline=False)
        e.set_footer(text="Clique sur un des boutons pour t’inscrire ⤵️")
        return e


# --------------------------------------------------------------------------- #
# UI : Confirm / RSVP                                                         #
# --------------------------------------------------------------------------- #

class ConfirmView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=DM_TIMEOUT)
        self.value: Optional[bool] = None

    @discord.ui.button(label="Valider ✅", style=discord.ButtonStyle.success)
    async def _confirm(self, itx: discord.Interaction, _: discord.ui.Button):
        self.value = True
        await itx.response.defer()
        self.stop()

    @discord.ui.button(label="Annuler ❌", style=discord.ButtonStyle.danger)
    async def _cancel(self, itx: discord.Interaction, _: discord.ui.Button):
        self.value = False
        await itx.response.defer()
        self.stop()


class RSVPView(discord.ui.View):
    def __init__(self, role: discord.Role, max_slots: Optional[int], *, parent_cog, store_data):
        super().__init__(timeout=None)
        self.role = role
        self.max_slots = max_slots
        self.parent = parent_cog
        self.store_data = store_data
        self._going: set[int] = set(store_data.get("going", []))
        self._lock = asyncio.Lock()
        self._active = True
        self._uncertain = False

    @discord.ui.button(label="Je participe ✅", style=discord.ButtonStyle.success, custom_id="rsvp_yes")
    async def rsvp_yes(self, itx: discord.Interaction, button: discord.ui.Button):
        await self._change(itx, True)

    @discord.ui.button(label="Me désinscrire ❌", style=discord.ButtonStyle.danger, custom_id="rsvp_no")
    async def rsvp_no(self, itx: discord.Interaction, button: discord.ui.Button):
        await self._change(itx, False)

    async def _change(self, itx, joining):
        await itx.response.defer(ephemeral=True, thinking=True)
        async def respond(text):
            await itx.edit_original_response(content=text)
        async with self._lock:
            user_id = itx.user.id
            if not self._active:
                return await respond("Les inscriptions à cet événement sont fermées.")
            if self._uncertain:
                try:
                    state = await self.parent.store.load()
                    event = state["events"].get(str(self.store_data["event_id"]))
                    if event is None:
                        self._active = False
                        return await respond("Cet événement n'est plus disponible.")
                    self._going = set(event.going or ())
                    self.store_data["going"] = sorted(self._going)
                    self._uncertain = False
                except Exception:
                    return await respond("La sauvegarde reste indisponible. Réessaie plus tard.")
            if (user_id in self._going) == joining:
                roles = getattr(itx.user, "roles", None)
                if roles is not None and (self.role in roles) != joining:
                    try:
                        reconcile = itx.user.add_roles if joining else itx.user.remove_roles
                        await reconcile(self.role, reason="Réconciliation de l'inscription")
                    except discord.HTTPException:
                        return await respond("Discord n'a pas confirmé la mise à jour du rôle.")
                return await respond("Votre inscription est déjà à jour.")
            if joining and self.max_slots and len(self._going) >= self.max_slots:
                return await respond("Désolé, il n’y a plus de place !")
            apply_role = itx.user.add_roles if joining else itx.user.remove_roles
            undo_role = itx.user.remove_roles if joining else itx.user.add_roles
            try:
                await apply_role(self.role, reason="Inscription événement" if joining else "Désinscription événement")
            except discord.Forbidden:
                return await respond("Discord a refusé la modification du rôle.")
            going = self._going | {user_id} if joining else self._going - {user_id}
            candidate = {**self.store_data, "going": sorted(going)}
            try:
                await self.parent._persist_store_data(candidate)
            except Exception:
                logging.getLogger(__name__).exception("Vérification de la sauvegarde RSVP")
                try:
                    state = await self.parent.store.load()
                    saved = state["events"].get(str(candidate["event_id"]))
                except Exception:
                    self._uncertain = True
                    return await respond("Sauvegarde incertaine. Réessaie après la reprise.")
                if saved is None or set(saved.going or ()) != going:
                    try:
                        await undo_role(self.role, reason="Annulation de la modification non sauvegardée")
                    except discord.HTTPException:
                        logging.getLogger(__name__).exception("Réconciliation du rôle événement impossible")
                    return await respond("Modification non confirmée. Réessaie.")
            self._going = going
            self.store_data.update(candidate)
            await respond("✅ Inscription enregistrée !" if joining else "Désinscription effectuée.")


# --------------------------------------------------------------------------- #
# Cog principal                                                               #
# --------------------------------------------------------------------------- #

class EventConversationCog(commands.Cog):
    def __new__(cls, *args, **kwargs):
        _ensure_utils()
        return super().__new__(cls)

    def __init__(
        self,
        bot: commands.Bot,
        *,
        announce_channel_name: str = "organisation",
    ):
        self.bot = bot
        self.announce_channel_name = announce_channel_name
        self.store = EventStore(bot)
        self.console: Optional[ConsoleStore] = None
        self._conversations: Dict[int, List[str]] = {}
        self.log = logging.getLogger(__name__).getChild("EventConversation")
        self._restore_lock = asyncio.Lock()
        self._cleanup_lock = asyncio.Lock()
        self._restored = False
        self._startup_task = None
        self._cleanups = {}
        self._views = {}
        self._recoveries = {}
        self._view_retries = {}

    # ---------- lifecycle ------------------------------------------------- #
    async def cog_load(self) -> None:
        self.console = ConsoleStore(self.bot)
        self._startup_task = asyncio.create_task(self._start_after_ready())

    async def _start_after_ready(self):
        await self.bot.wait_until_ready()
        while not self._restored:
            await self.on_ready()
            if not self._restored:
                await asyncio.sleep(30)

    @commands.Cog.listener()
    async def on_ready(self):
        try:
            await self._restore_once()
        except Exception:
            self.log.exception("Restauration des événements suspendue, une nouvelle tentative est possible.")

    async def _restore_once(self):
        async with self._restore_lock:
            if self._restored:
                return
            await self.store.connect()
            await self.store.load()
            if not self.store.metadata.get("legacy_imported"):
                channel = await self.store._channel()
                legacy = await self.console.load_all(channel)
                missing = {
                    str(key): self._store_data_to_event(rec) for key, rec in legacy.items()
                    if str(key) not in self.store.events
                }
                await self.store.import_legacy(missing)
            self._conversations = {int(k): list(v) for k, v in self.store.conversations.items()}
            for key, operation in list(self.store.metadata.items()):
                if key.startswith("creation:"):
                    operation_key = key.removeprefix("creation:")
                    try:
                        await self._recover_creation(operation_key, operation)
                    except Exception:
                        self.log.exception("Compensation différée pour l'opération %s", operation_key)
                        self._retry_recovery(operation_key, operation)
            for event_id, event in list(self.store.events.items()):
                rec = self._event_data_to_store_data(event_id, event)
                if rec:
                    try:
                        await self._restore_view(rec)
                    except (discord.HTTPException, RuntimeError):
                        self.log.exception("Restauration différée pour l'événement %s", event_id)
                        self._retry_view(event_id)
            self._restored = True
            self.log.debug("Restauration des événements terminée.")

    async def cog_unload(self):
        tasks = [task for task in [self._startup_task, *self._cleanups.values(),
                                   *self._recoveries.values(), *self._view_retries.values()] if task]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for view in self._views.values():
            view.stop()
        await self.store.close()

    def _retry_view(self, event_id):
        if event_id in self._view_retries:
            return

        async def retry():
            while True:
                await asyncio.sleep(60)
                event = self.store.events.get(str(event_id))
                if event is None:
                    return
                try:
                    await self._restore_view(self._event_data_to_store_data(event_id, event))
                    return
                except (discord.HTTPException, RuntimeError):
                    self.log.exception("Vue événementielle en attente : %s", event_id)

        task = asyncio.create_task(retry())
        self._view_retries[event_id] = task
        task.add_done_callback(lambda completed: self._view_retries.pop(event_id, None))

    # --------------------------------------------------------------------- #
    # Commande !event                                                       #
    # --------------------------------------------------------------------- #
    @commands.command(name="event")
    @commands.has_role(STAFF_ROLE_NAME)
    async def cmd_event(self, ctx: commands.Context) -> None:
        """Workflow DM pour créer un événement."""
        if ctx.guild is None:
            return await ctx.reply("Cette commande doit être utilisée dans un serveur.")
        if self._startup_task is not None and not self._restored:
            try:
                await self._restore_once()
            except Exception:
                self.log.exception("Initialisation impossible avant la création d'un événement.")
                return await ctx.reply("La sauvegarde des événements est indisponible. Réessaie plus tard.")

        try:
            await delete_invocation_message(ctx, delay=0)
        except discord.HTTPException:
            pass

        dm = await ctx.author.create_dm()
        await dm.send(
            "Décris ton événement en **plusieurs messages** puis tape `terminé`.\n"
            "*(15 min d’inactivité ⇒ annulation)*"
        )
        await notify_private_workflow(ctx)

        # ----- collecte DM -----
        transcript: List[str] = []
        self._conversations[ctx.author.id] = transcript
        await self.store.save_conversation(str(ctx.author.id), transcript)

        try:
            def check(m: discord.Message) -> bool:
                return m.author == ctx.author and isinstance(m.channel, discord.DMChannel)

            while True:
                try:
                    msg = await self.bot.wait_for(
                        "message", timeout=DM_TIMEOUT, check=check
                    )
                except asyncio.TimeoutError:
                    await dm.send("⏱️ Temps écoulé, conversation annulée.")
                    self._conversations.pop(ctx.author.id, None)
                    return

                if msg.content.lower().startswith("terminé"):
                    break
                transcript.append(msg.content.strip())
                await self.store.save_conversation(str(ctx.author.id), transcript)

            # ----- appel IA -----
            ia_cog = self.bot.get_cog("IACog")
            if ia_cog is None:
                return await dm.send("❌ Le module IA n’est pas disponible.")

            prompt = f"{SYSTEM_PROMPT}\n\nTRANSCRIPT:\n" + "\n".join(transcript)
            try:
                resp, _ = await ia_cog.generate_content_with_fallback_async(prompt)
                raw_json = self._extract_json(
                    resp.text if hasattr(resp, "text") else str(resp)
                )
                ai_payload = json.loads(raw_json)
                draft = EventDraft.from_json(ai_payload)

                # -------- Fallback date si IA renvoie un passé / trop proche --------
                now = discord.utils.utcnow()
                if draft.start_time <= now + MIN_DELTA:
                    alt = parse_french_datetime(" ".join(transcript))
                    if alt and alt > now + MIN_DELTA:
                        delta = draft.end_time - draft.start_time
                        draft.start_time = alt
                        draft.end_time = alt + delta
            except Exception as exc:
                self.log.exception("Erreur IA/parsing : %s", exc)
                return await dm.send(
                    f"Impossible d’analyser la réponse IA :\n```\n{exc}\n```")

            # ----- preview -----
            view_confirm = ConfirmView()
            preview_msg = await dm.send(
                embed=draft.to_preview_embed(), view=view_confirm
            )
            await view_confirm.wait()
            await preview_msg.edit(view=None)

            if view_confirm.value is not True:
                await dm.send("Événement annulé. 👍")
                return

            # ----- vérifs -----
            now = discord.utils.utcnow()
            if draft.start_time < now + MIN_DELTA:
                return await dm.send(
                    "⚠️ La date de début doit être au moins 5 minutes dans le futur."
                )
            if draft.end_time <= draft.start_time:
                return await dm.send("⚠️ L’heure de fin doit être après l’heure de début.")

            guild: discord.Guild = ctx.guild  # type: ignore[assignment]

            await self._publish_draft(ctx, dm, guild, draft)
        finally:
            self._conversations.pop(ctx.author.id, None)
            await self.store.save_conversation(str(ctx.author.id), None)

    async def _publish_draft(self, ctx, dm, guild, draft):
        announce_channel = resolve_text_channel(
            guild, id_env="ORGANISATION_CHANNEL_ID", name_env="ORGANISATION_CHANNEL_NAME",
            default_name=self.announce_channel_name,
        )
        if announce_channel is None:
            return await dm.send(f"❌ Canal #{self.announce_channel_name} introuvable.")
        key = uuid.uuid4().hex
        operation = {"guild_id": guild.id, "channel_id": announce_channel.id,
                     "started_at": discord.utils.utcnow().isoformat(), "next": "role_id"}
        reason = f"Événement Evolution {key}"
        created = []
        committed = False
        writing_event = False
        view = None
        awaiting_discord = False

        async def record(kind, resource, next_step):
            nonlocal awaiting_discord
            awaiting_discord = False
            created.append(resource)
            operation[kind] = resource.id
            operation["next"] = next_step
            await self.store.save_operation(key, operation)

        try:
            await self.store.save_operation(key, operation)
            awaiting_discord = True
            role = await self._create_event_role(guild, draft, reason=reason)
            await record("role_id", role, "event_channel_id")
            awaiting_discord = True
            private = await self._create_event_channel(guild, draft, role, reason=reason)
            await record("event_channel_id", private, "event_id")
            awaiting_discord = True
            scheduled = await guild.create_scheduled_event(
                name=draft.name, description=draft.description, start_time=draft.start_time,
                end_time=draft.end_time, entity_type=discord.EntityType.external,
                location=draft.location or private.jump_url, privacy_level=discord.PrivacyLevel.guild_only,
                reason=reason,
            )
            await record("event_id", scheduled, "message_id")
            data = {
                **operation, "message_id": None, "max_slots": draft.max_slots,
                "dungeon": draft.dungeon_name, "going": [], "ends_at": draft.end_time.isoformat(),
                "title": draft.name, "description": draft.description,
                "starts_at": draft.start_time.isoformat(), "author_id": ctx.author.id,
                "timezone": str(LOCAL_TZ), "location": draft.location,
            }
            view = RSVPView(role, draft.max_slots, parent_cog=self, store_data=data)
            view._active = False
            async with view._lock:
                embed = draft.to_announce_embed()
                embed.url = f"https://discord.com/events/{guild.id}/{scheduled.id}"
                awaiting_discord = True
                announcement = await announce_channel.send(embed=embed, view=view)
                await record("message_id", announcement, None)
                data["message_id"] = announcement.id
                writing_event = True
                await self._persist_store_data(data)
                committed = True
        except Exception as exc:
            self.log.exception("Création événementielle interrompue : opération %s", key)
            if writing_event and not isinstance(exc, (discord.Forbidden, discord.NotFound)):
                try:
                    state = await self.store.load()
                    saved = state["events"].get(str(operation["event_id"]))
                    committed = saved is not None and saved.announce_message_id == operation["message_id"]
                except Exception:
                    if view is not None:
                        view.stop()
                    self._retry_recovery(key, operation)
                    return await dm.send("Résultat de la sauvegarde incertain. Les ressources seront vérifiées à la reprise.")
            if not committed:
                if view is not None:
                    view.stop()
                refused = isinstance(exc, discord.HTTPException) and 400 <= exc.status < 500
                if awaiting_discord and not refused:
                    self._retry_recovery(key, operation)
                elif await self._delete_created(created):
                    await self.store.save_operation(key, None)
                else:
                    self._retry_recovery(key, operation)
                return await dm.send("❌ La publication de l’événement a échoué.")
        self._views[scheduled.id] = view
        view._active = True
        self._track_cleanup(role, private, draft.end_time, scheduled.id)
        try:
            await self.store.save_operation(key, None)
        except Exception:
            self.log.exception("Clôture du journal reportée pour l'événement %s", scheduled.id)
        await dm.send("✅ Événement créé, salon privé ouvert et annoncé !")

    async def _delete_created(self, resources):
        complete = True
        for resource in reversed(resources):
            try:
                await resource.delete()
            except discord.NotFound:
                continue
            except discord.HTTPException:
                complete = False
                self.log.exception("Compensation reportée pour la ressource %s", resource.id)
        return complete

    async def _recover_creation(self, key, operation):
        event_id = operation.get("event_id")
        if event_id and str(event_id) in self.store.events:
            await self.store.save_operation(key, None)
            return
        guild = self.bot.get_guild(operation["guild_id"])
        if guild is None:
            raise RuntimeError("Serveur de l'opération événementielle indisponible.")
        operation = dict(operation)
        if missing := operation.get("next"):
            started_at = datetime.fromisoformat(operation["started_at"])
            if missing == "message_id":
                try:
                    channel = await guild.fetch_channel(operation["channel_id"])
                except discord.NotFound:
                    pass
                else:
                    url = f"https://discord.com/events/{guild.id}/{event_id}"
                    async for message in channel.history(limit=None, after=started_at):
                        if message.author == self.bot.user and any(embed.url == url for embed in message.embeds):
                            operation[missing] = message.id
                            break
            else:
                actions = {"role_id": discord.AuditLogAction.role_create,
                           "event_channel_id": discord.AuditLogAction.channel_create,
                           "event_id": discord.AuditLogAction.scheduled_event_create}
                async for entry in guild.audit_logs(limit=None, after=started_at, user=self.bot.user, action=actions[missing]):
                    if entry.reason == f"Événement Evolution {key}":
                        operation[missing] = entry.target.id
                        break
                event_id = operation.get("event_id")
            if not operation.get(missing) and discord.utils.utcnow() < started_at + timedelta(minutes=1):
                raise RuntimeError("La création Discord est encore en cours de vérification.")
        resources = []
        if role_id := operation.get("role_id"):
            role = next((role for role in await guild.fetch_roles() if role.id == role_id), None)
            if role:
                resources.append(role)
        fetches = []
        if channel_id := operation.get("event_channel_id"):
            fetches.append((guild.fetch_channel, channel_id))
        if event_id:
            fetches.append((guild.fetch_scheduled_event, event_id))
        if message_id := operation.get("message_id"):
            try:
                channel = await guild.fetch_channel(operation["channel_id"])
            except discord.NotFound:
                pass
            else:
                fetches.append((channel.fetch_message, message_id))
        for fetch, identifier in fetches:
            try:
                resources.append(await fetch(identifier))
            except discord.NotFound:
                pass
        if not await self._delete_created(resources):
            raise RuntimeError("La compensation événementielle sera réessayée.")
        await self.store.save_operation(key, None)

    def _retry_recovery(self, key, operation):
        if key in self._recoveries:
            return

        async def retry():
            while True:
                await asyncio.sleep(60)
                try:
                    await self.store.load()
                    event_id = operation.get("event_id")
                    await self._recover_creation(key, operation)
                    if event_id and (event := self.store.events.get(str(event_id))):
                        await self._restore_view(self._event_data_to_store_data(event_id, event))
                    return
                except Exception:
                    self.log.exception("Compensation événementielle en attente : %s", key)

        task = asyncio.create_task(retry())
        self._recoveries[key] = task
        task.add_done_callback(lambda completed: self._recoveries.pop(key, None))

    async def _create_event_role(self, guild: discord.Guild, draft: EventDraft, *, reason="Rôle participants event") -> discord.Role:
        role_name = f"Participe à l'event {draft.name}"[:100]
        return await guild.create_role(name=role_name, mentionable=True, reason=reason)

    async def _create_event_channel(
        self, guild: discord.Guild, draft: EventDraft, role: discord.Role, *, reason="Salon de l'événement"
    ) -> discord.TextChannel:
        slug = slugify(draft.name)
        category = discord.utils.get(guild.categories, name=EVENT_CAT_NAME)
        if category is None:
            category = await guild.create_category(EVENT_CAT_NAME, reason="Catégorie événements")
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            role: discord.PermissionOverwrite(view_channel=True, send_messages=True),
        }
        staff = discord.utils.get(guild.roles, name=STAFF_ROLE_NAME)
        if staff:
            overwrites[staff] = discord.PermissionOverwrite(view_channel=True)
        return await guild.create_text_channel(f"event-{slug}", overwrites=overwrites, category=category, reason=reason)

    # ------------------------------------------------------------------ #
    # Cleanup                                                            #
    # ------------------------------------------------------------------ #
    def _track_cleanup(self, role, channel, end_time, event_id):
        if event_id in self._cleanups:
            return

        async def run():
            while True:
                try:
                    await self._schedule_cleanup(role, channel, end_time, event_id)
                    return
                except Exception:
                    self.log.exception("Nettoyage reporté pour l'événement %s", event_id)
                    await asyncio.sleep(60)

        task = asyncio.create_task(run())
        self._cleanups[event_id] = task
        task.add_done_callback(lambda completed: self._cleanups.pop(event_id, None))

    async def _schedule_cleanup(self, role, channel, end_time, event_id):
        delay = (end_time - discord.utils.utcnow()).total_seconds()
        if delay > 0:
            await asyncio.sleep(delay)
        async with self._cleanup_lock:
            view = self._views.get(event_id)
            if view is not None:
                async with view._lock:
                    view._active = False
            other_events = [event for key, event in self.store.events.items() if key != str(event_id)]
            for resource, field in ((channel, "event_channel_id"), (role, "temp_role_id")):
                if resource is None or any(getattr(event, field) == resource.id for event in other_events):
                    continue
                try:
                    await resource.delete(reason="Fin de l’événement")
                except discord.NotFound:
                    pass
            await self.store.delete_event(str(event_id))
            view = self._views.pop(event_id, None)
            if view is not None:
                view.stop()

    # ------------------------------------------------------------------ #
    # Persistence                                                        #
    # ------------------------------------------------------------------ #
    def _event_data_to_store_data(self, event_id: str | int, event: EventData) -> Optional[dict]:
        try:
            starts_at = event.starts_at.isoformat()
        except AttributeError:
            return None
        try:
            eid_int = int(event_id)
        except (TypeError, ValueError):
            eid_int = event.scheduled_event_id or event_id

        return {
            "event_id": eid_int,
            "message_id": event.announce_message_id,
            "channel_id": event.channel_id,
            "role_id": event.temp_role_id,
            "event_channel_id": event.event_channel_id,
            "max_slots": event.max_participants,
            "dungeon": event.dungeon_name,
            "going": event.going or [],
            "ends_at": event.ends_at.isoformat() if event.ends_at else None,
            "guild_id": event.guild_id,
            "title": event.title,
            "description": event.description,
            "starts_at": starts_at,
            "author_id": event.author_id,
            "timezone": event.timezone,
            "location": event.location,
        }

    def _store_data_to_event(self, store_data: dict) -> EventData:
        def _parse_dt(val: datetime | str | None) -> Optional[datetime]:
            if val is None:
                return None
            return val if isinstance(val, datetime) else datetime.fromisoformat(val)

        return EventData(
            guild_id=store_data.get("guild_id") or 0,
            channel_id=store_data.get("channel_id") or 0,
            title=store_data.get("title") or "Événement",
            description=store_data.get("description") or "",
            starts_at=_parse_dt(store_data.get("starts_at")) or discord.utils.utcnow(),
            ends_at=_parse_dt(store_data.get("ends_at")),
            max_participants=None if store_data.get("max_slots") in (0, "0") else store_data.get("max_slots"),
            timezone=store_data.get("timezone"),
            temp_role_id=store_data.get("role_id"),
            author_id=store_data.get("author_id"),
            location=store_data.get("location"),
            dungeon_name=store_data.get("dungeon"),
            event_channel_id=store_data.get("event_channel_id"),
            announce_message_id=store_data.get("message_id"),
            scheduled_event_id=store_data.get("event_id"),
            going=store_data.get("going"),
        )

    async def _persist_store_data(self, store_data: dict) -> None:
        event_data = self._store_data_to_event(store_data)
        await self.store.save_event(str(store_data.get("event_id")), event_data)

    # ------------------------------------------------------------------ #
    # Restaurer les views après reboot                                   #
    # ------------------------------------------------------------------ #
    async def _restore_view(self, rec: dict):
        event_id = int(rec["event_id"])
        rec["event_id"] = event_id
        guild = self.bot.get_guild(rec["guild_id"]) if rec.get("guild_id") else None
        announce = None
        message = None
        access_error = None
        try:
            if rec.get("channel_id"):
                announce = await self.bot.fetch_channel(rec["channel_id"])
                guild = guild or announce.guild
            if announce and rec.get("message_id"):
                message = await announce.fetch_message(rec["message_id"])
        except discord.NotFound:
            pass
        except discord.HTTPException as exc:
            access_error = exc
        if guild is None:
            if private_id := rec.get("event_channel_id"):
                try:
                    guild = (await self.bot.fetch_channel(private_id)).guild
                except discord.NotFound:
                    pass
        if guild is None and rec.get("role_id"):
            guild = next((g for g in self.bot.guilds if g.get_role(rec["role_id"])), None)
        if guild is None or (
            rec.get("guild_id") and guild.id != rec["guild_id"]
        ) or (announce and announce.guild != guild):
            raise RuntimeError(f"Serveur de l'événement {event_id} indisponible.")
        role = guild.get_role(rec["role_id"]) if rec.get("role_id") else None
        if role is None and rec.get("role_id"):
            role = next((r for r in await guild.fetch_roles() if r.id == rec["role_id"]), None)
        if role and message and event_id not in self._views:
            view = RSVPView(role, rec.get("max_slots"), parent_cog=self, store_data=rec)
            self.bot.add_view(view, message_id=message.id)
            self._views[event_id] = view
        if rec.get("ends_at"):
            end = datetime.fromisoformat(rec["ends_at"])
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
            channel_id = rec.get("event_channel_id")
            channel = guild.get_channel(channel_id) if channel_id else None
            if channel_id and channel is None:
                try:
                    channel = await guild.fetch_channel(channel_id)
                except discord.NotFound:
                    pass
            self._track_cleanup(role, channel, end, event_id)
        if access_error:
            raise access_error

    # ------------------------------------------------------------------ #
    # Misc helpers                                                       #
    # ------------------------------------------------------------------ #
    @staticmethod
    def _extract_json(text: str) -> str:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end == -1 or end < start:
            raise ValueError("JSON introuvable dans la réponse IA.")
        return text[start : end + 1]


# --------------------------------------------------------------------------- #
# Setup                                                                       #
# --------------------------------------------------------------------------- #
async def setup(bot: commands.Bot):
    await bot.add_cog(EventConversationCog(bot))
