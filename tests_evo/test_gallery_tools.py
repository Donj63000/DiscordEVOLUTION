import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests_evo.helpers import context
from utils.evo_catalog import capabilities
from utils.evo_tools import EvoTools, MUTATING_TOOLS, available_schemas, requires_evidence, schemas_for


SEARCHES = {"rechercher_personnage_visuel", "rechercher_visuels_guilde", "rechercher_reference_jeu"}


@pytest.fixture
def gallery():
    ctx = context()
    entries = [
        {"kind": "personnage", "name": "Pandi", "owner_id": 3},
        {"kind": "personnage", "name": "Cancan", "owner_id": 2},
        {"kind": "style", "name": "Évolution"},
        {"kind": "style", "name": "Bannière"},
        {"kind": "reference", "name": "Tabi"},
    ]
    for row in entries:
        row.update(id="internal", message_id=801, url="https://cdn.discordapp.com/private.png")
    ctx.gallery_store = SimpleNamespace(
        snapshot=AsyncMock(return_value={"entries": entries}), load=AsyncMock(),
    )
    return ctx


@pytest.mark.parametrize("question", [
    "As-tu les screens du perso de Pandi ?",
    "Quelles images de guilde as-tu déjà ?",
    "Montre les références visuelles du Tabi.",
    "Qu'y a-t-il dans la galerie ?",
])
def test_gallery_is_discoverable_for_visual_requests_only(question):
    assert SEARCHES <= {spec["name"] for spec in schemas_for(question)}
    assert SEARCHES <= set(capabilities(available_schemas())["images"])
    assert not SEARCHES & MUTATING_TOOLS
    assert not SEARCHES & {spec["name"] for spec in schemas_for("Quelle recette pour cette coiffe ?")}
    assert requires_evidence("Qu'y a-t-il dans la galerie ?")


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "name", "category", "names"), [
    ("rechercher_personnage_visuel", "pandi", "personnage", ["Pandi"]),
    ("rechercher_personnage_visuel", "<@3>", "personnage", ["Pandi"]),
    ("rechercher_visuels_guilde", "", "style", ["Bannière", "Évolution"]),
    ("rechercher_visuels_guilde", "evolution", "style", ["Évolution"]),
    ("rechercher_reference_jeu", "Tabi", "reference", ["Tabi"]),
    ("rechercher_reference_jeu", "Pandi", "reference", []),
])
async def test_gallery_tools_return_only_shared_names_and_counts(gallery, tool, name, category, names):
    result = await EvoTools().execute(tool, json.dumps({"nom": name}), gallery, SEARCHES)
    assert result == {"categorie": category, "noms": names, "total": len(names),
                      "source": "Galerie partagée de cette guilde"}
    gallery.gallery_store.snapshot.assert_awaited_once_with(gallery)
    gallery.gallery_store.load.assert_not_awaited()
    assert not gallery.sources


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "params", "offered"), [
    ("rechercher_personnage_visuel", {"nom": "Pandi"}, set()),
    ("rechercher_reference_jeu", {"nom": ""}, SEARCHES),
    ("rechercher_personnage_visuel", {"nom": "  "}, SEARCHES),
    ("rechercher_visuels_guilde", {"nom": "", "message_id": 801}, SEARCHES),
])
async def test_permissions_and_names_are_checked_before_reading(gallery, tool, params, offered):
    result = await EvoTools().execute(tool, json.dumps(params), gallery, offered)
    assert "erreur" in result
    gallery.gallery_store.snapshot.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_gallery_is_distinct_from_no_matches():
    result = await EvoTools().execute("rechercher_reference_jeu", '{"nom":"Tabi"}', context(), SEARCHES)
    assert "galerie" in result["erreur"] and "total" not in result
