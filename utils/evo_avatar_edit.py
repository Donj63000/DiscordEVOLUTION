"""Je reconnais une retouche explicite de l'avatar Discord dans le message du demandeur."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import re

from utils.evo_avatar import resolve_avatar_member
from utils.evo_config import EvoError
from utils.evo_entity_resolver import entity_names
from utils.evo_routing import _publication_instruction
from utils.evo_safety import clean

log = logging.getLogger(__name__)
_MENTION = re.compile(r"<@!?([0-9]{1,20})>")
_PROFILE = re.compile(
    r"\b(?:(mon|ma|son|sa|ton|ta)\s+)?(?:avatar|(?:image|photo|photographie)\s+"
    r"(?:de\s+)?profil|pdp)(?:\s+discord)?\b", re.I,
)
_CHANGE = (
    r"(?:modifie[rz]?|retouche[rz]?|refais|refaire|transforme[rz]?|"
    r"am[eé]liore[rz]?|recadre[rz]?|d[eé]toure[rz]?|ajoute[rz]?|rajoute[rz]?|"
    r"mets|mettre|remplace[rz]?|change[rz]?|enl[eè]ve[rz]?|retire[rz]?|"
    r"supprime[rz]?|rends|rendre|int[eèé]gre[rz]?|incruste[rz]?)"
)
_START = re.compile(
    r"^(?:(?:salut|bonjour|stp|svp|[ée]vo|peux[- ]tu|pourrais[- ]tu|tu peux|tu pourrais|"
    r"je voudrais|j['’]aimerais|je veux|me|nous)[ ,!?:-]+)*"
    rf"({_CHANGE}|reprends?|reprendre|prends?|prendre|utilise[rz]?|r[eé]cup[eè]re[rz]?)\b", re.I,
)
_OWNER = re.compile(r"^\s+(?:(?:de\s+|d['’]\s*)|(?=<@!?\d+>))", re.I)
_BOUNDARY = re.compile(
    r"[,;:!?()\n]|\s+(?:et|puis|ensuite|avec|pour|en|sur|dans|sans|afin|comme|"
    r"stp|svp|s['’]il|à|par|qui|que|au|aux|version|style|format)\b", re.I,
)
_GAME = re.compile(
    r"\b(?:dofus\s+(?!(?:r[eé]tro|avec|de|du|sur|en|et|dans|pour|[àa])\b)[a-zà-ÿ][\w'-]{1,36}"
    r"|vulbis|tabi|dragoune\s+rose|gelano)\b", re.I,
)
_NAMED_ITEM = re.compile(
    r"\b(?:objet|monture|familier|[ée]quipement)\s+(?:du jeu\s+)?[«“\"]([^»”\"\n]{1,64})[»”\"]", re.I,
)


@dataclass(frozen=True)
class AvatarEdit:
    member_id: int
    prompt: str
    reference: str


def wants_avatar_edit(question: str) -> bool:
    """Je ne déclenche pas de lecture sur une citation, une question ou une simple mention."""
    if not isinstance(question, str) or len(question) > 4000:
        return False
    _, instruction, _ = _publication_instruction(question)
    request = _MENTION.sub(" ", instruction).strip(" \t,")
    if not _PROFILE.search(request) or not _START.match(request):
        return False
    if re.search(r"\b(?:ne|jamais|sans)\s+(?:pas\s+|le\s+|la\s+)?"
                 r"(?:modifi|retouch|utilis|repren|ajout|g[eé]n[eéè]r)", request, re.I):
        return False
    return bool(re.search(rf"\b{_CHANGE}\b", request, re.I))


def _reference(prompt):
    """Je n'envoie à la recherche que le nom de l'objet, jamais le texte de la demande."""
    named = _NAMED_ITEM.search(prompt)
    if named and re.fullmatch(r"[\w'’ -]+", named[1]):
        return named[1].strip()
    match = _GAME.search(prompt)
    if not match:
        return ""
    return "Dofus Vulbis" if match[0].casefold() == "vulbis" else match[0]


def parse_avatar_edit(ctx, question: str) -> AvatarEdit:
    request = clean(question, 4000)
    profiles = list(_PROFILE.finditer(request))
    mentions = set(_MENTION.findall(request))
    if len(mentions) > 1 or len(profiles) != 1 or re.search(r"<@&\d+>", request):
        raise EvoError("Je peux retoucher un seul avatar à la fois. Mentionne un seul membre.")
    profile = profiles[0]
    own = (profile[1] or "").casefold() in {"mon", "ma"}
    suffix = request[profile.end():]
    owner = _OWNER.match(suffix)
    name = ""
    end = profile.end()
    if owner:
        rest = suffix[owner.end():]
        direct = _MENTION.match(rest)
        raw = direct[0] if direct else _BOUNDARY.split(rest, maxsplit=1)[0].strip()
        name = raw.rstrip(".").strip(" «»“”\"")
        end += owner.end() + len(raw)
    if mentions:
        member = resolve_avatar_member(ctx, f"<@{next(iter(mentions))}>")
        aliases = {value.casefold() for value in entity_names(member, "membre")}
        if ((own and member.id != ctx.member.id)
                or name and not _MENTION.fullmatch(name) and name.removeprefix("@").casefold() not in aliases):
            raise EvoError("La mention et le nom de l’avatar ne correspondent pas. Précise un seul membre.")
    elif own:
        member = resolve_avatar_member(ctx, "moi")
    elif name:
        member = resolve_avatar_member(ctx, name)
    else:
        raise EvoError("Quel avatar dois-je retoucher ? Mentionne un membre ou dis « mon avatar ».")
    prompt = _MENTION.sub("", request[:profile.start()] + "avatar Discord fourni" + request[end:]).strip()
    log.debug("evo avatar edit target resolved guild_id=%s own=%s", ctx.guild.id, member.id == ctx.member.id)
    return AvatarEdit(member.id, prompt, _reference(prompt))
