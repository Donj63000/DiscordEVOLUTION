from __future__ import annotations

from dataclasses import dataclass
import re

from utils.channel_resolver import _normalize
from utils.evo_config import EvoError


_MENTIONS = {"membre": r"<@!?([0-9]+)>", "rôle": r"<@&([0-9]+)>", "salon": r"<#([0-9]+)>"}


def identifier(value, kind):
    match = re.fullmatch(_MENTIONS[kind], value)
    if match is None and not re.fullmatch(r"[0-9]+", value):
        if value.startswith(("<@", "<#")):
            raise EvoError(f"La mention ne désigne pas un {kind} valide.")
        return None
    digits = match[1] if match else value
    if len(digits) > 20 or not 0 < int(digits) < 2 ** 64:
        raise EvoError("Identifiant Discord invalide.")
    return int(digits)


def entity_names(item, kind):
    attrs = ("name", "display_name", "global_name", "nick") if kind == "membre" else ("name",)
    return {getattr(item, attr) for attr in attrs if isinstance(getattr(item, attr, None), str)
            and getattr(item, attr)}


def _key(value):
    words = _normalize(value.casefold().replace("œ", "oe").replace("æ", "ae")).split("-")
    return "".join(word[:-1] if len(word) > 3 and word.endswith("s") else word for word in words)


def _distance(left, right, limit):
    if abs(len(left) - len(right)) > limit:
        return limit + 1
    previous = list(range(len(right) + 1))
    before_previous = previous
    for i, a in enumerate(left, 1):
        current = [i] + [limit + 1] * len(right)
        for j in range(max(1, i - limit), min(len(right), i + limit) + 1):
            current[j] = min(current[j - 1] + 1, previous[j] + 1,
                             previous[j - 1] + int(a != right[j - 1]))
            if i > 1 and j > 1 and a == right[j - 2] and left[i - 2] == right[j - 1]:
                current[j] = min(current[j], before_previous[j - 2] + 1)
        if min(current) > limit:
            return limit + 1
        before_previous, previous = previous, current
    return previous[-1]


@dataclass(frozen=True)
class Resolution:
    candidates: tuple
    method: str

    @property
    def selected(self):
        return self.candidates[0] if len(self.candidates) == 1 else None

    @property
    def status(self):
        if self.selected is not None:
            return "resolu"
        return "ambigu" if self.candidates else "introuvable"


def resolve_entities(items, raw, kind):
    items = tuple({item.id: item for item in items}.values())
    query = raw.strip()
    target_id = identifier(query, kind)
    if target_id is not None:
        return Resolution(tuple(item for item in items if item.id == target_id), "id")
    prefix = "#" if kind == "salon" else "@"
    literal = query.removeprefix(prefix).casefold()
    if not literal:
        return Resolution((), "nom")
    names = [(item, {name.removeprefix(prefix).casefold() for name in entity_names(item, kind)})
             for item in items]
    exact = tuple(item for item, aliases in names if literal in aliases)
    if exact and kind != "salon":
        return Resolution(exact, "exact")
    target = _key(literal)
    if not target:
        return Resolution(exact, "exact")
    keys = [(item, {_key(alias) for alias in aliases}) for item, aliases in names]
    normalized = tuple(item for item, aliases in keys if target in aliases)
    if normalized:
        return Resolution(normalized, "exact" if exact == normalized else "normalise")
    if len(target) < 4:
        return Resolution((), "nom")
    scores = []
    for item, aliases in keys:
        score = 0.0
        for alias in aliases:
            length = max(len(target), len(alias))
            limit = 1 if length < 9 else 2
            distance = _distance(target, alias, limit)
            if distance <= limit:
                score = max(score, 1 - distance / length)
        if score >= 0.8:
            scores.append((score, item))
    best = max((score for score, _ in scores), default=0.0)
    return Resolution(tuple(item for score, item in scores if score >= best - 0.08), "approximatif")
