import asyncio
import base64
import binascii
from io import BytesIO
import json
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
from PIL import Image, PngImagePlugin
import pytest

from utils.evo_config import EvoError
from utils.evo_image_transport import (
    ImageInput, ImageProviderError, ImagesTransport, attachment_url, image_usage,
    normalize_image, prepare_attachment,
)


MODEL = "gpt-image-2.6-flare"
CDN = "https://cdn.discordapp.com/attachments/10/20/guilde.png?ex=example&hm=example"


def png(size=(32, 24), mode="RGB", color="red", **options):
    output = BytesIO()
    Image.new(mode, size, color).save(output, format="PNG", **options)
    return output.getvalue()


def attachment(data, **changes):
    values = {"url": CDN, "size": len(data), "filename": "guilde.png"}
    values.update(changes)
    return SimpleNamespace(**values)


def usage():
    return {"input_tokens": 30, "input_tokens_details": {"text_tokens": 10, "image_tokens": 20},
            "output_tokens": 100, "total_tokens": 130}


def generated(**changes):
    value = {"data": [{"b64_json": base64.b64encode(png((1024, 1024))).decode()}], "usage": usage()}
    value.update(changes)
    return value


class Response:
    def __init__(self, *, status=200, body=b"", payload=None, headers=None, failure=None):
        self.status = status
        self.body = json.dumps(payload).encode() if payload is not None else body
        self.headers = headers or {}
        self.failure = failure
        self.content = self
        self.bytes_read = 0

    async def __aenter__(self):
        if self.failure:
            raise self.failure
        return self

    async def __aexit__(self, *args):
        return False

    async def iter_chunked(self, size):
        for offset in range(0, len(self.body), size):
            chunk = self.body[offset:offset + size]
            self.bytes_read += len(chunk)
            yield chunk


class Session:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []
        self.close = AsyncMock()

    def get(self, url, **options):
        self.calls.append(("GET", url, options))
        return next(self.responses)

    def post(self, url, **options):
        self.calls.append(("POST", url, options))
        return next(self.responses)


@pytest.mark.parametrize("url", [
    "http://cdn.discordapp.com/attachments/1/2/photo.png",
    "https://cdn.discordapp.com.evil.example/attachments/1/2/photo.png",
    "https://evil.discordapp.com/attachments/1/2/photo.png",
    "https://127.0.0.1/attachments/1/2/photo.png",
    "https://[::1]/attachments/1/2/photo.png",
    "https://cdn.discordapp.com:444/attachments/1/2/photo.png",
    "https://secret@cdn.discordapp.com/attachments/1/2/photo.png",
    "https://cdn.discordapp.com/attachments/1/2/photo.png#private",
    "https://cdn.discordapp.com/api/users/@me",
    "https://cdn.discordapp.com/attachments/1/2/photo.png\n",
    "https://cdn.discordapp.com/attachments/1/2/a\\b.png",
    "https://cdn.discordapp.com:not-a-port/attachments/1/2/photo.png",
])
def test_attachment_url_rejects_non_discord_files(url):
    with pytest.raises(EvoError):
        attachment_url(attachment(b"x", url=url))


@pytest.mark.parametrize("size", [None, True, 0, -1, 10 * 1024 * 1024 + 1])
def test_attachment_size_is_validated_before_network(size):
    with pytest.raises(EvoError):
        attachment_url(attachment(b"x", size=size))


@pytest.mark.asyncio
async def test_image_metadata_is_removed_and_alpha_preserved():
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("private_note", "GPS / private author")
    source = png(mode="RGBA", color=(7, 8, 9, 22), pnginfo=metadata)
    result = await normalize_image(source, "photo guild.png")
    assert (result.filename, result.mime_type, result.width, result.height) == ("photo-guild.png", "image/png", 32, 24)
    with Image.open(BytesIO(result.data)) as image:
        assert image.mode == "RGBA"
        assert image.getpixel((1, 1)) == (7, 8, 9, 22)
        assert image.info == {}
    assert repr(result).find("data=") == -1


@pytest.mark.asyncio
async def test_jpeg_orientation_is_applied_and_exif_removed():
    output = BytesIO()
    exif = Image.Exif()
    exif[274] = 6
    exif[270] = "private note"
    Image.new("RGB", (256, 32)).save(output, format="JPEG", exif=exif)
    result = await normalize_image(output.getvalue())
    assert (result.width, result.height) == (32, 256)
    with Image.open(BytesIO(result.data)) as image:
        assert not image.getexif()


@pytest.mark.asyncio
async def test_large_valid_input_is_reduced_proportionally():
    result = await normalize_image(png((3000, 1000)))
    assert (result.width, result.height) == (2048, 683)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"<svg></svg>", b"not an image", b"PK\x03\x04fake", b"", b"GIF89a"])
async def test_invalid_images_are_rejected(body):
    with pytest.raises(EvoError):
        await normalize_image(body)


@pytest.mark.asyncio
async def test_pixel_limit_is_checked_before_full_decode():
    body = bytearray(png())
    body[16:24] = struct.pack(">II", 4001, 4001)
    body[29:33] = struct.pack(">I", binascii.crc32(body[12:29]))
    with pytest.raises(EvoError, match="16 millions"):
        await normalize_image(bytes(body))


