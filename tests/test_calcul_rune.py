"""Je vérifie les bornes du barème affiché aux joueurs."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from calcul import CalculRuneCog


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments, expected", [
    ("jet 3 fo", ("80%", "0%", "0%")),
    ("jet 4 force", ("100%", "0%", "0%")),
    ("jet 9 force", ("100%", "100%", "20%")),
    ("jet 104 vitalité", ("100%", "100%", "100%")),
])
async def test_rune_command_displays_thresholds_and_aliases(arguments, expected):
    cog = CalculRuneCog(SimpleNamespace())
    context = SimpleNamespace(send=AsyncMock())
    await cog.rune_command.callback(cog, context, args=arguments)
    context.send.assert_awaited_once()
    embed = context.send.await_args.kwargs["embed"]
    assert tuple(field.value for field in embed.fields) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments, expected", [
    ("jet 1 PA", "ne peut pas atteindre 100%"),
    ("jet zéro fo", "pas un nombre valide"),
    ("jet 3 inexistante", "inconnue"),
])
async def test_rune_command_explains_special_stats_and_invalid_input(arguments, expected):
    cog = CalculRuneCog(SimpleNamespace())
    context = SimpleNamespace(send=AsyncMock())
    await cog.rune_command.callback(cog, context, args=arguments)
    context.send.assert_awaited_once()
    assert expected in context.send.await_args.args[0]
