from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from io import BytesIO
import json
import os
import re
from urllib.parse import urlsplit
import warnings

import aiohttp
from PIL import Image, ImageOps, UnidentifiedImageError

from utils.evo_config import EvoError
from utils.evo_image_config import IMAGE_QUALITIES, IMAGE_SIZES
from utils.evo_image_pricing import IMAGE_MODELS

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000
MAX_IMAGE_EDGE = 2048
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_OUTPUT_BYTES = 8 * 1024 * 1024
API_ORIGIN = "https://api.openai.com/v1/images"
CDN_HOSTS = frozenset({"cdn.discordapp.com", "media.discordapp.net"})


@dataclass(frozen=True)
class ImageInput:
    data: bytes = field(repr=False)
    filename: str
    mime_type: str
    width: int
    height: int


@dataclass(frozen=True)
class ImageOutput:
    data: bytes = field(repr=False)
    filename: str
    mime_type: str
    width: int
    height: int
    usage: dict


class ImageProviderError(EvoError):
    def __init__(self, message, *, submitted=True, rejected=False, usage=None):
        super().__init__(message)
        self.submitted = submitted
        self.rejected = rejected
        self.usage = usage


def attachment_url(attachment) -> str:
    url = getattr(attachment, "url", None)
    size = getattr(attachment, "size", None)
    if not isinstance(url, str) or not url or len(url) > 4096:
        raise EvoError("Ajoute directement une image à ton message Discord.")
    if type(size) is not int or not 0 < size <= MAX_IMAGE_BYTES:
        raise EvoError("Chaque image doit peser au maximum 10 Mio.")
    try:
        parsed = urlsplit(url)
        valid = (
            parsed.scheme == "https"
            and parsed.hostname in CDN_HOSTS
            and parsed.port in {None, 443}
            and parsed.username is None and parsed.password is None
            and not parsed.fragment
            and re.fullmatch(r"/(?:ephemeral-)?attachments/[0-9]+/[0-9]+/[^/]+", parsed.path)
            and not any(ord(char) < 33 or char == "\\" for char in url)
        )
    except ValueError:
        valid = False
    if not valid:
        raise EvoError("Seules les images jointes directement sur Discord peuvent être utilisées.")
    return url


def _normalize(data: bytes, filename: str) -> ImageInput:
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_IMAGE_BYTES:
        raise EvoError("Cette image est vide ou dépasse 10 Mio.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as original:
                if original.format not in {"PNG", "JPEG", "WEBP"}:
                    raise EvoError("Ajoute une image PNG, JPEG ou WebP.")
                if original.width * original.height > MAX_IMAGE_PIXELS:
                    raise EvoError("Cette image dépasse 16 millions de pixels. Réduis sa taille avant de l'envoyer.")
                if getattr(original, "n_frames", 1) != 1:
                    raise EvoError("Les images animées ne sont pas prises en charge. Ajoute une image fixe.")
                if original.mode not in {"P", "1"}:
                    original.thumbnail((MAX_IMAGE_EDGE, MAX_IMAGE_EDGE), Image.Resampling.LANCZOS)
                original.load()
                oriented = ImageOps.exif_transpose(original)
                alpha = "A" in oriented.getbands() or "transparency" in oriented.info
                normalized = oriented.convert("RGBA" if alpha else "RGB")
                normalized.info.clear()
                normalized.thumbnail((MAX_IMAGE_EDGE, MAX_IMAGE_EDGE), Image.Resampling.LANCZOS)
                output = BytesIO()
                normalized.save(output, format="PNG")
                if output.tell() > MAX_IMAGE_BYTES:
                    normalized.thumbnail((1536, 1536), Image.Resampling.LANCZOS)
                    output = BytesIO()
                    normalized.save(output, format="PNG")
                if output.tell() > MAX_IMAGE_BYTES:
                    raise EvoError("Cette image reste trop volumineuse après préparation.")
                safe_name = re.sub(r"[^a-zA-Z0-9_-]", "-", str(filename).rsplit(".", 1)[0])[:60]
                return ImageInput(output.getvalue(), (safe_name or "reference") + ".png",
                                  "image/png", normalized.width, normalized.height)
    except EvoError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError,
            Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise EvoError("Cette pièce jointe n'est pas une image PNG, JPEG ou WebP valide.") from None


async def normalize_image(data: bytes, filename="reference.png") -> ImageInput:
    return await asyncio.to_thread(_normalize, data, filename)


async def _read_limited(response, maximum):
    length = response.headers.get("Content-Length")
    if length is not None:
        try:
            if int(length) < 0 or int(length) > maximum:
                raise ValueError
        except (TypeError, ValueError):
            raise EvoError("Le fichier reçu dépasse la taille autorisée.") from None
    body = bytearray()
    async for chunk in response.content.iter_chunked(65536):
        if len(body) + len(chunk) > maximum:
            raise EvoError("Le fichier reçu dépasse la taille autorisée.")
        body.extend(chunk)
    return bytes(body)


async def prepare_attachment(attachment, *, session=None) -> ImageInput:
    url = attachment_url(attachment)
    owned = session is None
    if owned:
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25, connect=7))
    try:
        async with asyncio.timeout(25):
            async with session.get(url, allow_redirects=False) as response:
                if response.status != 200:
                    raise EvoError("Cette pièce jointe n'est plus accessible. Renvoie-la dans ton message.")
                body = await _read_limited(response, MAX_IMAGE_BYTES)
        return await normalize_image(body, getattr(attachment, "filename", "reference.png"))
    except EvoError:
        raise
    except (aiohttp.ClientError, TimeoutError):
        raise EvoError("Le téléchargement de l'image a échoué. Renvoie la pièce jointe puis réessaie.") from None
    finally:
        if owned:
            await session.close()