@pytest.mark.asyncio
async def test_animated_webp_is_rejected():
    output = BytesIO()
    Image.new("RGB", (12, 12), "red").save(
        output, format="WEBP", save_all=True,
        append_images=[Image.new("RGB", (12, 12), "blue")], duration=100, loop=0,
    )
    with pytest.raises(EvoError, match="animées"):
        await normalize_image(output.getvalue())


@pytest.mark.asyncio
async def test_download_uses_signed_attachment_url_without_credentials_or_redirects():
    source = png()
    session = Session(Response(body=source))
    result = await prepare_attachment(attachment(source), session=session)
    assert result.width == 32
    assert session.calls == [("GET", CDN, {"allow_redirects": False})]
    session.close.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [302, 403, 404, 500])
async def test_download_does_not_follow_redirect_or_retry(status):
    session = Session(Response(status=status, headers={"Location": "https://127.0.0.1/private"}))
    with pytest.raises(EvoError, match="plus accessible"):
        await prepare_attachment(attachment(b"x"), session=session)
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_declared_large_download_is_not_read(monkeypatch):
    response = Response(headers={"Content-Length": str(10 * 1024 * 1024 + 1)})
    with pytest.raises(EvoError, match="taille"):
        await prepare_attachment(attachment(b"x"), session=Session(response))
    assert response.bytes_read == 0


@pytest.mark.asyncio
async def test_chunked_download_limit_is_enforced(monkeypatch):
    monkeypatch.setattr("utils.evo_image_transport.MAX_IMAGE_BYTES", 100)
    response = Response(body=b"x" * 101)
    with pytest.raises(EvoError, match="taille"):
        await prepare_attachment(attachment(b"x"), session=Session(response))


@pytest.mark.asyncio
async def test_generation_contract_and_returned_binary(monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", "https://evil.example")
    monkeypatch.setenv("OPENAI_PROJECT", "proj_test")
    session = Session(Response(payload=generated()))
    transport = ImagesTransport("test-placeholder", session=session)
    result = await transport.generate(model=MODEL, prompt="Une affiche de guilde")
    method, url, options = session.calls[0]
    assert method == "POST"
    assert url == "https://api.openai.com/v1/images/generations"
    assert options["allow_redirects"] is False
    assert options["headers"] == {"Authorization": "Bearer test-placeholder", "OpenAI-Project": "proj_test"}
    assert options["json"] == {
        "model": MODEL, "prompt": "Une affiche de guilde", "n": 1,
        "size": "1024x1024", "quality": "medium", "background": "auto",
        "output_format": "png", "moderation": "auto",
    }
    assert result.data == png((1024, 1024))
    assert result.usage == usage()
    assert (result.width, result.height, result.mime_type) == (1024, 1024, "image/png")
    await transport.close()
    session.close.assert_not_called()


@pytest.mark.asyncio
async def test_edit_uploads_multiple_binary_files_as_multipart():
    session = Session(Response(payload=generated()))
    transport = ImagesTransport("test-placeholder", session=session)
    first = await normalize_image(png(), "first.png")
    second = await normalize_image(png(color="blue"), "second.png")
    await transport.generate(model=MODEL, prompt="Réunis ces deux personnages", images=(first, second), background="transparent")
    _, url, options = session.calls[0]
    assert url.endswith("/edits")
    assert "json" not in options
    chunks = []
    writer = SimpleNamespace(write=AsyncMock(side_effect=chunks.append))
    await options["data"]().write(writer)
    body = b"".join(chunks)
    assert body.count(b'name="image[]"') == 2
    assert b'filename="first.png"' in body and b'filename="second.png"' in body
    assert first.data in body and second.data in body
    assert b'name="output_format"\r\n\r\npng' in body
    assert b'name="n"\r\n\r\n1' in body
    assert b'name="background"\r\n\r\ntransparent' in body
    assert b'input_fidelity' not in body and b'response_format' not in body


@pytest.mark.asyncio
@pytest.mark.parametrize("parameters", [
    {"model": "gpt-image-1.5"}, {"size": "auto"}, {"quality": "auto"},
    {"background": "none"}, {"prompt": ""}, {"images": [object()]},
])
async def test_invalid_request_never_reaches_provider(parameters):
    session = Session()
    transport = ImagesTransport("test-placeholder", session=session)
    options = {"model": MODEL, "prompt": "Une image"}
    options.update(parameters)
    with pytest.raises(ImageProviderError) as error:
        await transport.generate(**options)
    assert error.value.submitted is False
    assert session.calls == []


@pytest.mark.asyncio
async def test_invalid_project_header_never_reaches_provider(monkeypatch):
    monkeypatch.setenv("OPENAI_PROJECT", "not-a-project")
    session = Session()
    transport = ImagesTransport("test-placeholder", session=session)
    with pytest.raises(ImageProviderError) as error:
        await transport.generate(model=MODEL, prompt="Une image")
    assert error.value.submitted is False
    assert not session.calls


def test_invalid_project_is_detected_before_reservation_or_http_session(monkeypatch):
    monkeypatch.setenv("OPENAI_PROJECT", "invalid-project")
    transport = ImagesTransport("test-placeholder")
    with pytest.raises(ImageProviderError, match="projet") as error:
        transport.validate_request(model=MODEL, prompt="Une image")
    assert error.value.submitted is False
    assert transport.session is None


def test_preflight_returns_request_contract_without_opening_session(monkeypatch):
    monkeypatch.setenv("OPENAI_PROJECT", "proj_test")
    transport = ImagesTransport("test-placeholder")
    payload, headers = transport.validate_request(model=MODEL, prompt="Une image")
    assert payload["model"] == MODEL
    assert payload["n"] == 1
    assert headers["OpenAI-Project"] == "proj_test"
    assert transport.session is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status,code,expected", [
    (400, "moderation_blocked", "refusée"),
    (400, "invalid_request", "pas accepté"),
    (401, "invalid_api_key", "Staff"),
    (403, "permission_denied", "Staff"),
    (404, "model_not_found", "Staff"),
    (429, "rate_limit", "limite"),
    (500, "internal", "indisponible"),
])
async def test_http_errors_do_not_echo_provider_content_or_retry(status, code, expected):
    payload = {"error": {"code": code, "message": "secret sk-this-must-never-be-shown"}, "usage": usage()}
    session = Session(Response(status=status, payload=payload))
    transport = ImagesTransport("test-placeholder", session=session)
    with pytest.raises(ImageProviderError, match=expected) as error:
        await transport.generate(model=MODEL, prompt="Une image")
    assert "sk-this" not in str(error.value)
    assert error.value.submitted is True
    assert error.value.usage == usage()
    assert len(session.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError(), aiohttp.ClientConnectionError()])
