"""Routage local des demandes de rédaction, sans appel IA ni accès aux données."""
from __future__ import annotations

import re
import unicodedata


def _words(value: str) -> str:
    value = "".join(char for char in unicodedata.normalize("NFKD", value.casefold())
                    if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", value).strip()


_POLITE = (r"^(?:(?:bonjour|salut|evo|stp|svp|s il te plait) )*"
           r"(?:(?:peux tu|tu peux|pourrais tu|tu pourrais|je veux que tu) )?"
           r"(?:(?:me|m) )?")
_TRANSFORM = re.compile(_POLITE + r"(?:reformule|reformuler|reecris|reecrire|"
                        r"corrige|corriger|traduis|traduire|raccourcis|raccourcir|"
                        r"resume|resumer|synthetise|synthetiser)\b")
_TEXT = r"(?:message|texte|annonce|poeme|lettre|paragraphe|phrase|brouillon|email|mail|sms|blague|slogan|code|script)"
_DRAFT = re.compile(_POLITE + r"(?:redige|rediger|ecris|ecrire|cree|creer|compose|composer) "
                    r"(?:(?:moi|nous) )?(?:(?:un|une|le|la|mon|ma|notre|ce|cette) )?" + _TEXT + r"\b")
_VISUAL = re.compile(_POLITE + r"(?:creer?|generer?|dessiner?|illustrer?) "
                     r"(?:(?:moi|nous) )?(?:(?:une?|le|la|l|mon|ma|notre|ce|cette) )?"
                     r"(?:image|photo|affiche|illustration|visuel|poster|banniere)\b")
_EDIT = re.compile(_POLITE + r"(?:ajoute|ajouter|supprime|supprimer|retire|retirer|"
                   r"enleve|enlever|ameliore|ameliorer|rends|rendre)\b")
_LOOKUP = re.compile(
    r"\b(?:cherche|chercher|recherche|rechercher|verifie|verifier|consulte|consulter|"
    r"recupere|recuperer|internet|web|actualites?|bilan|calendrier|annuaire|"
    r"historique|logs?|salon|canal|actuel|actuellement|prix|tarifs?|horaires?|statistiques|"
    r"liste|nombre|bonus|jets?|taux|drops?|recettes?)\b|"
    r"\bartisans? disponibles?\b|"
    r"\b(?:derniers?|recents?|precedents?) messages?\b|"
    r"\b(?:regles?|reglement|histoire|membres?|metiers?) (?:de |du |de la |de notre )?(?:guilde|serveur)\b|"
    r"\b(?:nos |les )?(?:prochaines?|dernieres?) (?:sorties?|activites?|mises? a jour)\b|"
    r"\b(?:a partir|d apres|en utilisant) (?:des |les |nos )?(?:donnees|messages|activites|sorties)\b"
)
_ALSO_ACT = re.compile(
    r"\b(?:puis|ensuite|et) (?:publie|publier|envoie|envoyer|inscris|inscrire|"
    r"desinscris|desinscrire|(?:cree|creer|supprime|supprimer) (?:une? )?activite|"
    r"(?:ajoute|retire|supprime) mon metier)\b"
)


def _publication_instruction(question: str) -> tuple[str, str, dict[int, str]]:
    request = re.sub(r"^\s*(?:salut\s+|bonjour\s+)?evo\s*[:,]\s*", "", question, flags=re.I)
    visible = list(request)
    quoted = {}
    position = 0
    while position < len(request):
        character = request[position]
        single_quote = character == "'" and (position == 0 or not request[position - 1].isalnum())
        if character in {'"', '«', '“', '‘', '`'} or single_quote:
            closing = {'"': '"', '«': '»', '“': '”', '‘': '’', '`': '`', "'": "'"}[character]
            ending = re.search(r"'(?=\s|$|[.,;:!?])", request[position + 1:]) if single_quote else None
            end = (position + 1 + ending.start() if ending else -1) if single_quote else request.find(closing, position + 1)
            if end < 0:
                visible[position:] = ' ' * (len(request) - position)
                break
            quoted[position] = request[position + 1:end]
            visible[position:end + 1] = ' ' * (end + 1 - position)
            visible[position] = '\ufffc'
            position = end + 1
            continue
        if character == '\n' or character == ':' and not (
            position and request[position - 1].isdigit() and request[position + 1:position + 2].isdigit()
            or request[position + 1:position + 3] == '//'
        ):
            visible[position:] = ' ' * (len(request) - position)
            break
        position += 1
    return request, ''.join(visible), quoted


def _publication_header(instruction: str) -> str:
    verb = re.search(r"\b(?:publie[rz]?|publiez|poste[rz]?|postez|envoie|envoyer|envoyez|annonce[rz]?|"
                     r"r[eé]dige[rz]?|[eé]cris|[eé]crire|cr[eé]e[rz]?|g[eé]n[eè]re[rz]?|"
                     r"dessine[rz]?|illustre[rz]?|compose[rz]?)\b", instruction, re.I)
    if verb:
        body = re.search(r"\b(?:(?:pour|afin de)\s+(?:dire|annoncer|expliquer|informer|pr[eé]venir|pr[eé]senter)|"
                         r"disant|annon[çc]ant|que|qui|dans lequel|dans laquelle|avec le texte)\b",
                         instruction[verb.end():], re.I)
        if body:
            cut = verb.end() + body.start()
            end = len(instruction)
            if _VISUAL.match(_words(instruction[:cut])):
                action = re.search(r"\b(?:et|puis|ensuite)\s+(?:publie[rz]?|poste[rz]?|"
                                   r"envoie|envoyer|envoyez)\b", instruction[cut:], re.I)
                if action:
                    end = cut + action.start()
            instruction = instruction[:cut] + ' ' * (end - cut) + instruction[end:]
    return instruction


def semantic_publication_args(request, params):
    from utils.evo_config import EvoError

    _, instruction, _ = _publication_instruction(request)
    if (request.lstrip().startswith(('"', "'", '«', '“', '‘', '>', '`'))
            or re.search(r"\b(?:brouillon|sans publier|ne publie pas|ne poste pas|en mp|en privé)\b",
                         instruction, re.I)):
        raise EvoError("Cette demande ne permet pas de préparer une publication.")
    for key in ("salon", "source", "role"):
        value = params[key].strip()
        if value and not re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", instruction, re.I):
            raise EvoError("La destination et les sources doivent venir de ta demande actuelle.")
    target = params["salon"].strip()
    if target:
        mentions = set(re.findall(r"<#[0-9]{1,20}>|(?<!\w)#[\w-]+", instruction))
        if len(mentions) > 1 or mentions and target not in mentions and "#" + target not in mentions:
            raise EvoError("Précise un seul salon de destination.")
    return target, params["source"].strip(), params["role"].strip()


def publication_target(question: str) -> str | None:
    if not isinstance(question, str) or not question.strip() or question.lstrip().startswith(('"', "'", '«', '“', '‘', '>', '`')):
        return None
    request, instruction, quoted = _publication_instruction(question)
    key = _words(instruction)
    key = re.sub(r"^est ce que ", "", key)
    publication = r"(?:publie|publier|publiez|poste|poster|postez|envoie|envoyer|envoyez)"
    direct = re.match(_POLITE + r"(?:(?:puis|ensuite|et) )?" + publication + r"\b", key)
    chained = re.search(r"\b(?:puis|ensuite|et) " + publication + r"\b", key)
    drafting = _DRAFT.match(key) or re.match(_POLITE + r"(?:ecris|ecrire|redige|rediger) (?:dans|sur|a)\b", key)
    if not (direct or chained or drafting):
        return None
    if (re.search(r"\b(?:brouillon|sans (?:le |la |les |l )?(?:publier|poster|envoyer)|"
                  r"ne pas (?:le |la |les |l )?(?:publier|poster|envoyer))\b", key)
            or re.search(r"\bne (?:le |la |les |l |me |nous )?" + publication + r" (?:pas|jamais|plus)\b", key)):
        return None
    instruction = _publication_header(instruction)
    if direct and re.search(r"\b(?:en mp|en prive|par mp|par message prive|en message prive|en messages prives)\b", _words(instruction)):
        destinations = re.search(r"\b(?:dans|sur)\s+(?:(?:le|ce|notre)\s+)?(?:salon|canal)\b|<#\d+>|(?<!\w)#[\w-]+", instruction, re.I)
        if not destinations:
            return None
    head = _words(re.split(r"\b(?:dans|sur|à|a)\b", instruction, maxsplit=1, flags=re.I)[0])
    if (re.search(r"\b(?:fichiers?|videos?|documents?|pdf)\b", head)
            and not re.search(r"\b(?:messages?|textes?|annonces?|brouillons?|traductions?)\b", head)):
        return None
    targets = []
    destination = re.compile(r"\b(dans|sur|à|a)\s+(?:(?:le|ce|notre|un)\s+)?(?:(salon|canal|channel|fil)\s+)?", re.I)
    for match in destination.finditer(instruction):
        suffix = request[match.end():]
        masked_suffix = instruction[match.end():]
        offset = len(suffix) - len(suffix.lstrip())
        start = match.end() + offset
        raw = suffix.lstrip()
        marked = re.match(r"(<#[0-9]{1,20}>|#[^\s,;:!?<>]+|[0-9]{15,20})(?![0-9])", raw)
        if marked:
            target = marked[1].rstrip('.!?')
        elif start in quoted:
            target = quoted[start].strip()
        else:
            candidate = masked_suffix.strip()
            candidate = re.split(r"\s+(?:pour|afin|avec|disant|annonçant|annoncant|que|qui|dont|stp|svp|"
                                 r"s['’]il|et|puis|ensuite|sur\s+(?:le|notre)\s+serveur)\b|[,.!?;:]",
                                 candidate, maxsplit=1, flags=re.I)[0]
            target = candidate.strip()
        if not target and re.search(r"\bce (?:salon|canal|fil)\b", _words(match[0])):
            target = 'ici'
        if not target:
            continue
        if _words(target) in {'ici', 'ce salon', 'ce canal', 'cette conversation', 'ce fil'}:
            target = 'ici'
        if not match[2] and not marked and match[1].casefold() in {'sur', 'à', 'a'}:
            continue
        if (len(target) > 120 or re.search(r"[@<>\r\n]", target) and not re.fullmatch(r"<#[0-9]{1,20}>", target)
                or re.match(r"^(?:un |une |le |la |les |l |mon |ma |mes |ton |ta |tes |quel|lequel|laquelle|"
                            r"lesquels|lesquelles|mp\b|prive\b|style\b|format\b|ton\b|langue\b)", _words(target))):
            continue
        if target not in targets:
            targets.append(target)
    if direct and re.search(r"\bici\b", key) and not targets:
        targets.append('ici')
    outside_mentions = set(re.findall(r"<#[0-9]{1,20}>|(?<!\w)#[^\s,;:!?<>]+", instruction))
    if len(targets) > 1 or len(outside_mentions) > 1:
        return ''
    if targets:
        if re.search(r"\b(?:dans|sur)\b.+\bet\s+(?!publie\b|poste\b|envoie\b)[\w#<]", instruction, re.I):
            return ''
        return targets[0]
    if direct and re.search(r"\benvoie(?:r|z)?\b.*\b(?:a|aux)\b", key):
        return None
    return '' if direct or chained else None


def publication_read_request(question: str) -> str | None:
    target = publication_target(question)
    if target is None:
        return None
    request, instruction, quoted = _publication_instruction(question)
    instruction = _publication_header(instruction)
    publication = r"(?:publie[rz]?|publiez|poste[rz]?|postez|envoie|envoyer|envoyez)"
    chained = re.search(r"\b(?:puis|ensuite|et)\s+" + publication + r"\b", instruction, re.I)
    if chained:
        start, end = 0, chained.start()
    else:
        verb = re.search(r"\b" + publication + r"\b", instruction, re.I)
        if not verb:
            return None
        start, end = verb.end(), len(instruction.rstrip())
        destination = re.compile(r"\b(?:dans|sur|à|a)\s+(?:(?:le|ce|notre|un)\s+)?(?:(?:salon|canal|channel|fil)\s+)?", re.I)
        for match in destination.finditer(instruction, start):
            suffix = request[match.end():]
            position = match.end() + len(suffix) - len(suffix.lstrip())
            raw = quoted.get(position, suffix.lstrip())
            if target and (re.match(re.escape(target) + r"(?![\w-])", raw, re.I)
                           or target == 'ici' and re.search(r"\b(?:ici|ce salon|ce canal|ce fil|cette conversation)\b",
                                                          _words(match[0] + raw))):
                end = match.start()
                break
    key = _words(instruction[start:end])
    lookup = re.search(
        r"\b(?:derniers?|dernieres?|recents?|recentes?) (?:messages?|discussions?|conversations?|sorties?|activites?|evenements?|annonces?)\b|"
        r"\b(?:historique|logs?|statistiques|calendrier|annuaire)\b|"
        r"\b(?:mes|tes|ses|nos|vos|leurs) (?:roles?|permissions?|droits?|metiers?|sorties?|activites?|inscriptions?)\b|"
        r"\b(?:liste|nombre|classement|bilan|recapitulatif|resume|synthese|point)\b.*\b(?:membres?|roles?|permissions?|droits?|"
        r"discussions?|messages?|conversations?|sorties?|activites?|evenements?|inscriptions?|metiers?|anniversaires?|absences?)\b|"
        r"\b(?:messages?|discussions?|conversations?|sorties?|activites?|evenements?) (?:de |du |des )?(?:serveur|guilde|hier|aujourd hui|cette semaine)\b",
        key,
    )
    query = re.match(_POLITE + r"(?:cherche|chercher|recherche|rechercher|verifie|verifier|consulte|consulter|"
                     r"recupere|recuperer|lis|lire|parcours|parcourir|inspecte|inspecter|regarde|regarder|"
                     r"liste|lister|quels?|quelles?|qui|combien)\b", key)
    mutation = chained and re.match(_POLITE + r"(?:cree|creer|annule|annuler|modifie|modifier|supprime|supprimer|"
                                    r"retire|retirer|ajoute|ajouter|renomme|renommer|attribue|attribuer|"
                                    r"bannis|bannir|exclus|exclure|expulse|expulser|organise|organiser|inscris|inscrire)\b", key)
    if not (lookup or query or mutation and not _VISUAL.match(key)
            and not is_writing_request(request[start:end])):
        return None
    return request[start:end].strip(" \t\r\n,;.!?") or None


def is_writing_request(question: str) -> bool:
    """Je sépare un texte à transformer d'une lecture ou action réellement demandée.

    Le contenu après « : » ou un guillemet est du texte à traiter. Ses mots
    « guilde », « inscris » ou « feu » n'autorisent ni outil ni changement de profil.
    En cas de récupération de faits ou de demande mixte, la boucle habituelle
    conserve ses outils et ses contrôles d'autorisation.
    """
    if not isinstance(question, str) or question.lstrip().startswith(('"', "'", "«", ">", "`")):
        return False
    if publication_target(question) is not None:
        return False
    # Un vocatif n'est pas le début d'un texte fourni.
    request = re.sub(r"^\s*(?:salut\s+|bonjour\s+)?evo\s*[:,]\s*", "", question, flags=re.I)
    boundary = re.search(r'(?<!\d):(?!\d|//)|[\n«“"]', request)
    instruction = request[:boundary.start()] if boundary else request
    if boundary and boundary.group() in {'"', "«", "“"}:
        closing = {'"': '"', "«": "»", "“": "”"}[boundary.group()]
        end = request.find(closing, boundary.end())
        if end >= 0:
            # Une action demandée APRÈS la citation reste une instruction. Les
            # deux-points d'une heure ou d'une URL ne commencent pas un brouillon.
            instruction += " " + request[end + 1:]
    key = _words(instruction)
    if (re.search(r"\b(?:supprime|efface|retire|epingle|desepingle)\b.*\bmessage\b", key)
            and re.search(r"discord\.com/channels/|\b\d{15,20}\b", request)):
        return False
    if _LOOKUP.search(key) or _ALSO_ACT.search(key):
        return False
    transformation = _TRANSFORM.match(key)
    if transformation:
        target = key[transformation.end():].strip()
        return bool(not target or re.search(r"\b" + _TEXT + r"s?\b", target)
                    or re.match(r"^(?:ca|cela|ceci|le tout|la reponse|ta reponse|tes propos|"
                                r"les fautes|mes fautes|en (?:anglais|francais|espagnol|allemand)|"
                                r"plus (?:court|long|simple))\b", target)
                    or len(instruction) < len(request))
    if _DRAFT.match(key):
        return True
    return bool(_EDIT.match(key) and re.search(r"\b" + _TEXT + r"s?\b", key))


def is_writing_followup(question: str) -> bool:
    """Suivis textuels courts, uniquement après un tour de rédaction réussi."""
    key = re.sub(r" (?:stp|svp|s il te plait)$", "", _words(question))
    return bool(re.fullmatch(
        r"(?:(?:le|la) (?:premier|premiere|deuxieme|second|seconde|troisieme)|"
        r"(?:en |une |la )?version (?:courte|longue|simple)|"
        r"(?:fais |en |une version )?(?:plus|moins) (?:court|courte|long|longue|"
        r"formel|formelle|familier|familiere|chaleureux|chaleureuse|detaille|detaillee)|"
        r"(?:avec|sans) (?:des |les )?emojis?|"
        r"(?:ajoute|retire|supprime|enleve) (?:des |les )?emojis?|"
        r"(?:change|modifie|refais) (?:le |la |l )?(?:fin|debut|titre|introduction|conclusion))", key,
    ))


def is_general_question(question: str) -> bool:
    """Quelques sujets généraux explicites évitent le catalogue Dofus complet.

    Un nom inconnu seul reste ambigu : le repli habituel conserve alors les
    recherches de membre/objet. Cette liste réduit l'entrée, jamais les droits.
    """
    key = _words(question)
    return bool(re.search(
        r"\b(?:programmation|python|javascript|typescript|rust|sql|algorithmes?|"
        r"decorateurs?|recursivite|variables?|mathematiques|fractions?)\b|"
        r"\b(?:combien (?:fait|font)|calcule|calculer) \d", key,
    ))
