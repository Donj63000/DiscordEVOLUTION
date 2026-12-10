from __future__ import annotations

import json
import re

from utils.dofus_wiki import search_key
from utils.evo_config import EvoError
from utils.evo_routing import is_general_question, is_writing_request
from utils.evo_safety import clean, json_text


def _text(maximum=120):
    return {"type": "string", "maxLength": maximum}


def _schema(name, description, properties):
    return {
        "type": "function", "name": name, "description": description, "strict": True,
        "parameters": {"type": "object", "properties": properties,
                       "required": list(properties), "additionalProperties": False},
    }


_PAGE = {"type": "integer", "minimum": 1, "maximum": 200}
NATIVE_READS = {
    item["name"]: item for item in (
        _schema("membre_discord", "Identité Discord et vrais rôles attribués, indépendamment du profil Dofus. "
                "nom=moi pour le demandeur, nom=bot pour Evo, mention/ID/nom exact sinon. "
                "recherche filtre ses rôles, vide pour tous. "
                "Page 1 au début. Une liste partielle ne prouve aucune absence.",
                {"nom": _text(), "recherche": _text(), "page": _PAGE}),
        _schema("roles_discord", "Rôles réels du serveur, noms et identifiants. recherche vide pour tous, "
                "nom ou ID pour cibler. Lecture disponible aux membres. Première page 1.",
                {"recherche": _text(), "page": _PAGE}),
        _schema("membres_role_discord", "Membres portant un rôle précis, avec effectif vérifié ou limite explicite. "
                "role par nom exact, mention de rôle ou ID. recherche filtre les membres. Première page 1.",
                {"role": _text(), "recherche": _text(), "page": _PAGE}),
        _schema("membres_discord", "Recherche dans les membres Discord actuels, paginée. recherche vide pour tous. "
                "Indique la couverture réelle, ne confonds pas cache incomplet et absence. Première page 1.",
                {"recherche": _text(), "page": _PAGE}),
        _schema("salons_discord", "Salons et catégories accessibles au demandeur et au bot. "
                "Inclut forums et vocaux. recherche vide pour tous, page 1 au début.",
                {"recherche": _text(), "page": _PAGE}),
        _schema("salon_discord", "Détails d'un salon accessible et permissions effectives du demandeur. "
                "salon=ici pour le salon courant, sinon mention/ID/nom exact. Aucun changement de permission.",
                {"salon": _text()}),
        _schema("serveur_discord", "Identité, présentation et effectifs Discord du serveur. "
                "Les données absentes ou approximatives sont explicitement signalées.", {}),
    )
}
_ACTIONS = re.compile(r"\b(?:bannis|bannir|expulse|kick|isole|mute|demute|renomme|verrouille|"
                      r"deverrouille|organise|inscris|annule|attribue|retire|supprime|modifie|"
                      r"cree|ajoute|donne|enleve)\b")


def native_question(question):
    if not isinstance(question, str) or is_writing_request(question):
        return False
    key = search_key(question)
    if is_general_question(question) and not re.search(r"\b(?:discord|guilde|serveur|mes roles|mon role)\b", key):
        return False
    scope = re.search(r"\b(?:discord|serveur|guilde|didi)\b", key)
    details = re.search(r"\b(?:donnees|infos?|informations?|analyse|statistiques?|etat|presentation|"
                        r"identite|proprietaire|effectif|nom|description|creation)\b", key)
    return bool(scope and details or re.search(r"\b(?:roles?|permissions?|staff|moderateurs?|administrateurs?|"
                          r"salons?|canaux|canal|categories?|forums?)\b", key)
                or re.search(r"\b(?:membres?|effectif|identifiant)\b.*\b(?:discord|serveur|guilde)\b", key))


def _trim_target(value):
    value = value.strip().strip('"«»“”').strip()
    value = re.split(r"\s+(?:sur|dans)\s+(?:le |la |notre |ce |cette )?(?:discord|serveur|guilde)\b",
                     value, maxsplit=1, flags=re.I)[0]
    value = re.sub(r"\s+(?:stp|svp|s.il te pla[îi]t)\s*$", "", value, flags=re.I)
    return value.strip(" ?!.\"«»“”")[:120]


