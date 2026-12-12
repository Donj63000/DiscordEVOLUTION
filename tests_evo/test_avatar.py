"""J'utilise de vrais membres et assets discord.py avec un transport intégralement simulé."""

from io import BytesIO
from types import SimpleNamespace as NS
from unittest.mock import Mock

import aiohttp
import discord
from PIL import Image, PngImagePlugin
import pytest

from tests_evo.test_discord_info import native
from tests_evo.test_image_transport import Response, Session, png
from utils.evo_avatar import read_avatar, resolve_avatar_member
from utils.evo_config import EvoError
from utils.evo_image_transport import MAX_IMAGE_BYTES, ImageInput


@pytest.fixture
def directory(native):
    ctx = native.ctx
    member = ctx.guild.get_member(3)
    member.nick = "Pandi-Pandaa"
    member._user.global_name = "Pândi Panda"
    member._user._avatar = "global"
    return NS(ctx=ctx, member=member)


@pytest.fixture
def download(monkeypatch):
    factory = Mock(side_effect=AssertionError("Téléchargement inattendu"))
    monkeypatch.setattr("utils.evo_avatar.aiohttp.ClientSession", factory)

    def serve(response):
        session = Session(response)
        factory.side_effect = None
        factory.return_value = session
        return session

    return serve


@pytest.mark.parametrize("target", ["<@3>", "<@!3>", "Alex", " @alex ", "PÂNDI PANDA", "Pandi-Pandaa"])
def test_exact_discord_identity_matches_custom_member(directory, target):
    assert resolve_avatar_member(directory.ctx, target) is directory.member
    assert resolve_avatar_member(directory.ctx, "moi") is directory.ctx.member


@pytest.mark.parametrize("target", [
    "Pandi", "Pandi Panda", "Pandi Pandaa", "Alxe", "Pandi-Panda", "3", "Evo", "", "  ",
    "<@99>", "<@88>", "<@&3>", "<#3>", "<@3> <@2>", "<@0>", "<@18446744073709551616>",
])
def test_no_fuzzy_id_external_member_bot_or_invalid_mention(directory, target):
    with pytest.raises(EvoError):
        resolve_avatar_member(directory.ctx, target)


def test_ambiguous_or_incomplete_directory_requires_mention(directory):
    ctx = directory.ctx
    ctx.member.nick = "alex"
    with pytest.raises(EvoError, match="Plusieurs"):
        resolve_avatar_member(ctx, "Alex")
    ctx.guild._member_count += 1
    with pytest.raises(EvoError, match="incomplet"):
        resolve_avatar_member(ctx, "Pandi-Pandaa")
    assert resolve_avatar_member(ctx, "<@3>") is directory.member


@pytest.mark.asyncio
@pytest.mark.parametrize(("guild_key", "global_key", "path"), [
    ("a_serveur", "global", "guilds/1/users/3/avatars/a_serveur.png"),
    ("serveur", None, "guilds/1/users/3/avatars/serveur.png"),
    (None, "a_global", "avatars/3/a_global.png"),
    (None, "global", "avatars/3/global.png"),
])
async def test_fixed_png_from_server_first_then_global(directory, download, guild_key, global_key, path):
    member = directory.member
    member._avatar = guild_key
    member._user._avatar = global_key
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("author", "Ne pas transmettre")
    session = download(Response(body=png(mode="RGBA", pnginfo=metadata)))
    result = await read_avatar(directory.ctx, member)
    assert session.calls == [("GET", f"https://cdn.discordapp.com/{path}?size=2048",
                              {"allow_redirects": False})]
    session.close.assert_awaited_once()
    assert isinstance(result, ImageInput)
    assert result.filename == "avatar-discord.png" and result.mime_type == "image/png"
    with Image.open(BytesIO(result.data)) as image:
        assert image.mode == "RGBA" and not image.info
        assert image.format == "PNG" and image.n_frames == 1


@pytest.mark.asyncio
async def test_default_or_foreign_or_missing_member_does_not_download(directory, download):
    ctx = directory.ctx
    assert ctx.member.display_avatar and not ctx.member.avatar
    with pytest.raises(EvoError, match="défaut"):
        await read_avatar(ctx, ctx.member)
    for candidate in (NS(id=3, guild=NS(id=2)), ctx.guild.me, None):
        with pytest.raises(EvoError, match="membre actuel"):
            await read_avatar(ctx, candidate)
    ctx.guild._members.pop(directory.member.id)
    with pytest.raises(EvoError, match="membre actuel"):
        await read_avatar(ctx, directory.member)


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "http://cdn.discordapp.com/avatars/3/abc.png",
    "https://cdn.discordapp.com.invalid/avatars/3/abc.png",
    "https://cdn.discordapp.com/avatars/2/abc.png",
    "https://cdn.discordapp.com/guilds/1/users/3/avatars/abc.png",
    "https://cdn.discordapp.com/avatars/3/wrong.png",
    "https://cdn.discordapp.com/embed/avatars/0.png",
])
async def test_invalid_asset_never_reaches_network(directory, download, monkeypatch, url):
    asset = discord.Asset(None, url=url, key="abc")
    monkeypatch.setattr(discord.Member, "avatar", property(lambda _: asset))
    with pytest.raises(EvoError, match="invalide"):
        await read_avatar(directory.ctx, directory.member)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["redirect", "404", "timeout", "network", "length", "body", "invalid"])
async def test_unavailable_corrupt_and_excessive_downloads_are_controlled(directory, download, failure):
    if failure == "length":
        response = Response(headers={"Content-Length": str(MAX_IMAGE_BYTES + 1)}, body=b"x")
    elif failure == "body":
        response = Response(body=b"x" * (MAX_IMAGE_BYTES + 100_000))
    elif failure == "invalid":
        response = Response(body=b"not an image")
    elif failure in {"timeout", "network"}:
        response = Response(failure=TimeoutError() if failure == "timeout" else aiohttp.ClientError())
    else:
        response = Response(status=302 if failure == "redirect" else 404, body=png())
    session = download(response)
    with pytest.raises(EvoError):
        await read_avatar(directory.ctx, directory.member)
    if failure in {"length", "redirect", "404"}:
        assert response.bytes_read == 0
    if failure == "body":
        assert response.bytes_read <= MAX_IMAGE_BYTES + 65536
    assert len(session.calls) == 1
    session.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["avatar", "membership", "access"])
async def test_revalidate_after_network_await(directory, download, change):
    class ChangedResponse(Response):
        async def __aexit__(self, *args):
            if change == "avatar":
                directory.member._avatar = "replacement"
            elif change == "membership":
                directory.ctx.guild._members.pop(directory.member.id)
            else:
                directory.ctx.guild._members.pop(directory.ctx.member.id)

    session = download(ChangedResponse(body=png()))
    with pytest.raises(EvoError):
        await read_avatar(directory.ctx, directory.member)
    session.close.assert_awaited_once()
