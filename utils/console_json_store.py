from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
from copy import deepcopy
from weakref import WeakValueDictionary
from datetime import timezone
from typing import Any, Optional

import discord

from utils.channel_resolver import resolve_text_channel
from utils.discord_history import fetch_channel_history

log = logging.getLogger(__name__)
_WRITE_LOCKS = WeakValueDictionary()


def _read_bool_env(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in {"0", "false", "no", "off"}


class ConsoleJSONSnapshotStore:
    """Generic JSON snapshot persistence backed by the Discord #console channel."""

    def __init__(
        self,
        bot: discord.Client,
        *,
        marker: str,
        filename: str,
        default_channel_name: str = "console",
        channel_id_env: str = "CHANNEL_CONSOLE_ID",
        channel_name_env: str = "CHANNEL_CONSOLE",
        history_limit_env: str = "CONSOLE_HISTORY_LIMIT",
        history_limit_default: int = 200,
        pin_messages: Optional[bool] = None,
    ) -> None:
        self.bot = bot
        self.marker = marker
        self.filename = filename
        self.default_channel_name = default_channel_name
        self.channel_id_env = channel_id_env
        self.channel_name_env = channel_name_env
        self.history_limit_env = history_limit_env
        self.history_limit_default = history_limit_default
        self.pin_messages = (
            _read_bool_env("CONSOLE_PIN_SNAPSHOTS", False)
            if pin_messages is None
            else pin_messages
        )

    def _history_limit(self) -> int:
        try:
            return max(
                int(
                    os.getenv(
                        self.history_limit_env,
                        os.getenv("CONSOLE_HISTORY_LIMIT", str(self.history_limit_default)),
                    )
                ),
                0,
            )
        except (TypeError, ValueError):
            return max(self.history_limit_default, 0)

    async def resolve_channel(self, guild: Optional[discord.Guild] = None) -> Optional[discord.TextChannel]:
        target_guilds: list[discord.Guild] = []
        if guild is not None:
            target_guilds.append(guild)
        for existing in list(getattr(self.bot, "guilds", []) or []):
            if existing not in target_guilds:
                target_guilds.append(existing)
        for candidate_guild in target_guilds:
            channel = resolve_text_channel(
                candidate_guild,
                id_env=self.channel_id_env,
                name_env=self.channel_name_env,
                default_name=self.default_channel_name,
            )
            if channel is not None:
                return channel
        return None

    def _message_sort_key(self, message: discord.Message) -> tuple[float, int]:
        created_at = getattr(message, "created_at", None)
        if created_at is None:
            return 0.0, int(getattr(message, "id", 0) or 0)
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        return created_at.timestamp(), int(getattr(message, "id", 0) or 0)

    def _is_snapshot_message(self, message: discord.Message) -> bool:
        author = getattr(message, "author", None)
        bot_user = getattr(self.bot, "user", None)
        if bot_user is not None and author is not None and author != bot_user:
            return False
        content = getattr(message, "content", "") or ""
        if self.marker in content:
            return True
        for attachment in getattr(message, "attachments", []) or []:
            if getattr(attachment, "filename", None) == self.filename:
                return True
        return False

    def _extract_inline_json(self, content: str) -> Optional[dict[str, Any]]:
        fence = "```"
        _, found, raw = content.partition(f"{fence}json")
        if found:
            raw = raw.lstrip()
            try:
                data, end = json.JSONDecoder().raw_decode(raw)
            except ValueError:
                log.debug("JSON invalide dans le message %s.", self.marker)
                return None
            if isinstance(data, dict) and raw[end:].lstrip().startswith(fence):
                return data
        return None

    async def extract_payload(self, message: discord.Message) -> Optional[dict[str, Any]]:
        for attachment in getattr(message, "attachments", []) or []:
            if getattr(attachment, "filename", None) != self.filename:
                continue
            try:
                raw = await attachment.read()
                data = json.loads(raw.decode("utf-8"))
                if isinstance(data, dict):
                    return data
            except (ValueError, UnicodeDecodeError):
                log.debug("Failed to read JSON attachment %s.", self.filename, exc_info=True)
        content = getattr(message, "content", "") or ""
        return self._extract_inline_json(content)

    async def _candidate_messages(
        self,
        channel: discord.TextChannel,
        *,
        current_message_id: Optional[int] = None,
    ) -> list[discord.Message]:
        checked: set[int] = set()
        candidates: list[discord.Message] = []

        def add_candidate(message: Optional[discord.Message]) -> None:
            if message is None:
                return
            mid = getattr(message, "id", None)
            if mid is None or mid in checked:
                return
            checked.add(mid)
            candidates.append(message)

        if current_message_id:
            try:
                current = await channel.fetch_message(current_message_id)
            except discord.NotFound:
                current = None
            if current and self._is_snapshot_message(current):
                add_candidate(current)

        pins = await channel.pins()
        for message in pins:
            if self._is_snapshot_message(message):
                add_candidate(message)

        limit = self._history_limit()
        if limit > 0:
            history = await fetch_channel_history(channel, limit=limit, reason=f"{self.marker}.history", raise_errors=True)
            for message in history:
                if self._is_snapshot_message(message):
                    add_candidate(message)

        candidates.sort(key=self._message_sort_key, reverse=True)
        return candidates

    async def load_latest(
        self,
        *,
        guild: Optional[discord.Guild] = None,
        channel: Optional[discord.TextChannel] = None,
        current_message_id: Optional[int] = None,
    ) -> tuple[Optional[discord.Message], Optional[dict[str, Any]]]:
        target_channel = channel or await self.resolve_channel(guild)
        if target_channel is None:
            return None, None
        candidates = await self._candidate_messages(target_channel, current_message_id=current_message_id)
        for message in candidates:
            payload = await self.extract_payload(message)
            if payload is not None:
                return message, payload
        if candidates:
            raise ValueError(f"Aucune sauvegarde lisible dans #console ({self.marker})")
        return None, None

    async def _ensure_pinned(self, message: discord.Message) -> None:
        if not self.pin_messages:
            return
        if not message.pinned:
            await message.pin(reason=f"Snapshot {self.filename}")

    def _dump_payload(self, payload: dict[str, Any]) -> str:
        return json.dumps(payload, indent=4, ensure_ascii=False, sort_keys=True)

    def _etag(self, payload: dict[str, Any]) -> str:
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.md5(body.encode("utf-8")).hexdigest()

    async def save(
        self,
        payload: dict[str, Any],
        *,
        guild: Optional[discord.Guild] = None,
        channel: Optional[discord.TextChannel] = None,
        current_message_id: Optional[int] = None,
    ) -> Optional[discord.Message]:
        target_channel = channel or await self.resolve_channel(guild)
        if target_channel is None:
            return None

        payload = deepcopy(payload)
        key = (asyncio.get_running_loop(), target_channel.id, self.marker)
        lock = _WRITE_LOCKS.setdefault(key, asyncio.Lock())
        async with lock:
            existing, previous = await self.load_latest(
                channel=target_channel, current_message_id=current_message_id,
            )
            if existing is not None and previous == payload:
                await self._ensure_pinned(existing)
                return existing
            return await self.replace(target_channel, existing, payload)

    async def replace(self, channel, existing, payload: dict[str, Any]) -> discord.Message:
        """Je conserve la génération précédente jusqu'à confirmation du remplacement."""
        body = self._dump_payload(payload)
        header = f"{self.marker} etag:{self._etag(payload)}"
        content = f"{header}\n```json\n{body}\n```"
        attached = len(content.encode("utf-16-le")) // 2 > 2000 or "```" in body
        if attached:
            content = f"{header} (fichier)"

        async def write(*, edit):
            file = discord.File(io.BytesIO(body.encode("utf-8")), filename=self.filename) if attached else None
            try:
                if edit:
                    return await existing.edit(content=content, attachments=[file] if file else [])
                if file:
                    return await channel.send(content, file=file)
                return await channel.send(content)
            finally:
                if file:
                    file.close()

        async def verified(message):
            remote = await channel.fetch_message(message.id)
            if not self._is_snapshot_message(remote) or await self.extract_payload(remote) != payload:
                raise ValueError(f"Sauvegarde illisible dans #console ({self.marker})")
            return remote

        if existing is not None:
            await self._ensure_pinned(existing)
            try:
                edited = await write(edit=True)
            except Exception:
                log.debug("Édition incertaine pour %s, relecture du message.", self.marker, exc_info=True)
                try:
                    remote = await channel.fetch_message(existing.id)
                except discord.NotFound:
                    remote = None
                if remote is not None and await self.extract_payload(remote) == payload:
                    await self._ensure_pinned(remote)
                    return remote
            else:
                message = edited or existing
                await self._ensure_pinned(message)
                return message
        try:
            replacement = await write(edit=False)
        except Exception:
            log.debug("Envoi incertain pour %s, recherche du contenu publié.", self.marker, exc_info=True)
            for candidate in await self._candidate_messages(channel):
                if existing is not None and candidate.id <= existing.id:
                    continue
                if await self.extract_payload(candidate) == payload:
                    replacement = candidate
                    break
            else:
                raise
        replacement = await verified(replacement)
        await self._ensure_pinned(replacement)
        if existing is not None and existing.id != replacement.id:
            try:
                await existing.delete()
            except (discord.HTTPException, OSError):
                log.warning("Ancienne sauvegarde %s conservée pour %s.", existing.id, self.marker)
        return replacement
