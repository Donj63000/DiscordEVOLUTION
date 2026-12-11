from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.channel_resolver import resolve_text_channel
from utils.discord_history import fetch_channel_history
from utils.command_policy import ai_service_enabled
from utils.openai_config import build_async_openai_client, resolve_reasoning_effort, resolve_staff_model

try:
    from openai import AsyncOpenAI
except Exception:
    AsyncOpenAI = None

try:
    import dateparser
except Exception:
    dateparser = None

ANNOUNCE_DB_BLOCK = os.getenv("ANNOUNCE_DB_BLOCK", "announce")
ANNONCE_CHANNEL_NAME = os.getenv("ANNONCE_CHANNEL_NAME", "annonces")
CONSOLE_CHANNEL_NAME = os.getenv("CHANNEL_CONSOLE", os.getenv("CONSOLE_CHANNEL_NAME", "console"))
DEFAULT_MENTIONS = os.getenv("ANNONCE_DEFAULT_MENTIONS", "@everyone")
SCHEDULER_INTERVAL = float(os.getenv("ANNONCE_SCHEDULER_INTERVAL", "30"))
VIEW_TIMEOUT = int(os.getenv("ANNONCE_VIEW_TIMEOUT", "900"))
STAFF_ROLE_ENV = os.getenv("IASTAFF_ROLE", "Staff")