def native_plan(question, cursor=None):
    if (not isinstance(question, str) or is_writing_request(question)
            or question.lstrip().startswith(('"', "'", "«", ">", "`"))):
        return None
    key = search_key(question)
    if _ACTIONS.search(key):
        return None
    clauses = re.split(r"\b(?:et|puis|ensuite|ainsi que)\b", key)
    if (len(re.findall(r"<@!?[0-9]+>", question)) > 1
            or "discord.com/channels/" in question or "discordapp.com/channels/" in question
            or len(clauses) > 1 and clauses[0].strip() and any(
                re.search(r"\b(?:roles?|membres?|staff|salons?|canaux|permissions?|droits|messages?|"
                          r"lis|lire|consulte|cherche|recherche|retrouve|resume|analyse)\b", clause)
                for clause in clauses[1:])):
        return None
    cursor = cursor if isinstance(cursor, dict) else {}
    previous_name = cursor.get("outil")
    previous = cursor.get("parametres", {})
    if previous_name in NATIVE_READS and isinstance(previous, dict):
        page = re.fullmatch(r"(?:la )?(?:page )?(\d{1,3})(?: stp| svp)?", key)
        following = re.fullmatch(r"(?:et )?(?:la )?(?:suite|page suivante|continue|continuer|continue la liste|les autres)(?: stp| svp)?", key)
        if "page" in previous and (page or following):
            target_page = int(page[1]) if page else previous["page"] + 1
            if not 1 <= target_page <= 200:
                raise EvoError("Choisis une page entre 1 et 200.")
            return previous_name, {**previous, "page": target_page}
        member = re.search(r"<@!?([0-9]+)>", question)
        if previous_name == "membre_discord" and member and re.search(r"\b(?:siens|siennes|lui|elle|roles?)\b", key):
            return "membre_discord", {"nom": member[1], "recherche": "", "page": 1}
        if previous_name == "membre_discord" and re.fullmatch(r"(?:et )?(?:moi|les miens|mes roles)", key):
            return "membre_discord", {"nom": "moi", "recherche": "", "page": 1}
    if not native_question(question):
        return None
    member = re.search(r"<@!?([0-9]+)>", question)
    own_roles = re.search(r"\b(?:mes roles|mon role|quels? roles? (?:ai je|j ai)|roles? (?:qui me|que j ai))\b", key)
    check_role = re.search(r"\b(?:j.ai|ai.je|je poss[eè]de|je porte)\s+(?:le |ce |un )?r[oô]le\s+(.+)", question, re.I)
    if check_role:
        return "membre_discord", {"nom": "moi", "recherche": _trim_target(check_role[1]), "page": 1}
    if own_roles:
        return "membre_discord", {"nom": "moi", "recherche": "", "page": 1}
    if re.search(r"\b(?:tes roles|ton role|roles? (?:du bot|d evo|as tu|tu as))\b", key):
        return "membre_discord", {"nom": "bot", "recherche": "", "page": 1}
    if member and re.search(r"\broles?\b", key):
        return "membre_discord", {"nom": member[1], "recherche": "", "page": 1}
    role_members = re.search(r"\b(?:qui|combien|membres?|personnes?|liste).{0,55}\br[oô]le\s+(.+)", question, re.I)
    if role_members:
        return "membres_role_discord", {"role": _trim_target(role_members[1]), "recherche": "", "page": 1}
    if re.fullmatch(r"(?:combien (?:de |du )?|qui (?:est|sont) (?:dans le |dans la |du |le )?)(?:staff|moderateurs?|administrateurs?)(?: ici| sur le serveur)?", key):
        role = "Staff" if "staff" in key else "Modérateur" if "moderateur" in key else "Administrateur"
        return "membres_role_discord", {"role": role, "recherche": "", "page": 1}
    named_roles = re.search(r"\br[oô]les?\s+(?:de|d[’'])\s*(.+)", question, re.I)
    if named_roles and not re.search(r"\b(?:guilde|serveur|discord|cette|notre|la guilde|du serveur)\b", search_key(named_roles[1])):
        return "membre_discord", {"nom": _trim_target(named_roles[1]), "recherche": "", "page": 1}
    if re.search(r"\b(?:liste|liste moi|liste des|quels sont les|tous les) roles\b", key):
        return "roles_discord", {"recherche": "", "page": 1}
    if re.search(r"\b(?:mes|quelles|quels|tes) (?:permissions|droits)\b", key) and not member:
        channel = re.search(r"<#([0-9]+)>", question)
        if "tes permissions" not in key and "tes droits" not in key:
            return "salon_discord", {"salon": channel[1] if channel else "ici"}
    if re.search(r"\b(?:liste|liste des|liste moi les|quels sont les|tous les) (?:salons|canaux|categories)\b", key):
        return "salons_discord", {"recherche": "", "page": 1}
    return None


async def read_native(ctx, name, params):
    from utils import evo_discord_info

    functions = {
        "membre_discord": evo_discord_info.member_info,
        "roles_discord": evo_discord_info.roles_info,
        "membres_role_discord": evo_discord_info.role_members,
        "membres_discord": evo_discord_info.members_info,
        "salons_discord": evo_discord_info.channels_info,
        "salon_discord": evo_discord_info.channel_info,
        "serveur_discord": evo_discord_info.guild_info,
    }
    if name not in functions:
        raise EvoError("Lecture Discord non disponible.")
    await ctx.ensure_access()
    result = await functions[name](ctx, **params)
    await ctx.ensure_access()
    return result


def encode_native(value):
    if not isinstance(value, dict):
        raise EvoError("Réponse Discord inexploitable.")
    if len(json_text(value).encode("utf-8")) > 24000:
        raise EvoError("Cette page Discord est trop volumineuse. Précise le membre, le rôle ou le salon.")
    return value


def remember_native(evidence):
    for item in reversed(evidence):
        name, result = item.get("outil"), item.get("resultat")
        if name not in NATIVE_READS or not isinstance(result, dict) or result.get("erreur") or result.get("a_preciser"):
            continue
        try:
            params = json.loads(item["parametres"])
        except (ValueError, KeyError, TypeError):
            continue
        if name == "membre_discord" and str(result.get("id", "")).isdigit():
            params["nom"] = str(result["id"])
        role = result.get("role")
        if name == "membres_role_discord" and isinstance(role, dict) and str(role.get("id", "")).isdigit():
            params["role"] = str(role["id"])
        return {"outil": name, "parametres": params}
    return {}


def native_footer(evidence):
    lines = []
    for item in evidence:
        if item.get("outil") not in NATIVE_READS:
            continue
        result = item.get("resultat", {})
        if result.get("suite"):
            page = result.get("page", 1)
            lines.append(f"Page {page}. Dis « suite » pour poursuivre cette liste.")
        if result.get("verification_complete") is False:
            lines.append("Lecture Discord partielle. Les données manquantes ne prouvent pas une absence.")
        if result.get("cache_utilise"):
            lines.append("Données du cache. Leur état actuel n'a pas pu être entièrement revérifié.")
    return "\n".join(dict.fromkeys(clean(line, 200) for line in lines))