def image_usage(payload) -> dict:
    if not isinstance(payload, dict):
        return {}
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return {}
    details = usage.get("input_tokens_details")
    if not isinstance(details, dict):
        return {}
    values = (details.get("text_tokens"), details.get("image_tokens"),
              usage.get("input_tokens"), usage.get("output_tokens"), usage.get("total_tokens"))
    if any(type(value) is not int or not 0 <= value <= 1_000_000 for value in values):
        return {}
    text, images, total_input, output, total = values
    if text + images != total_input or total_input + output != total:
        return {}
    return {
        "input_tokens": total_input,
        "input_tokens_details": {"text_tokens": text, "image_tokens": images},
        "output_tokens": output,
        "total_tokens": total,
    }


def _validate_output(data, expected_size):
    if not 0 < len(data) <= MAX_OUTPUT_BYTES:
        raise ImageProviderError("L'image générée dépasse la taille publiable sur Discord.")
    try:
        with Image.open(BytesIO(data)) as image:
            if image.format != "PNG" or image.size != expected_size:
                raise ValueError
            image.verify()
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError):
        raise ImageProviderError("Le service a renvoyé une image inexploitable. Aucun nouvel appel n'est lancé.") from None


class ImagesTransport:
    def __init__(self, api_key, *, session=None, timeout=180):
        if not isinstance(api_key, str) or not api_key.strip():
            raise EvoError("La clé OpenAI n'est pas configurée.")
        if type(timeout) is not int or not 30 <= timeout <= 300:
            raise EvoError("Le délai de génération d'images est invalide.")
        self.api_key = api_key
        self.session = session
        self.owned = session is None
        self.timeout = timeout
        self.closed = False

    def _headers(self):
        headers = {"Authorization": "Bearer " + self.api_key}
        project = (os.getenv("OPENAI_PROJECT") or os.getenv("OPENAI_PROJECT_ID") or "").strip()
        if project:
            if not re.fullmatch(r"proj[-_][A-Za-z0-9_-]+", project):
                raise ImageProviderError("Le projet OpenAI configuré n'est pas valide.", submitted=False)
            headers["OpenAI-Project"] = project
        return headers

    def validate_request(self, *, model, prompt, images=(), size="1024x1024", quality="medium", background="auto"):
        if self.closed:
            raise ImageProviderError("Le service d'images se réinitialise. Réessaie dans un instant.", submitted=False)
        if (model not in IMAGE_MODELS or size not in IMAGE_SIZES or quality not in IMAGE_QUALITIES
                or background not in {"auto", "opaque", "transparent"}):
            raise ImageProviderError("Les paramètres de génération d'images sont invalides.", submitted=False)
        if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 32000:
            raise ImageProviderError("Décris l'image souhaitée en 1 à 32 000 caractères.", submitted=False)
        if (not isinstance(images, (tuple, list)) or len(images) > 4
                or any(not isinstance(item, ImageInput) or not isinstance(item.data, bytes)
                       or not 0 < len(item.data) <= MAX_IMAGE_BYTES
                       or item.mime_type != "image/png"
                       or type(item.width) is not int or type(item.height) is not int
                       or not 0 < item.width <= MAX_IMAGE_EDGE or not 0 < item.height <= MAX_IMAGE_EDGE
                       for item in images)):
            raise ImageProviderError("Les images de référence doivent être préparées avant l'envoi.", submitted=False)
        payload = {
            "model": model, "prompt": prompt, "n": 1, "size": size, "quality": quality,
            "background": background, "output_format": "png", "moderation": "auto",
        }
        return payload, self._headers()

    async def generate(self, *, model, prompt, images=(), size="1024x1024", quality="medium", background="auto"):
        payload, headers = self.validate_request(
            model=model, prompt=prompt, images=images, size=size, quality=quality, background=background,
        )
        if self.session is None:
            self.session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout, connect=7),
                connector=aiohttp.TCPConnector(limit=2),
            )
        options = {"headers": headers, "allow_redirects": False}
        if images:
            form = aiohttp.FormData()
            for name, value in payload.items():
                form.add_field(name, str(value))
            for item in images:
                form.add_field("image[]", item.data, filename=item.filename, content_type=item.mime_type)
            options["data"] = form
            path = "/edits"
        else:
            options["json"] = payload
            path = "/generations"
        usage = {}
        try:
            async with asyncio.timeout(self.timeout):
                async with self.session.post(API_ORIGIN + path, **options) as response:
                    body = await _read_limited(response, MAX_RESPONSE_BYTES if response.status == 200 else 65536)
                    try:
                        payload = json.loads(body)
                    except (ValueError, UnicodeDecodeError):
                        payload = None
                    usage = image_usage(payload)
                    if response.status != 200:
                        error = payload.get("error") if isinstance(payload, dict) else None
                        code = error.get("code") if isinstance(error, dict) else None
                        if code in {"moderation_blocked", "content_policy_violation", "safety_violations"}:
                            reason = "Cette création a été refusée par le service d'images. Modifie ta demande."
                        elif response.status in {401, 403, 404}:
                            reason = "L'accès OpenAI au modèle image doit être vérifié par le Staff."
                        elif response.status == 429:
                            reason = "Le service d'images atteint sa limite. Réessaie plus tard."
                        elif response.status == 400:
                            reason = "Le service d'images n'a pas accepté la demande. Vérifie les images et la description."
                        else:
                            reason = "Le service d'images est indisponible. Aucun nouvel appel n'est lancé."
                        raise ImageProviderError(reason, rejected=400 <= response.status < 500, usage=usage)
            if (not isinstance(payload, dict) or payload.get("model", model) != model
                    or not isinstance(payload.get("data"), list) or len(payload["data"]) != 1
                    or not isinstance(payload["data"][0], dict)):
                raise ImageProviderError("La réponse du service d'images est inexploitable.", usage=usage)
            encoded = payload["data"][0].get("b64_json")
            if not isinstance(encoded, str) or not encoded or len(encoded) > (MAX_OUTPUT_BYTES + 2) // 3 * 4:
                raise ImageProviderError("L'image reçue est vide ou trop volumineuse pour Discord.", usage=usage)
            try:
                data = base64.b64decode(encoded, validate=True)
            except (ValueError, TypeError):
                raise ImageProviderError("L'image reçue est illisible. Aucun nouvel appel n'est lancé.", usage=usage) from None
            dimensions = tuple(int(value) for value in size.split("x"))
            await asyncio.to_thread(_validate_output, data, dimensions)
            return ImageOutput(data, "evo-image.png", "image/png", *dimensions, usage)
        except ImageProviderError as exc:
            if usage and not exc.usage:
                exc.usage = usage
            raise
        except EvoError as exc:
            raise ImageProviderError(str(exc), usage=usage) from None
        except (aiohttp.ClientError, TimeoutError):
            raise ImageProviderError(
                "La génération d'image n'a pas pu être confirmée. Aucune relance automatique, la réservation reste comptée.",
                usage=usage,
            ) from None

    async def close(self):
        self.closed = True
        if self.owned and self.session is not None:
            await self.session.close()
