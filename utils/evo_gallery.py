"""Je choisis les références à partir de la demande réelle et des partages de la guilde."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import re
import uuid

from utils.dofus_wiki import search_key
from utils.evo_config import EvoError
from utils.evo_image_transport import ImageInput, normalize_image, prepare_attachment
from utils.evo_safety import clean, public_history
from utils.evo_trace import observed, selected

log = logging.getLogger(__name__)
TOOLS = {
    "personnage": "rechercher_personnage_visuel",
    "reference": "rechercher_reference_jeu",
    "style": "rechercher_visuels_guilde",
}
LABELS = {"personnage": "la capture de", "reference": "une image de", "style": "un exemple du style de"}
_NAME = r"(?:<@!?\d{1,20}>|@?[\w][\w'-]{0,59})"
_OBJECT = (
    r"([\w][\w'-]{0,39}(?:\s+(?!(?:avec|dans|pour|et|sur|puis|en|au|comme|deja|déjà|"
    r"qui|que|donc|stp|svp|sans|à|par|du\s+jeu)\b)[\w'-]{1,30}){0,3})"
)
_EVENT = re.compile(
    rf"(?<!\w)(?:que\s+)?({_NAME})\s+(?:a|vient de gagner|vient d['’]obtenir)\s+"
    rf"((?:enfin\s+)?)(?:obtenu\s+|eu\s+|gagné\s+)?(son|sa|ses|le|la|un|une)\s+{_OBJECT}", re.I,
)
_CHARACTER = re.compile(rf"\b(?:perso(?:nnage)?|screen|capture|avatar)\s+(?:de\s+|d['’])({_NAME})", re.I)
_PAIR = re.compile(
    rf"(?:\b(?:de|avec|pour)\s+|^|\bd['’])({_NAME})\s+(?:avec|sur)\s+"
    rf"(?:son|sa|ses|le|la|un|une)\s+{_OBJECT}", re.I,
)
_STYLE = re.compile(
    r"\b(?:inspir\w*|repren\w*|comme|style|anciennes?|precedent\w*|couleurs?|galerie|"
    r"charte graphique|deja cree\w*)\b.{0,80}\b(?:guilde|evolution)\b|"
    r"\b(?:guilde|evolution)\b.{0,35}\b(?:deja cree\w*|precedent\w*)\b"
)
_GENERIC = {"la", "le", "notre", "mon", "ma", "ce", "cette", "un", "une", "guilde", "evolution",
            "image", "affiche", "illustration", "logo", "banniere", "toi", "nous", "tous"}


@dataclass(frozen=True)
class GalleryBrief:
    character: str = ""
    reference: str = ""
    style: bool = False
    title: str = ""
    known_only: bool = False

    def slots(self):
        return {key: name for key, name in (
            ("personnage", self.character), ("reference", self.reference),
            ("style", "la guilde" if self.style else ""),
        ) if name}


def _display(value):
    return value[:1].upper() + value[1:] if value.islower() else value


def gallery_brief(question):
    """Je distingue le sujet à reproduire, la monture ou l'objet et l'inspiration artistique."""
    raw = clean(question, 6000)
    key = search_key(raw)
    style = bool(_STYLE.search(key)) and not re.search(r"\bsans (?:le )?style\b", key)
    character = reference = title = ""
    person = _CHARACTER.search(raw)
    event = _EVENT.search(raw)
    pair = _PAIR.search(raw)
    if person:
        character = person[1]
    if event and (person or re.search(r"\b(?:annoncer|annonce|celebrer|feliciter|feter|enfin)\b", key)):
        character = character or event[1]
        reference = event[4]
        if not re.search(r"\b(?:sans texte|sans titre|aucun texte)\b", key):
            title = f"{_display(event[1])} a {event[2]}{event[3]} {_display(reference)} !"
    elif pair and search_key(pair[1]) not in _GENERIC:
        character = character or pair[1]
        reference = pair[2]
    elif character:
        item = re.search(rf"\b(?:avec|sur)\s+(?:son|sa|le|la)\s+{_OBJECT}", raw, re.I)
        if item:
            reference = item[1]
    if not character:
        named = re.search(rf"\b(?:portrait|image|dessin|illustration|affiche) (?:de |d['’])({_NAME})(?=$|[,!.?])", raw, re.I)
        if named and search_key(named[1]) not in _GENERIC:
            return GalleryBrief(_display(named[1]), style=style, known_only=not style)
    if not character and not style:
        return None
    return GalleryBrief(_display(character.lstrip("@")), _display(reference), style, title)


def character_matches(ctx, rows, query):
    """Je ne rapproche le pseudo Discord que des captures partagées par son propriétaire."""
    mention = re.fullmatch(r"<@!?(\d+)>", query.strip())
    if mention:
        return [row for row in rows if row["owner_id"] == int(mention[1])]
    exact = [row for row in rows if search_key(row["name"]) == search_key(query)]
    if exact:
        return exact
    owners = {m.id for m in getattr(ctx.guild, "members", ()) if not m.bot and any(
        search_key(value) == search_key(query) for value in (m.display_name, m.name)
    )}
    return [row for row in rows if row["owner_id"] in owners]


def matching(ctx, entries, kind, query=""):
    rows = [e for e in reversed(entries) if e["kind"] == kind]
    if not query.strip():
        return rows
    if kind == "personnage":
        return character_matches(ctx, rows, query)
    return [row for row in rows if search_key(row["name"]) == search_key(query)]


async def search_gallery(ctx, kind, query=""):
    if not ctx.gallery_store:
        raise EvoError("La galerie n’est pas accessible dans cet échange.")
    await ctx.ensure_access()
    snapshot = await ctx.gallery_store.snapshot(ctx)
    rows = matching(ctx, snapshot["entries"], kind, query)
    log.debug("evo gallery search kind=%s count=%s", kind, len(rows))
    return {"categorie": kind, "total": len(rows), "noms": [row["name"] for row in rows[:12]],
            "source": "Galerie partagée de cette guilde"}


async def wiki_image(ctx, name):
    """Je refuse les suggestions approximatives, certificats et emballages homonymes."""
    wiki = ctx.bot.get_cog("DofusWikiCog")
    if not wiki or getattr(wiki, "_closed", False) or not getattr(wiki, "image_client", None):
        return None
    try:
        async with asyncio.timeout(12):
            rows = [e for e in await wiki.client.items() if search_key(e.name) == search_key(name)
                    and not re.search(r"\b(?:certificats?|cadeaux?|emballages?|parchemins?)\b", search_key(e.category))]
            if len(rows) != 1:
                return None
            detail = await wiki.client.detail(rows[0])
            enrichment = None
            client = getattr(wiki, "enrichment_client", None)
            if client and client.enabled:
                try:
                    enrichment = await client.enrich(detail)
                except Exception as exc:
                    log.debug("evo gallery wiki enrichment unavailable type=%s", type(exc).__name__)
            image = await wiki.resolve_item_image(detail, enrichment)
            if image and not image.stale:
                return await normalize_image(image.data, "reference-jeu.png")
    except Exception as exc:
        log.debug("evo gallery wiki unavailable type=%s", type(exc).__name__)
    return None


@dataclass
class GalleryPending:
    question: str
    brief: GalleryBrief
    expires: float
    supplied: dict = field(default_factory=dict)
    missing: tuple = ()
    choices: tuple = ()
    selected_id: str = ""
    message_id: int | None = None
    requires_history: bool = False
    inherited_entries: tuple = ()
    token: str = field(default_factory=lambda: uuid.uuid4().hex)

    def invitation(self):
        if self.choices:
            return ("Plusieurs personnages correspondent. Réponds avec le code de la capture à utiliser.\n"
                    + "\n".join(f"• {name} · `{code}`" for code, name in self.choices))
        slots = self.brief.slots()
        labels = [LABELS[kind] + " " + slots[kind] for kind in self.missing]
        return ("Pour préparer l’image, il me manque " + " et ".join(labels) + ".\n"
                "Réponds avec les images dans cet ordre ou utilise /evo avec « reprendre » et les fichiers. "
                "Elles seront transmises à OpenAI pour ce montage uniquement. "
                "Si elles sont ajoutées à /evo-galerie, clique sur **Reprendre la création** dans les 15 minutes.")


@dataclass(frozen=True)
class GalleryPlan:
    inputs: tuple[ImageInput, ...]
    entries: tuple
    instructions: str
    title: str
    pending: GalleryPending | None = field(default=None, repr=False, compare=False)


async def prepare_gallery(ctx, pending, attachments, limit, *, choice=""):
    """Je prépare les fichiers localement avant de réserver une génération payante."""
    brief = pending.brief
    slots = brief.slots()
    if ctx.gallery_entries:
        pending.inherited_entries = ctx.gallery_entries
    if len(slots) > limit or len(pending.supplied) + len(attachments) > limit:
        raise EvoError(f"Ce montage dépasse la limite de {limit} références. Réduis le nombre d’images.")
    await ctx.ensure_access()
    rows = (await ctx.gallery_store.snapshot(ctx))["entries"]
    candidates = {}
    if choice and any(identifier == choice for identifier, _ in pending.choices):
        pending.selected_id = choice
    pending.choices = ()
    for kind, name in slots.items():
        tool = TOOLS[kind]
        selected(ctx, tool)
        found = matching(ctx, rows, kind, "" if kind == "style" else name)
        if kind == "personnage":
            if pending.selected_id:
                found = [e for e in found if e["id"] == pending.selected_id]
            elif len({(e["owner_id"], search_key(e["name"])) for e in found}) > 1:
                pending.choices = tuple((e["id"], e["name"]) for e in found[:10])
        candidates[kind] = found
        observed(ctx, tool, {"total": len(found)})
    supplied = dict(pending.supplied)
    if pending.missing:
        if len(attachments) > len(pending.missing):
            raise EvoError("Joins seulement les références demandées, dans l’ordre indiqué.")
        supplied.update(zip(pending.missing, attachments))
        attachments = ()
    chosen, loaded = {}, {}
    for kind, found in candidates.items():
        if kind in supplied:
            continue
        for row in found[:4]:
            try:
                loaded[kind] = await ctx.gallery_store.load(ctx, row)
                chosen[kind] = row
                break
            except EvoError:
                log.debug("evo gallery file unavailable id=%s", row["id"])
    missing = [key for key in slots if key not in loaded and key not in supplied]
    if "reference" in missing and missing.index("reference") >= len(attachments):
        image = await wiki_image(ctx, brief.reference)
        if image:
            loaded["reference"] = image
            missing.remove("reference")
    for attachment in attachments:
        key = missing.pop(0) if missing else f"joint-{len(supplied)}"
        supplied[key] = attachment
    if len(set(slots) | set(supplied)) > limit:
        raise EvoError(f"Les fichiers et les références de la galerie dépassent la limite de {limit} images.")
    for key, attachment in supplied.items():
        loaded[key] = await prepare_attachment(attachment)
    pending.supplied = supplied
    pending.missing = tuple(missing)
    if missing or pending.choices:
        log.debug("evo gallery needs input missing=%s ambiguous=%s", missing, bool(pending.choices))
        return None
    if "style" in chosen and len(loaded) < limit:
        for alt in candidates["style"][:4]:
            if alt["sha256"] == chosen["style"]["sha256"]:
                continue
            try:
                loaded["style2"] = await ctx.gallery_store.load(ctx, alt)
                chosen["style2"] = alt
                break
            except EvoError:
                log.debug("evo gallery optional style unavailable id=%s", alt["id"])
    order = list(slots) + [key for key in loaded if key not in slots]
    character = chosen.get("personnage", {}).get("name", brief.character)
    title = brief.title.replace(brief.character, character, 1) if brief.character else brief.title
    if "reference" in chosen and brief.reference:
        title = title.replace(brief.reference, chosen["reference"]["name"], 1)
    labels = {
        "personnage": f"personnage {character}, conserve son apparence, ses couleurs et ses équipements",
        "reference": f"{brief.reference}, reproduis fidèlement cet élément du jeu auprès du personnage",
        "style": "style graphique Evolution uniquement, sans recopier les textes, slogans ou personnages",
    }
    instructions = [f"Image {i} : " + labels.get(key.rstrip("2"), "référence jointe par le demandeur")
                    for i, key in enumerate(order, 1)]
    if title:
        instructions.append("Scène de célébration sans aucun texte. Laisse libre le bas pour ajouter le titre.")
    log.debug("evo gallery ready inputs=%s stored=%s", len(order), len(chosen))
    entries = pending.inherited_entries + tuple(row for row in chosen.values()
                                                if row not in pending.inherited_entries)
    return GalleryPlan(tuple(loaded[k] for k in order), entries, "\n".join(instructions), title, pending)


async def validate_gallery(ctx, entries, target=None):
    if not entries:
        return
    if not ctx.gallery_store:
        raise EvoError("Les références de cette illustration ne sont plus disponibles.")
    await ctx.gallery_store.validate(ctx, entries)
    for row in entries:
        source_id = row.get("source_channel_id")
        if source_id and target and int(target) != source_id:
            if not public_history(ctx.guild.get_channel(source_id), ctx.guild):
                raise EvoError("Cette illustration utilise une référence réservée à son salon d’origine.")
