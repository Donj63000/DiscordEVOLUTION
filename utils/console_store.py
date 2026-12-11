"""Lecture des messages individuels utilisés avant la migration vers EventStore."""

import json
import logging

log = logging.getLogger(__name__)
CODEBLOCK = "```event"


def check_history_access(channel):
    guild = getattr(channel, "guild", None)
    if guild is not None and getattr(guild, "me", None) is not None:
        permissions = channel.permissions_for(guild.me)
        if not permissions.view_channel or not permissions.read_message_history:
            raise PermissionError("Lecture de l'historique événementiel refusée dans #console.")


class ConsoleStore:
    def __init__(self, bot):
        self.bot = bot

    async def load_all(self, channel):
        """Parcourir aussi les anciennes fiches épinglées au-delà de l'historique récent."""
        check_history_access(channel)
        records = {}
        async for message in channel.history(limit=None):
            content = message.content or ""
            if (message.author != self.bot.user or getattr(message, "webhook_id", None)
                    or not content.startswith(CODEBLOCK)):
                continue
            body = content[len(CODEBLOCK):].strip()
            if not body.endswith("```"):
                raise ValueError(f"Fiche événement historique illisible : message {message.id}.")
            data = json.loads(body[:-3])
            if not isinstance(data, dict):
                raise ValueError(f"Fiche événement historique invalide : message {message.id}.")
            event_id = int(data["event_id"])
            if not data.get("role_id") and not data.get("event_channel_id"):
                continue
            records.setdefault(event_id, data)
        log.debug("Inventaire des événements individuels : %d fiches", len(records))
        return records
