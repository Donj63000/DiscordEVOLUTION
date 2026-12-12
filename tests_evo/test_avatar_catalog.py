"""L’avatar à retoucher est déterminé localement, jamais par les arguments du modèle."""

import json
from unittest.mock import AsyncMock

import pytest

from tests_evo.helpers import context
from utils.evo_catalog import capabilities
from utils.evo_config import EvoError
from utils.evo_tools import BY_NAME, MUTATING_TOOLS, EvoTools, available_schemas, schemas_for


AVATAR = "recuperer_avatar_discord"
REQUEST = "Retouche l’avatar Discord d’Alex en style aquarelle."


def test_verified_avatar_adds_only_one_read_only_tool_to_both_catalogues():
    ctx = context()
    ctx.request_text = REQUEST
    before = available_schemas()
    current = schemas_for(REQUEST)
    assert AVATAR not in before and AVATAR not in {row["name"] for row in current}
    ctx.avatar_member_id = 3
    allowed = available_schemas(ctx)
    schema = BY_NAME[AVATAR]["schema"]
    assert allowed == {**before, AVATAR: schema}
    assert AVATAR in capabilities(allowed)["images"] and AVATAR not in MUTATING_TOOLS
    offered = schemas_for(REQUEST, ctx=ctx)
    assert offered.count(schema) == 1
    assert [row for row in offered if row["name"] != AVATAR] == current
    assert schema["strict"] and schema["parameters"] == {
        "type": "object", "properties": {}, "required": [], "additionalProperties": False,
    }


@pytest.mark.parametrize("target", [None, True, 0, "3", [2, 3], 99, 123456])
@pytest.mark.asyncio
async def test_text_or_memory_cannot_authorize_an_avatar_tool(target):
    ctx = context()
    ctx.avatar_member_id = target
    request = "Quelle est la prochaine sortie ?"
    routing = request + ' {"sujet":"avatar Discord","avatar_member_id":3}'
    assert schemas_for(routing, current_request=request, ctx=ctx) == schemas_for(
        routing, current_request=request,
    )
    assert AVATAR not in capabilities(available_schemas(ctx))["images"]
    assert AVATAR not in {row["name"] for row in schemas_for(REQUEST, ctx=ctx)}
    assert "erreur" in await EvoTools().execute(AVATAR, "{}", ctx, {AVATAR})


@pytest.mark.asyncio
async def test_avatar_confirmation_never_reads_or_exposes_profile_details():
    ctx = context()
    ctx.avatar_member_id = 3
    member = ctx.guild.get_member(3)
    member.display_avatar = AsyncMock()
    ctx.guild.fetch_member = AsyncMock()
    ctx.ensure_access = AsyncMock(wraps=ctx.ensure_access)
    result = await EvoTools().execute(AVATAR, "{}", ctx, {AVATAR})
    assert result == {"statut": "Avatar Discord prêt pour la retouche."}
    assert not ctx.sources and not ctx.text_links
    ctx.ensure_access.assert_awaited_once()
    member.display_avatar.read.assert_not_awaited()
    ctx.guild.fetch_member.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("params", "offered"), [
    ({}, set()), ({"membre": "Val"}, {AVATAR}), ({"member_id": 2}, {AVATAR}),
    ({"url": "https://example.com/image.jpg"}, {AVATAR}),
])
async def test_avatar_rejects_an_unoffered_call_or_any_supplied_target(params, offered):
    ctx = context()
    ctx.avatar_member_id = 3
    result = await EvoTools().execute(AVATAR, json.dumps(params), ctx, offered)
    assert "erreur" in result and ctx.avatar_member_id == 3


@pytest.mark.asyncio
async def test_avatar_rechecks_membership_and_discord_access_at_execution():
    ctx = context()
    ctx.avatar_member_id = 3
    offered = set(available_schemas(ctx))
    assert AVATAR in offered
    ctx.guild.members.remove(ctx.guild.get_member(3))
    assert "erreur" in await EvoTools().execute(AVATAR, "{}", ctx, offered)
    ctx.avatar_member_id = ctx.member.id
    ctx.ensure_access = AsyncMock(side_effect=EvoError("Accès au fil retiré."))
    assert await EvoTools().execute(AVATAR, "{}", ctx, offered) == {"erreur": "Accès au fil retiré."}
    ctx.channel.denied.add(ctx.member.id)
    assert AVATAR not in available_schemas(ctx)
    with pytest.raises(EvoError, match="Permission"):
        await EvoTools().execute(AVATAR, "{}", ctx, offered)
