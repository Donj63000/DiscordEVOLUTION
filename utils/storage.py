import os
import asyncio
import io
from contextlib import closing
import json
import logging
from typing import Dict, Optional

from models import EventData

import discord
from discord.ext import commands
from utils.channel_resolver import resolve_text_channel
from utils.console_store import check_history_access

logger = logging.getLogger(__name__)
STAFF_ROLE_NAME = os.getenv("IASTAFF_ROLE", os.getenv("STAFF_ROLE_NAME", "Staff"))


class EventStore:
    """Simple storage helper for events and conversations."""

    MARKER = "===EVENTSTORE==="

    def __init__(self, bot: commands.Bot, console_channel: str = "console"):
        self.bot = bot
        self.console_channel_name = console_channel
        self.console_channel: Optional[discord.TextChannel] = None
        self.backend = None
        self.db = None
        self.events: Dict[str, EventData] = {}
        self.conversations: Dict[str, list] = {}
        self.metadata: dict = {}
        self._lock = asyncio.Lock()
        self._snapshot = None
        self._uncertain = False
        self._loaded = False
        self._console_auto_create = (os.getenv("CONSOLE_AUTO_CREATE", "1") or "1").strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }

    async def _resolve_console_channel(self) -> Optional[discord.TextChannel]:
        default_name = os.getenv("CHANNEL_CONSOLE", self.console_channel_name or "console")
        for guild in list(getattr(self.bot, "guilds", []) or []):
            channel = resolve_text_channel(
                guild,
                id_env="CHANNEL_CONSOLE_ID",
                name_env="CHANNEL_CONSOLE",
                default_name=default_name,
            )
            if channel:
                return channel
        if not self._console_auto_create:
            return None
        if os.getenv("CHANNEL_CONSOLE_ID"):
            return None
        for guild in list(getattr(self.bot, "guilds", []) or []):
            me = guild.me or (guild.get_member(self.bot.user.id) if self.bot.user else None)
            if not me or not getattr(me.guild_permissions, "manage_channels", False):
                continue
            overwrites = {
                guild.default_role: discord.PermissionOverwrite(
                    view_channel=False,
                    read_messages=False,
                    send_messages=False,
                    read_message_history=False,
                ),
                me: discord.PermissionOverwrite(
                    view_channel=True,
                    read_messages=True,
                    send_messages=True,
                    attach_files=True,
                    manage_messages=True,
                    read_message_history=True,
                ),
            }
            staff_role = discord.utils.find(
                lambda role: getattr(role, "name", None) == STAFF_ROLE_NAME,
                getattr(guild, "roles", []) or [],
            )
            if staff_role is not None:
                overwrites[staff_role] = discord.PermissionOverwrite(
                    view_channel=True,
                    read_messages=True,
                    send_messages=True,
                    read_message_history=True,
                )
            try:
                return await guild.create_text_channel(
                    default_name,
                    overwrites=overwrites,
                    reason="Console persistence channel",
                )
            except (discord.Forbidden, discord.HTTPException):
                continue
        return None

    async def connect(self):
        if self.db is not None:
            return
        db_url = os.getenv("DATABASE_URL")
        if db_url:
            self.backend = "postgres"
            try:
                import asyncpg
            except ImportError as exc:
                raise RuntimeError(
                    "DATABASE_URL is set but asyncpg is not installed. Add asyncpg to requirements.txt."
                ) from exc
            try:
                self.db = await asyncpg.create_pool(dsn=db_url)
                await self._init_db()
                logger.info("EventStore connected to PostgreSQL.")
                return
            except Exception as exc:
                await self.close()
                raise RuntimeError(f"PostgreSQL configured but unavailable: {exc}") from exc
        self.backend = "console"
        self.console_channel = await self._resolve_console_channel()
        if not self.console_channel:
            logger.warning(
                "Console channel not found; persistence disabled. "
                "Set CHANNEL_CONSOLE_ID or create #console."
            )

    async def _init_db(self):
        if not self.db:
            return
        await self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY,
                data JSONB
            )
            """
        )
        await self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                data JSONB
            )
            """
        )
        await self.db.execute(
            "CREATE TABLE IF NOT EXISTS event_store_metadata (id TEXT PRIMARY KEY, data JSONB)"
        )

    async def close(self):
        if self.db is not None:
            pool, self.db = self.db, None
            await pool.close()

    async def load(self):
        async with self._lock:
            await self._reload()
            return {"events": dict(self.events), "conversations": dict(self.conversations)}

    async def _reload(self):
        if self.backend == "postgres":
            def decode(value):
                return json.loads(value) if isinstance(value, str) else value

            events = await self.db.fetch("SELECT id, data FROM events")
            conversations = await self.db.fetch("SELECT id, data FROM conversations")
            metadata = await self.db.fetch("SELECT id, data FROM event_store_metadata")
            payload = {
                "events": {r["id"]: decode(r["data"]) for r in events},
                "conversations": {r["id"]: decode(r["data"]) for r in conversations},
                "metadata": {r["id"]: decode(r["data"]) for r in metadata},
            }
        else:
            payload = await self._read_console()
        events = {str(key): EventData.from_dict(row) for key, row in payload["events"].items()}
        conversations = payload["conversations"]
        if not isinstance(conversations, dict) or any(
            not isinstance(messages, list) for messages in conversations.values()
        ):
            raise ValueError("Format des conversations événementielles invalide.")
        metadata = payload.get("metadata", {})
        if not isinstance(metadata, dict):
            raise ValueError("Format des métadonnées événementielles invalide.")
        self.events, self.conversations, self.metadata = events, conversations, metadata
        self._uncertain = False
        self._loaded = True
        logger.debug("Reprise des événements : backend=%s total=%d", self.backend, len(events))

    async def _channel(self):
        if self.console_channel is None:
            self.console_channel = await self._resolve_console_channel()
        if self.console_channel is None:
            raise RuntimeError("Salon #console indisponible pour les événements.")
        return self.console_channel

    async def _read_console(self):
        channel = await self._channel()
        check_history_access(channel)
        async for message in channel.history(limit=None):
            content = message.content or ""
            if (message.author != self.bot.user or getattr(message, "webhook_id", None)
                    or not content.startswith(self.MARKER)):
                continue
            self._snapshot = message
            for attachment in message.attachments:
                if attachment.filename.endswith(".json"):
                    return json.loads((await attachment.read()).decode("utf-8-sig"))
            body = content.partition("```json")[2].strip()
            if not body.endswith("```"):
                raise ValueError("Dernière sauvegarde des événements illisible.")
            return json.loads(body[:-3])
        self._snapshot = None
        return {"events": {}, "conversations": {}}

    async def _write_console(self, events, conversations, metadata):
        channel = await self._channel()
        payload = {
            "events": {key: event.model_dump(mode="json", exclude_none=True) for key, event in events.items()},
            "conversations": conversations,
            "metadata": metadata,
        }
        body = json.dumps(payload, ensure_ascii=False).replace("`", "\\u0060")
        content = f"{self.MARKER}\n```json\n{body}\n```"
        if len(content.encode("utf-16-le")) // 2 <= 2000:
            await self._publish(channel, content)
        else:
            with closing(discord.File(io.BytesIO(body.encode("utf-8")), filename="event_store.json")) as attachment:
                await self._publish(channel, f"{self.MARKER} (fichier)", attachment)

    async def _publish(self, channel, content, attachment=None):
        if self._snapshot is not None:
            try:
                self._snapshot = await self._snapshot.edit(
                    content=content, attachments=[attachment] if attachment else [],
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.NotFound:
                self._snapshot = None
                if attachment:
                    attachment.reset(seek=True)
        if self._snapshot is None:
            kwargs = {"file": attachment} if attachment else {}
            self._snapshot = await channel.send(content, allowed_mentions=discord.AllowedMentions.none(), **kwargs)
        if not self._snapshot.pinned:
            await self._snapshot.pin(reason="Sauvegarde des événements")

    async def _change(self, table, key, value):
        async with self._lock:
            if self._uncertain or not self._loaded:
                await self._reload()
            sources = {"events": self.events, "conversations": self.conversations, "event_store_metadata": self.metadata}
            current = sources[table]
            candidate = dict(current)
            if value is None:
                candidate.pop(key, None)
            else:
                candidate[key] = value
            sources[table] = candidate
            self._uncertain = True
            if self.backend == "postgres":
                if value is None:
                    await self.db.execute(f"DELETE FROM {table} WHERE id=$1", key)
                else:
                    encoded = value.model_dump_json() if isinstance(value, EventData) else json.dumps(value)
                    await self.db.execute(
                        f"INSERT INTO {table}(id, data) VALUES($1, $2) "
                        "ON CONFLICT(id) DO UPDATE SET data=EXCLUDED.data", key, encoded,
                    )
            else:
                await self._write_console(sources["events"], sources["conversations"], sources["event_store_metadata"])
            self.events = sources["events"]
            self.conversations = sources["conversations"]
            self.metadata = sources["event_store_metadata"]
            self._uncertain = False
            logger.debug("Écriture événementielle confirmée : backend=%s table=%s id=%s", self.backend, table, key)
            return key in current

    async def save_event(self, event_id: str, payload: EventData):
        await self._change("events", str(event_id), payload)

    async def save_conversation(self, conv_id: str, transcript: Optional[list]):
        await self._change("conversations", str(conv_id), list(transcript) if transcript is not None else None)

    async def delete_event(self, event_id: str) -> bool:
        return await self._change("events", str(event_id), None)

    async def save_operation(self, key: str, operation: Optional[dict]):
        await self._change("event_store_metadata", "creation:" + key, dict(operation) if operation else None)

    async def import_legacy(self, records: dict[str, EventData]):
        async with self._lock:
            if self._uncertain or not self._loaded:
                await self._reload()
            if self.metadata.get("legacy_imported"):
                return
            events = {**records, **self.events}
            metadata = {**self.metadata, "legacy_imported": True}
            self._uncertain = True
            if self.backend == "postgres":
                async with self.db.acquire() as connection, connection.transaction():
                    for key, event in records.items():
                        await connection.execute(
                            "INSERT INTO events VALUES ($1, $2) ON CONFLICT (id) DO NOTHING",
                            key, event.model_dump_json(),
                        )
                    await connection.execute(
                        "INSERT INTO event_store_metadata VALUES ('legacy_imported','true'::jsonb) "
                        "ON CONFLICT (id) DO NOTHING"
                    )
            else:
                await self._write_console(events, self.conversations, metadata)
            self.events, self.metadata = events, metadata
            self._uncertain = False
            logger.debug("Import des anciens événements terminé : %d fiches", len(records))
