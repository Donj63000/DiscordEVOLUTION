from utils.evo_safety import parse_arguments


AVATAR_TOOL = "recuperer_avatar_discord"
DOMAINS = {
    "discord": {"membre_discord", "membres_discord", "roles_discord", "membres_role_discord",
                "salons_discord", "salon_discord", "serveur_discord", "membres_ecriture_discord"},
    "discussions": {"actualites_discord", "rechercher_messages_discord", "lire_message_discord",
                    "plan_discord", "annonces_discord", "conversation_salon"},
    "sorties": {"activites", "activites_serveur", "inscriptions_activite", "commande_sortie",
                "creer_activite", "inscrire_activite", "desinscrire_activite"},
    "guilde_et_profils_dofus": {"guilde", "connaissances_guilde", "membre", "artisans", "liste_metiers",
                                 "definir_mon_metier", "supprimer_mon_metier"},
    "jeu_et_equipements": {"fiche_objet", "sources_drop", "recette", "monstre", "chercher_equipements",
                           "proposer_stuff", "analyser_stuff", "comparer_objets"},
    "forgemagie": {"guide_fm", "ma_session_fm", "poser_rune", "candidats_exo"},
    "commandes": {"commande_discord", "commande_native", "aide_bot", "catalogue_commandes"},
    "recherche_web": {"consulter_site", "rechercher_web"},
    "images": {"creer_image", "associer_visuel", AVATAR_TOOL, "rechercher_personnage_visuel",
               "rechercher_visuels_guilde", "rechercher_reference_jeu"},
    "publication": {"preparer_publication", "associer_visuel"},
}
DISCOVER = "decouvrir_outils"
PLAN_PUBLICATION = {
    "type": "function", "name": "preparer_publication", "strict": True,
    "description": "L'auteur demande de communiquer quelque chose dans un salon. Prépare la lecture "
                   "publique nécessaire et un aperçu à confirmer. salon, source et role sont des extraits "
                   "littéraux de sa demande. source est la partie nécessitant une consultation, role est le "
                   "nom du rôle si ses membres ou son effectif sont demandés. Chaîne vide sinon.",
    "parameters": {"type": "object", "additionalProperties": False, "properties": {
        "salon": {"type": "string", "maxLength": 120}, "source": {"type": "string", "maxLength": 1000},
        "role": {"type": "string", "maxLength": 120},
    }, "required": ["salon", "source", "role"]},
}
ATTACH_VISUAL = {
    "type": "function", "name": "associer_visuel", "strict": True,
    "description": "Associe le visuel explicitement demandé à la prochaine annonce ou sortie. "
                   "Reprends une affiche existante quand le membre la désigne. Termine ensuite la préparation.",
    "parameters": {"type": "object", "additionalProperties": False, "properties": {
        "operation": {"type": "string", "enum": ["publication", "activite"]},
        "source": {"type": "string", "enum": ["generer", "reprendre"]},
        "prompt": {"type": "string", "maxLength": 1200},
    }, "required": ["operation", "source", "prompt"]},
}


def capabilities(schemas):
    domains = {group: sorted(names & schemas.keys()) for group, names in DOMAINS.items()}
    domains["administration"] = sorted(n for n in schemas if n.startswith("admin_") or n == "etat_discord")
    domains["builds"] = sorted(n for n in schemas if n.startswith("build_"))
    domains["autres_outils"] = sorted(schemas.keys() - {"demander_precision"} - set().union(*domains.values()))
    return {group: names for group, names in domains.items() if names}


def discovery_schema(domains):
    return {
        "type": "function", "name": DISCOVER, "strict": True,
        "description": "Ouvre les outils autorisés d'un domaine selon le sens de la demande, "
                       "même sans terme exact. Discord concerne les vrais membres, rôles, salons et droits. "
                       "Réserve ce tour à la découverte. Attends les résultats avant d'appeler les outils.",
        "parameters": {"type": "object", "properties": {
            "domaine": {"type": "string", "enum": list(domains)},
        }, "required": ["domaine"], "additionalProperties": False},
    }


def discover(call, schema, domains):
    group = parse_arguments(call.get("arguments"), schema["parameters"])["domaine"]
    return domains[group]