async def test_timeout_and_disconnect_are_uncertain_and_never_retried(failure):
    session = Session(Response(failure=failure))
    transport = ImagesTransport("test-placeholder", session=session)
    with pytest.raises(ImageProviderError, match="réservation") as error:
        await transport.generate(model=MODEL, prompt="Une image")
    assert error.value.submitted is True
    assert error.value.rejected is False
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_cancellation_propagates_without_retry():
    session = Session(Response(failure=asyncio.CancelledError()))
    transport = ImagesTransport("test-placeholder", session=session)
    with pytest.raises(asyncio.CancelledError):
        await transport.generate(model=MODEL, prompt="Une image")
    assert len(session.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    generated(data=[]), generated(data=[{}, {}]), generated(data=[{"b64_json": "not-base64"}]),
    generated(data=[{"b64_json": base64.b64encode(b"not png").decode()}]),
    generated(data=[{"b64_json": base64.b64encode(png((32, 32))).decode()}]),
    generated(model="unexpected-model"),
])
async def test_invalid_response_is_rejected_with_usage_preserved(payload):
    session = Session(Response(payload=payload))
    transport = ImagesTransport("test-placeholder", session=session)
    with pytest.raises(ImageProviderError) as error:
        await transport.generate(model=MODEL, prompt="Une image")
    assert error.value.usage == usage()
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_missing_usage_preserves_usable_image_for_conservative_accounting():
    session = Session(Response(payload=generated(usage=None)))
    result = await ImagesTransport("test-placeholder", session=session).generate(model=MODEL, prompt="Une image")
    assert result.data == png((1024, 1024))
    assert result.usage == {}


@pytest.mark.parametrize("invalid", [
    None, {}, {"input_tokens": 1},
    {**usage(), "total_tokens": 99},
    {**usage(), "input_tokens": 31},
    {**usage(), "output_tokens": True},
    {**usage(), "input_tokens_details": {"text_tokens": 10, "image_tokens": -1}},
])
def test_usage_inconsistency_is_not_reported_as_zero_cost(invalid):
    assert image_usage({"usage": invalid}) == {}


@pytest.mark.asyncio
async def test_provider_response_size_is_bounded(monkeypatch):
    monkeypatch.setattr("utils.evo_image_transport.MAX_RESPONSE_BYTES", 1000)
    session = Session(Response(body=b"x" * 1001))
    transport = ImagesTransport("test-placeholder", session=session)
    with pytest.raises(ImageProviderError, match="taille"):
        await transport.generate(model=MODEL, prompt="Une image")
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_owned_session_is_reused_and_closed(monkeypatch):
    session = Session(Response(payload=generated()), Response(payload=generated()))
    calls = []
    def factory(**options):
        calls.append(options)
        return session
    monkeypatch.setattr("utils.evo_image_transport.aiohttp.ClientSession", factory)
    transport = ImagesTransport("test-placeholder")
    await transport.generate(model=MODEL, prompt="Une image")
    await transport.generate(model=MODEL, prompt="Une autre image")
    await transport.close()
    assert len(calls) == 1
    session.close.assert_awaited_once()
    with pytest.raises(ImageProviderError) as error:
        await transport.generate(model=MODEL, prompt="Une image")
    assert error.value.submitted is False