log = logging.getLogger("annonce_ai")
JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(?P<body>.+?)```", re.DOTALL | re.IGNORECASE)


def _hex_to_int(color: str) -> int:
    color = (color or "").strip().lstrip("#")
    return int(color, 16) if color else 0x2ECC71


def _is_temperature_error(exc: Exception) -> bool:
    msg = getattr(exc, "message", None) or str(exc)
    lowered = msg.lower()
    if "temperature" not in lowered:
        return False
    return (
        "not supported" in lowered
        or "unsupported parameter" in lowered
        or "unsupported value" in lowered
        or "does not support" in lowered
        or "only the default" in lowered
    )


def _is_inference_config_error(exc: Exception) -> bool:
    msg = getattr(exc, "message", None) or str(exc)
    lowered = msg.lower()
    return "inference_config" in lowered and (
        "unexpected" in lowered
        or "unrecognized" in lowered
        or "unsupported" in lowered
        or "not supported" in lowered
        or "unknown" in lowered
    )


def _is_response_format_error(exc: Exception) -> bool:
    msg = getattr(exc, "message", None) or str(exc)
    lowered = msg.lower()
    if "response_format" not in lowered:
        return False
    return (
        "not supported" in lowered
        or "unsupported" in lowered
        or "unrecognized" in lowered
        or "invalid" in lowered
        or "unknown" in lowered
    )


def _extract_response_text(resp: Any) -> str:
    if not resp:
        return ""
    if isinstance(resp, str):
        return resp.strip()

    direct = getattr(resp, "output_text", None)
    if isinstance(direct, str) and direct.strip():
        return direct.strip()

    output = getattr(resp, "output", None)
    if output is None and isinstance(resp, dict):
        output = resp.get("output")

    pieces = []
    for msg in output or []:
        content_list = getattr(msg, "content", None)
        if content_list is None and isinstance(msg, dict):
            content_list = msg.get("content")
        for content in content_list or []:
            c_type = getattr(content, "type", None)
            if c_type is None and isinstance(content, dict):
                c_type = content.get("type")
            if c_type in ("output_text", "text"):
                candidate = getattr(content, "text", None)
                if candidate is None and isinstance(content, dict):
                    candidate = content.get("text") or content.get("content")
                if isinstance(candidate, str):
                    pieces.append(candidate)
            elif c_type in ("output_json", "json_schema", "json"):
                payload = (
                    getattr(content, "json", None)
                    or getattr(content, "json_schema", None)
                    or getattr(content, "content", None)
                )
                if payload is None and isinstance(content, dict):
                    payload = content.get("json") or content.get("json_schema") or content.get("content")
                if isinstance(payload, (dict, list)):
                    pieces.append(json.dumps(payload))
                elif isinstance(payload, str):
                    pieces.append(payload)

    if not pieces:
        return ""
    return "".join(pieces).strip()


def _coerce_variants_payload(data: Any) -> List[Dict[str, Any]]:
    if isinstance(data, dict):
        if "variants" in data:
            variants = data["variants"]
            if isinstance(variants, dict):
                log.debug("Annonce IA: variants en dictionnaire; conversion en liste.")
                return list(variants.values())
            if isinstance(variants, list):
                return variants
        if "variant" in data:
            variants = data["variant"]
            if isinstance(variants, dict):
                log.debug("Annonce IA: variant en dictionnaire; conversion en liste.")
                return list(variants.values())
            if isinstance(variants, list):
                log.debug("Annonce IA: clé variant détectée.")
                return variants
        for key, value in data.items():
            if isinstance(value, list):
                log.debug("Annonce IA: variants absentes, liste détectée sous '%s'.", key)
                return value
    if isinstance(data, list):
        log.debug("Annonce IA: variants absentes, liste au niveau racine.")
        return data
    raise ValueError("Réponse IA invalide: variants introuvable.")


@dataclass
class Variant:
    style: str
    title: str
    description: str
    footer: Optional[str] = None
    color: str = "#2ECC71"
    image_url: Optional[str] = None
    cta: Optional[str] = None


@dataclass
class AnnounceDraft:
    id: str
    author_id: int
    guild_id: int
    channel_id: Optional[int]
    variants: List[Variant]
    mentions: List[str]
    chosen: int = 0
    raw_input: Dict[str, Any] = None


@dataclass
class ScheduledAnnounce:
    id: str
    guild_id: int
    channel_id: int
    author_id: int
    variant: Variant
    run_at_iso: str
    mentions: List[str]
    status: str = "scheduled"
    console_message_id: Optional[int] = None
    published_message_id: Optional[int] = None
    legacy_unmarked: bool = False

    def run_at(self) -> datetime:
        scheduled = datetime.fromisoformat(self.run_at_iso)
        return scheduled if scheduled.tzinfo else scheduled.replace(tzinfo=timezone.utc)

    def console_content(self) -> str:
        payload = asdict(self)
        payload.pop("console_message_id")
        if not self.legacy_unmarked:
            payload.pop("legacy_unmarked")
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return f"```{ANNOUNCE_DB_BLOCK}\n{raw}\n```"

    def marker(self) -> str:
        return f"Annonce {self.id} · {self.console_message_id}"


class AnnounceAICog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._drafts: Dict[int, AnnounceDraft] = {}
        self._scheduled: Dict[str, ScheduledAnnounce] = {}
        self._publication_lock = asyncio.Lock()
        self._client: Optional[AsyncOpenAI] = build_async_openai_client(AsyncOpenAI)
        self._supports_response_format = True
        self._response_format_mode = "json_schema"
        self._supports_temperature = True
        self._temperature_mode = "inference_config"
        self._model = resolve_staff_model()
        self._staff_role_ids, self._staff_role_names = self._parse_staff_roles(STAFF_ROLE_ENV)
        self._console_refresh_ttl = max(
            float(os.getenv("ANNONCE_CONSOLE_REFRESH_TTL", "300")),
            0.0,
        )
        self._console_history_limit = max(
            int(os.getenv("ANNONCE_CONSOLE_HISTORY_LIMIT", os.getenv("CONSOLE_HISTORY_LIMIT", "200"))),
            0,
        )
        self._console_last_refresh: Dict[int, float] = {}
        self.scheduler_loop.start()

    def cog_unload(self) -> None:
        try:
            self.scheduler_loop.cancel()
        except Exception:
            pass

    def _parse_staff_roles(self, raw: str) -> Tuple[List[int], List[str]]:
        ids: List[int] = []
        names: List[str] = []
        for part in (raw or "").split(","):
            entry = part.strip()
            if not entry:
                continue
            if entry.isdigit():
                ids.append(int(entry))
            else:
                names.append(entry.lower())
        return ids, names

    def _is_staff(self, member: discord.Member) -> bool:
        if member.guild_permissions.administrator:
            return True
        for role in getattr(member, "roles", []):
            if role.id in self._staff_role_ids:
                return True
            if role.name.lower() in self._staff_role_names:
                return True
        return False

    def _find_channel(self, guild: discord.Guild, name: str) -> Optional[discord.TextChannel]:
        return resolve_text_channel(
            guild,
            id_env="ANNONCE_CHANNEL_ID",
            name_env="ANNONCE_CHANNEL_NAME",
            default_name=name or ANNONCE_CHANNEL_NAME,
        )

    async def _console_channel(self, guild: discord.Guild) -> Optional[discord.TextChannel]:
        return resolve_text_channel(
            guild,
            id_env="CHANNEL_CONSOLE_ID",
            name_env="CHANNEL_CONSOLE",
            default_name=CONSOLE_CHANNEL_NAME,
        )

    def _system_prompt(self) -> str:
        return (
            "Tu aides le staff de la guilde 'Évolution' (Dofus Retro) à publier des annonces. "
            "Rends le message clair, motivant, conforme au règlement et concis. "
            "Interdits: majuscules abusives, spam d'emojis, promesses vagues. "
            "Ajoute un titre fort, un corps structuré, optionnellement un CTA clair. "
            "N'invente pas de dates. Toute date doit venir de l'utilisateur. "
            "N'insère pas de mentions (@everyone/@here/@role)."
        )

    def _json_schema(self) -> Dict[str, Any]:
        return {
            "name": "AnnouncementVariants",
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "variants": {
                        "type": "array",
                        "minItems": 3,
                        "maxItems": 3,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "style": {"type": "string"},
                                "title": {"type": "string"},
                                "description": {"type": "string"},
                                "footer": {"type": "string"},
                                "color": {"type": "string", "pattern": "^#?[0-9a-fA-F]{6}$"},
                                "image_url": {"type": "string"},
                                "cta": {"type": "string"},
                            },
                            "required": ["style", "title", "description"],
                        },
                    }
                },
                "required": ["variants"],
            },
            "strict": True,
        }

    def _extract_json_payload(self, text: str) -> Optional[str]:
        """Extract a JSON payload from a model response.

        The model may wrap JSON inside markdown code fences or append extra text.
        This helper returns the first JSON object or array found.
        """
        raw = (text or "").strip()
        if not raw:
            return None
        match = JSON_BLOCK_RE.search(raw)
        if match:
            raw = (match.group("body") or "").strip()
            if not raw:
                return None

        decoder = json.JSONDecoder()
        for found in re.finditer(r"[\{\[]", raw):
            candidate = raw[found.start():].lstrip()
            try:
                _, end = decoder.raw_decode(candidate)
                return candidate[:end].strip()
            except json.JSONDecodeError:
                continue

        def _balanced_chunk(candidate: str) -> Optional[str]:
            if not candidate:
                return None
            first = candidate[0]
            if first not in "{[":
                return None
            close = "}" if first == "{" else "]"
            depth = 0
            in_str = False
            escape = False
            for idx, ch in enumerate(candidate):
                if in_str:
                    if escape:
                        escape = False
                        continue
                    if ch == "\\":
                        escape = True
                        continue
                    if ch == '"':
                        in_str = False
                    continue
                if ch == '"':
                    in_str = True
                    continue
                if ch == first:
                    depth += 1
                elif ch == close:
                    depth -= 1
                    if depth == 0:
                        return candidate[: idx + 1]
            return None

        for found in re.finditer(r"[\{\[]", raw):
            chunk = _balanced_chunk(raw[found.start():].lstrip())
            if chunk:
                return chunk.strip()
        return None

    def _parse_variants_payload(self, text: str) -> Any:
        def _try_load(candidate: str) -> Optional[Any]:
            if not candidate:
                return None
            try:
                data = json.loads(candidate)
            except json.JSONDecodeError:
                return None
            return data if isinstance(data, (dict, list)) else None

        raw = (text or "").strip()
        data = _try_load(raw)
        if data is not None:
            return data

        log.debug("Annonce IA JSON brut invalide, tentative d'extraction.")

        payload = self._extract_json_payload(raw)
        data = _try_load(payload or "")
        if data is not None:
            return data

        for candidate in (payload, raw):
            if not candidate:
                continue
            fixed = re.sub(r",\s*([}\]])", r"\1", candidate)
            data = _try_load(fixed)
            if data is not None:
                return data

        snippet = raw
        if len(snippet) > 800:
            snippet = snippet[:800] + "..."
        log.warning("Annonce IA: JSON parsing failed. response_snippet=%s", snippet)
        raise RuntimeError(
            "Réponse IA invalide: JSON illisible. "
            "(Réponse probablement tronquée ou non conforme; augmente "
            "ANNONCE_AI_MAX_OUTPUT_TOKENS / IASTAFF_MAX_OUTPUT_TOKENS.)"
        )

    async def _ask_openai(self, fields: Dict[str, str]) -> List[Variant]:
        if not self._client:
            raise RuntimeError("OPENAI_API_KEY manquant ou librairie openai indisponible.")

        input_text = (
            "Contexte guilde: Evolution (Dofus Retro).\n"
            f"Objectif annoncé: {fields.get('objectif')}\n"
            f"Cible: {fields.get('cible')}\n"
            f"Ton souhaité: {fields.get('ton')}\n"
            "Message brut fourni par le staff:\n"
            f"{fields.get('brut')}\n\n"
            "Contraintes:\n"
            "- 3 variantes: Bref, Standard, RP léger (thème Dofus).\n"
            "- Retourne STRICTEMENT le JSON demandé.\n\n"
            "Format attendu (JSON):\n"
            "{\n"
            "  \"variants\": [\n"
            "    {\"style\": \"Bref\", \"title\": \"...\", \"description\": \"...\"},\n"
            "    {\"style\": \"Standard\", \"title\": \"...\", \"description\": \"...\"},\n"
            "    {\"style\": \"RP leger\", \"title\": \"...\", \"description\": \"...\"}\n"
            "  ]\n"
            "}\n"
            "Ne retourne rien d'autre (pas de markdown, pas d'explications)."
        )
        temperature_value = float(os.getenv("IASTAFF_TEMPERATURE", "0.4"))
        max_tokens = int(
            os.getenv("ANNONCE_AI_MAX_OUTPUT_TOKENS", os.getenv("IASTAFF_MAX_OUTPUT_TOKENS", "1800"))
        )
        request_kwargs: Dict[str, Any] = {
            "model": self._model,
            "instructions": self._system_prompt(),
            "input": input_text,
            "max_output_tokens": max_tokens,
        }
        reasoning = resolve_reasoning_effort(request_kwargs["model"])
        if reasoning:
            request_kwargs["reasoning"] = reasoning
        if self._supports_temperature:
            if self._temperature_mode == "inference_config":
                request_kwargs["inference_config"] = {"temperature": temperature_value}
            elif self._temperature_mode == "legacy":
                request_kwargs["temperature"] = temperature_value
        if self._supports_response_format:
            if self._response_format_mode == "json_schema":
                request_kwargs["response_format"] = {
                    "type": "json_schema",
                    "json_schema": self._json_schema(),
                }
            elif self._response_format_mode == "json_object":
                request_kwargs["response_format"] = {"type": "json_object"}

        while True:
            try:
                log.debug("OpenAI annonce request: model=%s", request_kwargs.get("model"))
                resp = await self._client.responses.create(**request_kwargs)
                break
            except TypeError as exc:
                handled = False
                if (
                    self._supports_temperature
                    and self._temperature_mode == "inference_config"
                    and _is_inference_config_error(exc)
                ):
                    self._temperature_mode = "legacy"
                    request_kwargs.pop("inference_config", None)
                    request_kwargs["temperature"] = temperature_value
                    handled = True
                elif self._supports_response_format and "response_format" in str(exc):
                    if self._response_format_mode == "json_schema":
                        self._response_format_mode = "json_object"
                        request_kwargs["response_format"] = {"type": "json_object"}
                    else:
                        self._supports_response_format = False
                        request_kwargs.pop("response_format", None)
                    handled = True
                if handled:
                    continue
                raise
            except Exception as exc:
                handled = False
                if (
                    self._supports_temperature
                    and self._temperature_mode == "inference_config"
                    and _is_inference_config_error(exc)
                ):
                    self._temperature_mode = "legacy"
                    request_kwargs.pop("inference_config", None)
                    request_kwargs["temperature"] = temperature_value
                    handled = True
                elif self._supports_temperature and _is_temperature_error(exc):
                    self._supports_temperature = False
                    self._temperature_mode = "disabled"
                    request_kwargs.pop("temperature", None)
                    request_kwargs.pop("inference_config", None)
                    handled = True
                elif self._supports_response_format and _is_response_format_error(exc):
                    if self._response_format_mode == "json_schema":
                        self._response_format_mode = "json_object"
                        request_kwargs["response_format"] = {"type": "json_object"}
                    else:
                        self._supports_response_format = False
                        request_kwargs.pop("response_format", None)
                    handled = True
                if handled:
                    continue
                raise

        text = _extract_response_text(resp)
        if not text:
            output = getattr(resp, "output", None)
            count = None
            if output is not None:
                try:
                    count = len(output)
                except TypeError:
                    count = None
            log.debug("OpenAI annonce: empty response output_count=%s", count)
            raise RuntimeError("Réponse OpenAI vide.")

        data = self._parse_variants_payload(text)

        variants_payload = _coerce_variants_payload(data)
        if not variants_payload:
            raise ValueError("Réponse IA invalide: aucune variante retournée.")
        if not all(isinstance(item, dict) for item in variants_payload):
            raise ValueError("Réponse IA invalide: variantes mal formées.")

        variants = []
        for item in variants_payload:
            variants.append(
                Variant(
                    style=item.get("style", ""),
                    title=item.get("title", ""),
                    description=item.get("description", ""),
                    footer=item.get("footer"),
                    color=item.get("color", "#2ECC71"),
                    image_url=item.get("image_url"),
                    cta=item.get("cta"),
                )
            )
        return variants

    def _variant_to_embed(self, variant: Variant) -> discord.Embed:
        embed = discord.Embed(
            title=variant.title[:256],
            description=variant.description[:4096],
            color=_hex_to_int(variant.color),
        )
        if variant.footer:
            embed.set_footer(text=variant.footer[:2048])
        if variant.image_url:
            embed.set_image(url=variant.image_url)
        if variant.cta:
            embed.add_field(name="Appel à l'action", value=variant.cta[:1024], inline=False)
        return embed

    def _parse_mentions(self, raw: str, guild: discord.Guild) -> List[str]:
        tokens: List[str] = []
        seen = set()
        for part in re.split(r"[\s,]+", raw or ""):
            item = part.strip()
            if not item:
                continue
            lowered = item.lower()
            if lowered in ("@everyone", "everyone"):
                if "@everyone" not in seen:
                    tokens.append("@everyone")
                    seen.add("@everyone")
                continue
            if lowered in ("@here", "here"):
                if "@here" not in seen:
                    tokens.append("@here")
                    seen.add("@here")
                continue
            if item.startswith("<@&") and item.endswith(">"):
                if item not in seen:
                    tokens.append(item)
                    seen.add(item)
                continue
            role_name = item.lstrip("@")
            if role_name:
                role = discord.utils.find(lambda r: r.name.lower() == role_name.lower(), guild.roles)
                if role:
                    mention = f"<@&{role.id}>"
                    if mention not in seen:
                        tokens.append(mention)
                        seen.add(mention)
        return tokens

    def _build_mentions_payload(
        self, guild: discord.Guild, tokens: List[str]
    ) -> Tuple[Optional[str], discord.AllowedMentions]:
        content = " ".join(tokens) if tokens else None
        allow_everyone = any(token in ("@everyone", "@here") for token in tokens)
        role_ids = []
        for token in tokens:
            if token.startswith("<@&") and token.endswith(">"):
                try:
                    role_id = int(token[3:-1])
                except ValueError:
                    continue
                role = guild.get_role(role_id)
                if role:
                    role_ids.append(role)
        allowed_mentions = discord.AllowedMentions(everyone=allow_everyone, roles=role_ids, users=False)
        return content, allowed_mentions

    async def _moderate(self, text: str) -> Optional[str]:
        if not ai_service_enabled("openai") or not self._client or os.getenv("ANNONCE_SAFETY", "1") == "0":
            return None
        try:
            log.debug("Moderation request")
            mod = await self._client.moderations.create(model="omni-moderation-latest", input=text)
            flagged = False
            if hasattr(mod, "results") and mod.results:
                flagged = bool(getattr(mod.results[0], "flagged", False))
            elif hasattr(mod, "output") and mod.output:
                flagged = bool(getattr(mod.output[0], "flagged", False))
            if flagged:
                return "Le message semble contrevenir aux règles de modération."
        except Exception:
            return None
        return None

    async def _save_to_console(self, guild: discord.Guild, sched: ScheduledAnnounce) -> bool:
        chan = await self._console_channel(guild)
        if not chan:
            return False
        msg = await chan.send(sched.console_content())
        sched.console_message_id = msg.id
        log.debug("Annonce programmée sauvegardée: %s", sched.id)
        return True

    async def _fetch_console_history(
        self, channel: discord.TextChannel, limit: int
    ) -> List[discord.Message]:
        return await fetch_channel_history(
            channel,
            limit=limit,
            reason="annonce.console",
        )

    async def _load_all_from_console(self, guild: discord.Guild) -> None:
        chan = await self._console_channel(guild)
        if not chan:
            return
        now = time.monotonic()
        last = self._console_last_refresh.get(guild.id, 0.0)
        if self._console_refresh_ttl and (now - last) < self._console_refresh_ttl:
            log.debug(
                "Annonce IA: console refresh skipped for guild %s (cooldown %.1fs).",
                guild.id,
                self._console_refresh_ttl,
            )
            return
        self._console_last_refresh[guild.id] = now
        pattern = re.compile(rf"^```{re.escape(ANNOUNCE_DB_BLOCK)}\n(?P<body>.+?)\n```$", re.S)
        limit = self._console_history_limit or 200
        messages = await self._fetch_console_history(chan, limit=limit)
        for message in messages:
            if message.author != self.bot.user:
                continue
            match = pattern.match(message.content or "")
            if not match:
                continue
            try:
                data = json.loads(match.group("body"))
            except Exception:
                continue
            sid = data.get("id")
            if not sid:
                continue
            if sid in self._scheduled and getattr(self._scheduled[sid], "console_message_id", None) == message.id:
                await self._adopt_legacy(guild, self._scheduled[sid])
                continue
            variant_data = data.get("variant") or {}
            variant = Variant(
                style=variant_data.get("style", ""),
                title=variant_data.get("title", ""),
                description=variant_data.get("description", ""),
                footer=variant_data.get("footer"),
                color=variant_data.get("color", "#2ECC71"),
                image_url=variant_data.get("image_url"),
                cta=variant_data.get("cta"),
            )
            scheduled = ScheduledAnnounce(
                id=sid,
                guild_id=int(data.get("guild_id")),
                channel_id=int(data.get("channel_id")),
                author_id=int(data.get("author_id")),
                variant=variant,
                run_at_iso=data.get("run_at_iso"),
                mentions=data.get("mentions") or [],
                status=data.get("status", "scheduled"),
                console_message_id=message.id,
                published_message_id=data.get("published_message_id"),
                legacy_unmarked=data.get("legacy_unmarked") is True,
            )
            if scheduled.status == "scheduled" and "published_message_id" not in data:
                try:
                    future = scheduled.run_at() > datetime.now(timezone.utc)
                except (TypeError, ValueError):
                    future = False
                scheduled.status = "legacy_future" if future else "legacy_due"
            self._scheduled[scheduled.id] = scheduled
            await self._adopt_legacy(guild, scheduled)

    async def _adopt_legacy(self, guild, sched):
        if sched.status not in {"legacy_due", "legacy_future"}:
            return
        async with self._publication_lock:
            if sched.status in {"legacy_due", "legacy_future"}:
                target = "needs_review" if sched.status == "legacy_due" else "scheduled"
                await self._transition(guild, sched, {"scheduled"}, target, importing=True)

    async def _transition(self, guild, sched, expected, target, published_id=None, *, importing=False) -> bool:
        """Je valide l'état durable avant de permettre l'envoi ou de confirmer son résultat."""
        check_leadership = getattr(self.bot, "ensure_build_leadership", None)
        if check_leadership is not None:
            try:
                await check_leadership()
            except Exception:
                log.debug("Transition annonce suspendue, verrou indisponible id=%s", sched.id, exc_info=True)
                return False
        console = await self._console_channel(guild)
        if not console or not sched.console_message_id:
            return False
        try:
            msg = await console.fetch_message(sched.console_message_id)
            prefix = f"```{ANNOUNCE_DB_BLOCK}\n"
            if msg.author != self.bot.user or not msg.content.startswith(prefix) or not msg.content.endswith("\n```"):
                return False
            persisted = json.loads(msg.content[len(prefix):-4])
            if (persisted.get("id"), persisted.get("guild_id"), persisted.get("channel_id")) != (
                sched.id, sched.guild_id, sched.channel_id,
            ):
                return False
            state = persisted.get("status", "scheduled")
            legacy = state == "scheduled" and "published_message_id" not in persisted
            if state not in expected or importing and not legacy:
                sched.status = state
                sched.published_message_id = persisted.get("published_message_id")
                sched.legacy_unmarked = persisted.get("legacy_unmarked") is True
                return False
            if legacy and not importing:
                log.debug("Annonce ancienne en attente d’adoption id=%s", sched.id)
                return False
            unmarked = persisted.get("legacy_unmarked") is True or importing and target == "needs_review"
            candidate = replace(sched, status=target, published_message_id=published_id, legacy_unmarked=unmarked)
            content = candidate.console_content()
            await msg.edit(content=content)
            saved = await console.fetch_message(msg.id)
            if saved.content != content or saved.author != self.bot.user:
                return False
        except (discord.HTTPException, OSError, ValueError, TypeError):
            log.debug("Transition annonce non confirmée guild=%s id=%s cible=%s", guild.id, sched.id,
                      target, exc_info=True)
            return False
        sched.status, sched.published_message_id = target, published_id
        sched.legacy_unmarked = unmarked
        return True

    def _matches_publication(self, message, sched) -> bool:
        return (message.author == self.bot.user and
                any((embed.footer.text or "").split("\n")[-1] == sched.marker()
                    for embed in message.embeds))

    def _matches_legacy_publication(self, message, sched) -> bool:
        """Le Staff peut identifier l’ancien envoi par son salon, son auteur et le contenu du brouillon."""
        if (not sched.legacy_unmarked or sched.status != "needs_review" or message.author != self.bot.user
                or message.id <= sched.console_message_id or len(message.embeds) != 1
                or message.content != " ".join(sched.mentions)):
            return False
        try:
            if message.created_at < sched.run_at():
                return False
        except (TypeError, ValueError):
            return False
        actual = message.embeds[0]
        expected = self._variant_to_embed(sched.variant)
        return (actual.title, actual.description, actual.colour, actual.footer.text, actual.image.url, actual.fields) == (
            expected.title, expected.description, expected.colour, expected.footer.text, expected.image.url, expected.fields,
        )

    async def _reconcile(self, guild, channel, sched):
        matches = []
        try:
            async with asyncio.timeout(15):
                async for message in channel.history(limit=None, after=discord.Object(id=sched.console_message_id)):
                    if self._matches_publication(message, sched):
                        matches.append(message.id)
                        if len(matches) > 1:
                            break
        except (discord.HTTPException, OSError):
            log.debug("Historique de publication indisponible id=%s", sched.id, exc_info=True)
            matches = []
        if len(matches) == 1:
            return await self._transition(guild, sched, {"publishing", "needs_review"}, "published", matches[0])
        if sched.status == "publishing":
            await self._transition(guild, sched, {"publishing"}, "needs_review")
        return False

    async def _publish(self, sched: ScheduledAnnounce) -> bool:
        async with self._publication_lock:
            return await self._publish_locked(sched)

    async def _publish_locked(self, sched: ScheduledAnnounce) -> bool:
        guild = self.bot.get_guild(sched.guild_id)
        if not guild:
            return False
        channel = guild.get_channel(sched.channel_id)
        if not isinstance(channel, discord.TextChannel):
            return False
        if sched.status == "publishing":
            return await self._reconcile(guild, channel, sched)
        if sched.status != "scheduled":
            return False

        variant = sched.variant
        blocked = await self._moderate(f"{variant.title}\n{variant.description}\n{variant.cta or ''}")
        if blocked:
            console = await self._console_channel(guild)
            if console:
                await console.send(f"❌ Blocage modération pour annonce `{sched.id}`: {blocked}")
            return False

        content, allowed_mentions = self._build_mentions_payload(guild, sched.mentions)
        embed = self._variant_to_embed(variant)
        marker = sched.marker()
        footer = (embed.footer.text or "")[:2047 - len(marker)]
        embed.set_footer(text=(f"{footer}\n" if footer else "") + marker)
        if not await self._transition(guild, sched, {"scheduled"}, "publishing"):
            return False
        try:
            posted = await channel.send(content=content, embed=embed, allowed_mentions=allowed_mentions)
            log.debug("Annonce publiée: %s", sched.id)
        except (discord.HTTPException, OSError):
            return await self._reconcile(guild, channel, sched)
        return await self._transition(guild, sched, {"publishing"}, "published", posted.id)

    async def _send_preview(self, interaction: discord.Interaction, draft: AnnounceDraft) -> None:
        variant = draft.variants[draft.chosen]
        embed = self._variant_to_embed(variant)
        content, _ = self._build_mentions_payload(interaction.guild, draft.mentions)
        mention_text = content or "(aucune mention)"
        view = self._PreviewView(self, interaction.user.id)
        await interaction.followup.send(
            f"✅ **Brouillon `{draft.id}` prêt.**\n"
            f"• Variante: **{variant.style}**\n"
            f"• Mentions: {mention_text}\n"
            "Tu peux **Publier**, **Programmer**, **Régénérer**, ou **Ajuster**.",
            embed=embed,
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    class _StartView(discord.ui.View):
        def __init__(self, parent: "AnnounceAICog", author_id: int):
            super().__init__(timeout=VIEW_TIMEOUT)
            self.parent = parent
            self.author_id = author_id
            self.message: Optional[discord.Message] = None

        async def on_timeout(self) -> None:
            if self.message:
                try:
                    await self.message.delete()
                except Exception:
                    pass

        @discord.ui.button(label="Ouvrir le formulaire", style=discord.ButtonStyle.primary)
        async def open_form(self, interaction: discord.Interaction, _):
            if interaction.user.id != self.author_id:
                await interaction.response.send_message("❌ Réservé à l'auteur de la commande.", ephemeral=True)
                return
            if not isinstance(interaction.user, discord.Member) or not self.parent._is_staff(interaction.user):
                await interaction.response.send_message("❌ Réservé au staff.", ephemeral=True)
                return
            if interaction.guild is None:
                await interaction.response.send_message(
                    "❌ Action disponible uniquement sur le serveur.",
                    ephemeral=True,
                )
                return
            channel = self.parent._find_channel(interaction.guild, ANNONCE_CHANNEL_NAME)
            try:
                await interaction.response.send_modal(self.parent._AnnounceModal(self.parent, channel))
            except discord.HTTPException as exc:
                log.exception("Impossible d'ouvrir le modal annonce: %s", exc)
                if interaction.response.is_done():
                    await interaction.followup.send(
                        "❌ Impossible d'ouvrir le formulaire (erreur Discord).",
                        ephemeral=True,
                    )
                else:
                    await interaction.response.send_message(
                        "❌ Impossible d'ouvrir le formulaire (erreur Discord).",
                        ephemeral=True,
                    )

    class _AnnounceModal(discord.ui.Modal, title="✍️ Rédiger une annonce"):
        def __init__(
            self,
            parent: "AnnounceAICog",
            channel: Optional[discord.TextChannel],
            defaults: Optional[Dict[str, str]] = None,
        ):
            super().__init__(timeout=300)
            self.parent = parent
            self.pref_channel = channel
            defaults = defaults or {}

            self.obj = discord.ui.TextInput(
                label="Objectif (obligatoire)",
                style=discord.TextStyle.short,
                max_length=120,
                default=defaults.get("objectif"),
                placeholder="Ex: recruter pour Donjon Bouftou",
            )
            self.cible = discord.ui.TextInput(
                label="Cible (optionnel)",
                style=discord.TextStyle.short,
                required=False,
                max_length=80,
                default=defaults.get("cible"),
                placeholder="Ex: guilde, recrues, team donjon",
            )
            self.ton = discord.ui.TextInput(
                label="Ton (optionnel)",
                style=discord.TextStyle.short,
                required=False,
                max_length=60,
                default=defaults.get("ton") or "clair, motivant",
                placeholder="Ex: clair, motivant, RP leger",
            )
            self.mentions = discord.ui.TextInput(
                label="Mentions (optionnel)",
                style=discord.TextStyle.short,
                required=False,
                max_length=120,
                default=defaults.get("mentions") or DEFAULT_MENTIONS,
                placeholder="Ex: @everyone, @here, @Role",
            )
            self.brut = discord.ui.TextInput(
                label="Message brut",
                style=discord.TextStyle.paragraph,
                max_length=2000,
                default=defaults.get("brut"),
                placeholder="Colle le texte brut ou les infos cles",
            )

            for comp in (self.obj, self.cible, self.ton, self.mentions, self.brut):
                self.add_item(comp)

        async def on_submit(self, interaction: discord.Interaction) -> None:
            if not isinstance(interaction.user, discord.Member) or not self.parent._is_staff(interaction.user):
                await interaction.response.send_message("❌ Réservé au staff.", ephemeral=True)
                return
            fields = {
                "objectif": str(self.obj.value).strip(),
                "cible": str(self.cible.value).strip() or "guilde",
                "ton": str(self.ton.value).strip() or "clair, motivant",
                "brut": str(self.brut.value).strip(),
                "mentions": str(self.mentions.value).strip(),
            }
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                variants = await self.parent._ask_openai(fields)
            except Exception as exc:
                await interaction.followup.send(f"❌ Erreur IA: {exc}", ephemeral=True)
                return

            mentions = self.parent._parse_mentions(fields.get("mentions") or "", interaction.guild)
            draft = AnnounceDraft(
                id=str(uuid.uuid4())[:8],
                author_id=interaction.user.id,
                guild_id=interaction.guild_id,
                channel_id=self.pref_channel.id if self.pref_channel else None,
                variants=variants,
                mentions=mentions,
                chosen=0,
                raw_input=fields,
            )
            self.parent._drafts[interaction.user.id] = draft
            await self.parent._send_preview(interaction, draft)

    class _PreviewView(discord.ui.View):
        def __init__(self, parent: "AnnounceAICog", user_id: int):
            super().__init__(timeout=VIEW_TIMEOUT)
            self.parent = parent
            self.user_id = user_id

        async def interaction_check(self, interaction: discord.Interaction) -> bool:
            return interaction.user.id == self.user_id

        async def _edit_preview(self, interaction: discord.Interaction, draft: AnnounceDraft) -> None:
            variant = draft.variants[draft.chosen]
            embed = self.parent._variant_to_embed(variant)
            content, _ = self.parent._build_mentions_payload(interaction.guild, draft.mentions)
            mention_text = content or "(aucune mention)"
            await interaction.response.edit_message(
                content=f"Variante: **{variant.style}** | Mentions: {mention_text}",
                embed=embed,
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        @discord.ui.button(label="◀️ Variante", style=discord.ButtonStyle.secondary)
        async def prev_var(self, interaction: discord.Interaction, _):
            draft = self.parent._drafts.get(self.user_id)
            if not draft:
                await interaction.response.send_message("Brouillon introuvable.", ephemeral=True)
                return
            draft.chosen = (draft.chosen - 1) % len(draft.variants)
            await self._edit_preview(interaction, draft)

        @discord.ui.button(label="Variante ▶️", style=discord.ButtonStyle.secondary)
        async def next_var(self, interaction: discord.Interaction, _):
            draft = self.parent._drafts.get(self.user_id)
            if not draft:
                await interaction.response.send_message("Brouillon introuvable.", ephemeral=True)
                return
            draft.chosen = (draft.chosen + 1) % len(draft.variants)
            await self._edit_preview(interaction, draft)

        @discord.ui.button(label="🔁 Régénérer", style=discord.ButtonStyle.secondary)
        async def regenerate(self, interaction: discord.Interaction, _):
            draft = self.parent._drafts.get(self.user_id)
            if not draft:
                await interaction.response.send_message("Brouillon introuvable.", ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                variants = await self.parent._ask_openai(draft.raw_input)
            except Exception as exc:
                await interaction.followup.send(f"❌ Erreur IA: {exc}", ephemeral=True)
                return
            draft.variants = variants
            draft.chosen = 0
            await self.parent._send_preview(interaction, draft)

        @discord.ui.button(label="✏️ Ajuster", style=discord.ButtonStyle.secondary)
        async def adjust(self, interaction: discord.Interaction, _):
            draft = self.parent._drafts.get(self.user_id)
            if not draft:
                await interaction.response.send_message("Brouillon introuvable.", ephemeral=True)
                return
            defaults = dict(draft.raw_input)
            defaults["mentions"] = " ".join(draft.mentions)
            await interaction.response.send_modal(
                self.parent._AnnounceModal(self.parent, None, defaults=defaults)
            )

        @discord.ui.button(label="📣 Publier", style=discord.ButtonStyle.success)
        async def publish(self, interaction: discord.Interaction, _):
            draft = self.parent._drafts.get(self.user_id)
            if not draft:
                await interaction.response.send_message("Brouillon introuvable.", ephemeral=True)
                return
            variant = draft.variants[draft.chosen]
            channel = self.parent._find_channel(interaction.guild, ANNONCE_CHANNEL_NAME)
            if draft.channel_id:
                ch = interaction.guild.get_channel(draft.channel_id)
                if isinstance(ch, discord.TextChannel):
                    channel = ch
            if not channel:
                await interaction.response.send_message(
                    f"❌ Salon d'annonces #{ANNONCE_CHANNEL_NAME} introuvable.",
                    ephemeral=True,
                )
                return
            blocked = await self.parent._moderate(
                f"{variant.title}\n{variant.description}\n{variant.cta or ''}"
            )
            if blocked:
                await interaction.response.send_message(f"⚠️ {blocked}", ephemeral=True)
                return
            content, allowed_mentions = self.parent._build_mentions_payload(interaction.guild, draft.mentions)
            embed = self.parent._variant_to_embed(variant)
            await channel.send(content=content, embed=embed, allowed_mentions=allowed_mentions)
            await interaction.response.edit_message(content="✅ Annonce publiée.", embed=None, view=None)

        @discord.ui.button(label="⏱️ Programmer", style=discord.ButtonStyle.primary)
        async def schedule(self, interaction: discord.Interaction, _):
            draft = self.parent._drafts.get(self.user_id)
            if not draft:
                await interaction.response.send_message("Brouillon introuvable.", ephemeral=True)
                return
            if interaction.guild is None:
                await interaction.response.send_message(
                    "❌ Action disponible uniquement sur le serveur.",
                    ephemeral=True,
                )
                return
            try:
                await interaction.response.send_modal(self.parent._ScheduleModal(self.parent, self.user_id))
            except discord.HTTPException as exc:
                log.exception("Impossible d'ouvrir le modal planning: %s", exc)
                if interaction.response.is_done():
                    await interaction.followup.send(
                        "❌ Impossible d'ouvrir le formulaire (erreur Discord).",
                        ephemeral=True,
                    )
                else:
                    await interaction.response.send_message(
                        "❌ Impossible d'ouvrir le formulaire (erreur Discord).",
                        ephemeral=True,
                    )

        @discord.ui.button(label="🗑️ Annuler", style=discord.ButtonStyle.danger)
        async def cancel(self, interaction: discord.Interaction, _):
            self.parent._drafts.pop(self.user_id, None)
            await interaction.response.edit_message(content="Brouillon annulé.", embed=None, view=None)

    class _ScheduleModal(discord.ui.Modal, title="⏱️ Programmer l'annonce"):
        def __init__(self, parent: "AnnounceAICog", user_id: int):
            super().__init__(timeout=300)
            self.parent = parent
            self.user_id = user_id
            self.when = discord.ui.TextInput(
                label="Quand ?",
                style=discord.TextStyle.short,
                placeholder="Ex: demain 20:30 ou 27/09 21h",
                required=True,
                max_length=64,
            )
            self.channel = discord.ui.TextInput(
                label="Salon (optionnel)",
                style=discord.TextStyle.short,
                required=False,
                max_length=64,
                placeholder=f"Ex: #{ANNONCE_CHANNEL_NAME}",
            )
            self.add_item(self.when)
            self.add_item(self.channel)

        async def on_submit(self, interaction: discord.Interaction) -> None:
            draft = self.parent._drafts.get(self.user_id)
            if not draft:
                await interaction.response.send_message("Brouillon expiré.", ephemeral=True)
                return
            if dateparser is None:
                await interaction.response.send_message(
                    "Le parsing de date n'est pas disponible. Installe `dateparser`.",
                    ephemeral=True,
                )
                return
            dt = dateparser.parse(str(self.when.value), settings={"RETURN_AS_TIMEZONE_AWARE": True})
            if not dt:
                await interaction.response.send_message("⛔ Date/heure invalide.", ephemeral=True)
                return
            channel_name = str(self.channel.value).strip()
            channel = None
            if channel_name:
                channel = resolve_text_channel(interaction.guild, default_name=channel_name)
            if not channel:
                channel = self.parent._find_channel(interaction.guild, ANNONCE_CHANNEL_NAME)
            if not channel:
                await interaction.response.send_message(
                    f"❌ Salon #{ANNONCE_CHANNEL_NAME} introuvable.",
                    ephemeral=True,
                )
                return

            variant = draft.variants[draft.chosen]
            sched = ScheduledAnnounce(
                id=str(uuid.uuid4())[:8],
                guild_id=interaction.guild_id,
                channel_id=channel.id,
                author_id=interaction.user.id,
                variant=variant,
                run_at_iso=dt.astimezone().isoformat(),
                mentions=draft.mentions,
                status="scheduled",
            )
            ok = await self.parent._save_to_console(interaction.guild, sched)
            if not ok:
                await interaction.response.send_message(
                    "⚠️ Sauvegarde dans #console impossible. La programmation n'a pas été confirmée.",
                    ephemeral=True,
                )
                return
            self.parent._scheduled[sched.id] = sched
            await interaction.response.edit_message(
                content=(
                    f"✅ Annonce programmée pour **{dt.astimezone().strftime('%d/%m %H:%M')}** "
                    f"dans <#{channel.id}> (id `{sched.id}`)."
                ),
                view=None,
            )

    @commands.command(name="annonce", help="Lance le formulaire d'annonce IA.")
    async def annonce_prefix(self, ctx: commands.Context) -> None:
        if not isinstance(ctx.author, discord.Member) or not self._is_staff(ctx.author):
            await ctx.reply("❌ Commande réservée au staff.", mention_author=False)
            return
        view = self._StartView(self, ctx.author.id)
        message = await ctx.send("Clique pour ouvrir le formulaire d'annonce.", view=view)
        view.message = message

    @app_commands.command(name="annonce", description="Staff : rédiger une annonce avec l'IA.")
    @app_commands.guild_only()
    @app_commands.allowed_installs(guilds=True, users=False)
    async def annonce_slash(self, interaction: discord.Interaction) -> None:
        if not isinstance(interaction.user, discord.Member) or not self._is_staff(interaction.user):
            await interaction.response.send_message("❌ Commande réservée au staff.", ephemeral=True)
            return
        channel = self._find_channel(interaction.guild, ANNONCE_CHANNEL_NAME)
        await interaction.response.send_modal(self._AnnounceModal(self, channel))

    @commands.command(name="annonce-model", help="Change le modèle IA pour l'annonce.")
    async def annonce_model(self, ctx: commands.Context, *, model: Optional[str] = None) -> None:
        if not isinstance(ctx.author, discord.Member) or not self._is_staff(ctx.author):
            await ctx.reply("❌ Commande réservée au staff.", mention_author=False)
            return
        if not model:
            await ctx.reply(f"Modèle actuel: `{self._model}`", mention_author=False)
            return
        self._model = model.strip()
        await ctx.reply(f"Modèle annonce mis à jour: `{self._model}`", mention_author=False)

    @commands.command(name="annonce-list", help="Liste les annonces programmées.")
    async def annonce_list(self, ctx: commands.Context) -> None:
        if not isinstance(ctx.author, discord.Member) or not self._is_staff(ctx.author):
            await ctx.reply("❌ Commande réservée au staff.", mention_author=False)
            return
        rows = []
        for sched in self._scheduled.values():
            if sched.guild_id != ctx.guild.id:
                continue
            if sched.status not in {"scheduled", "publishing", "needs_review", "legacy_due", "legacy_future"}:
                continue
            try:
                dt = datetime.fromisoformat(sched.run_at_iso)
            except Exception:
                dt = None
            when = dt.astimezone().strftime("%d/%m %H:%M") if dt else "inconnu"
            status = (" • à vérifier : utilise annonce-verifier avec l'identifiant du message, "
                      "ou annonce-cancel après contrôle du salon" if sched.status != "scheduled" else "")
            if sched.status in {"legacy_due", "legacy_future"}:
                status = " • reprise ancienne en attente d’écriture dans #console ; envoi suspendu"
            rows.append(f"`{sched.id}` • {when} • <#{sched.channel_id}>{status}")
        if not rows:
            await ctx.reply("Aucune annonce programmée.", mention_author=False)
            return
        content = "\n".join(rows)
        if len(content) > 1900:
            content = content[:1900] + "…"
        await ctx.reply(content, mention_author=False)

    @commands.command(name="annonce-cancel", help="Annule une annonce programmée.")
    async def annonce_cancel(self, ctx: commands.Context, announce_id: str) -> bool:
        if not isinstance(ctx.author, discord.Member) or not self._is_staff(ctx.author):
            await ctx.reply("❌ Commande réservée au staff.", mention_author=False)
            return False
        sched = self._scheduled.get(announce_id)
        if not sched or sched.guild_id != ctx.guild.id:
            await ctx.reply("ID d'annonce introuvable.", mention_author=False)
            return False
        async with self._publication_lock:
            if sched.status == "publishing":
                await ctx.reply("Publication en cours de vérification. Consulte la liste des annonces.", mention_author=False)
                return False
            reviewed = sched.status == "needs_review"
            assisted = (getattr(ctx, "slash_values", {}).get("_evo_cancel_scheduled_only")
                        or getattr(getattr(ctx, "command", None), "qualified_name", None) == "iastaff")
            if reviewed and assisted:
                log.debug("Clôture manuelle requise pour l’annonce id=%s", sched.id)
                ctx.command_failed = True
                await ctx.reply("Le Staff doit contrôler le salon et fermer directement ce dossier.", mention_author=False)
                return False
            expected = {"needs_review"} if reviewed else {"scheduled"}
            saved = sched.status in expected and await self._transition(ctx.guild, sched, expected, "canceled")
        if not saved:
            ctx.command_failed = True
            await ctx.reply("Annulation non confirmée dans #console. Vérifie le statut avant de réessayer.", mention_author=False)
            return False
        outcome = ("Dossier fermé après vérification Staff. Un message déjà publié reste dans le salon."
                   if reviewed else f"Annonce `{announce_id}` annulée.")
        await ctx.reply(outcome, mention_author=False)
        return True

    @commands.command(name="annonce-verifier", help="Staff : confirmer dans #console une publication incertaine.")
    async def annonce_verifier(self, ctx: commands.Context, announce_id: str, message_id: int) -> None:
        if not ctx.guild or not isinstance(ctx.author, discord.Member) or not self._is_staff(ctx.author):
            await ctx.reply("❌ Commande réservée au staff.", mention_author=False)
            return
        sched = self._scheduled.get(announce_id)
        if not sched or sched.guild_id != ctx.guild.id or sched.status not in {"publishing", "needs_review"}:
            await ctx.reply("Aucune publication à vérifier pour cet identifiant.", mention_author=False)
            return
        channel = ctx.guild.get_channel(sched.channel_id)
        saved = False
        if isinstance(channel, discord.TextChannel):
            async with self._publication_lock:
                try:
                    found = await channel.fetch_message(message_id)
                except (discord.HTTPException, OSError):
                    found = None
                if found is not None and (self._matches_publication(found, sched) or self._matches_legacy_publication(found, sched)):
                    saved = await self._transition(ctx.guild, sched, {"publishing", "needs_review"},
                                                   "published", found.id)
        await ctx.reply("Publication confirmée dans #console." if saved else
                        "Aucune confirmation. Vérifie l'identifiant du message dans le salon de destination.",
                        mention_author=False)

    @tasks.loop(seconds=SCHEDULER_INTERVAL)
    async def scheduler_loop(self) -> None:
        for guild in self.bot.guilds:
            await self._load_all_from_console(guild)

        now = datetime.now(timezone.utc)
        to_publish: List[ScheduledAnnounce] = []
        for scheduled in list(self._scheduled.values()):
            if scheduled.status not in {"scheduled", "publishing"}:
                continue
            try:
                run_at = scheduled.run_at()
            except (TypeError, ValueError):
                continue
            if run_at <= now:
                to_publish.append(scheduled)
        for scheduled in to_publish:
            await self._publish(scheduled)

    @scheduler_loop.before_loop
    async def before_scheduler(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    bot.remove_command("annonce")
    await bot.add_cog(AnnounceAICog(bot))
