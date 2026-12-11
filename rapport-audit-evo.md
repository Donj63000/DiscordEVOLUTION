# DiscordEVOLUTION — Audit du routage d’Evo

**11 décembre 2026.** Le correctif est appliqué au projet local et livré dans [discordevolution-evo-routing.patch](discordevolution-evo-routing.patch). Il est basé sur la révision `96cba85044c77aa428038badbb3aacf566ecebcd`, identique à la tête de `origin/main` au moment de la vérification. La qualification utilise de vrais gestionnaires Python et des objets discord.py avec des transports Discord, OpenAI et image simulés.

## Reproduction du défaut

Sur la révision d’origine, le test donne au serveur un rôle **Vétéran** et un membre **Alex**. Il pose « Fais-moi la liste des membres Vétérans » à `EvoAgent.answer`. Le transport de test choisit la lecture des membres si le schéma est offert et demande une capture sinon. Avant correction, l’assertion exigeant un appel à `membres_role_discord` échoue. Aucune lecture des rôles ni des adhésions n’a lieu. En appelant directement le lecteur d’origine, « Vétéran » renvoie Alex et « Vétérans » ne résout pas le rôle.

Trois défauts se cumulaient. La détection des questions natives ignorait cette formulation. Le catalogue filtré par mots-clés pouvait ensuite cacher le lecteur nécessaire. Enfin, la comparaison des noms dans le lecteur ne tolérait pas cette variation de nombre. Aujourd’hui le même test vérifie l’outil réellement exécuté, la lecture des adhésions et la réponse contenant **Vétéran**, **1** et **Alex**. Ces noms sont des données de test.

## Corrections et preuves

| Chaîne | Comportement vérifié |
|---|---|
| Compréhension et choix des outils | Une lecture certaine peut être résolue localement. Le modèle peut découvrir les familles autorisées, consulter les outils du domaine choisi et réutiliser un identifiant obtenu au tour précédent. Un test demande qui « s’occupe de nous ici », lit le rôle Staff puis transmet l’ID retourné au lecteur d’adhésions. Une lecture sans rapport avec le rôle demandé ne débloque pas la publication de la liste. |
| Données Discord | Lecteurs dédiés pour profils et membres Discord, rôles, salons et catégories, permissions effectives, messages et annonces autorisés, serveur, activités et inscriptions. Le registre de personnages et métiers Dofus a son propre domaine. Les listes et comptages natifs gérés sont rendus en Python, avec page, total vérifié ou portée partielle. Le code distingue un rôle trouvé mais vide, une absence vérifiée, une ambiguïté et un cache incomplet. |
| Résolution des cibles | Identifiants et mentions typées, noms et alias, accents, pluriel, décorations et distance d’édition bornée. Plusieurs candidats plausibles conduisent à une demande de précision. La modération par nom exige une liste complète, et une cible donnée par ID peut être relue directement sur Discord. |
| Fonctions du bot | Le catalogue est construit à partir des commandes enregistrées et des adaptateurs autorisés. Les formulaires interactifs, parcours en MP et commandes Staff conservent leurs gestionnaires natifs. Le test d’inventaire vérifie la couverture des routes enregistrées, y compris les extensions Evo et enquête. La vérification de lien traite uniquement une URL fournie par le demandeur. |
| Images, annonces et sorties | Un relais d’image seule reprend les octets sans appel OpenAI. Pour une demande composée, l’image accompagne l’aperçu puis l’envoi après confirmation. L’archive d’une affiche d’activité est identifiée, épinglée et vérifiée dans `#console`. La reconstruction revérifie les droits et l’intégrité du fichier. |
| Exécution et confidentialité | L’aperçu lie l’auteur, le salon, le contenu et l’affiche. Les droits, les sources et, pour une liste de rôle à publier, la composition du rôle sont revérifiés. Un historique devenu privé interdit la republication. Le bouton **Détails** est réservé à l’auteur et expose les outils choisis, les appels et leurs résultats. Un résultat incertain ou partiel conserve les liens déjà confirmés. |
| Budget et défaillances | Les parcours utilisent les plafonds de générations et d’outils, le registre durable et les délais du bot. Une réservation de rédaction jamais soumise peut être libérée. Les tests couvrent un budget épuisé, un résultat d’API partiel, une permission révoquée, une modification concurrente et une confirmation répétée. |

Les douze formulations demandées sont présentes dans les tests. Le scénario PvP complet part d’une mention, vérifie la lecture d’Alex avant la génération de l’affiche, compare le texte et les octets de l’aperçu à ceux envoyés dans `#organisation`, puis contrôle le lien renvoyé. Deux confirmations donnent **un seul envoi**. Une perte de droits, une modification du rôle ou l’absence de reçu empêchent le compte rendu de succès complet.

## Coût du routage

Mesure hors ligne en contexte Staff privé avec 84 routes et 96 éléments Slash enregistrés. Les tailles ci-dessous portent sur le JSON UTF-8 des schémas du premier appel. La destination est le serveur simulé dans tous les cas.

| Demande | Avant | Après, rôle connu du cache | Après, rôle présent uniquement dans la réponse API |
|---|---:|---:|---:|
| Fais-moi la liste des membres Vétérans | 19 schémas, 11 818 octets | 0 appel GPT | 1 appel, 16 schémas, 7 040 octets |
| Qui sont les vétérans ? | 44 schémas, 22 990 octets | 0 appel GPT | 1 appel, 17 schémas, 7 474 octets |

Dans les deux parcours corrigés, les adhésions sont lues sur Discord. Aucun coût fournisseur ni temps de réponse de production n’a été mesuré.

## Qualification

Python 3.11.9, discord.py 2.7.1, pytest 8.3.5. Les dépendances de `requirements.txt` ont été installées dans un environnement isolé. `pip check` réussit. La compilation explicite porte sur **338 fichiers Python** dans chaque copie. La suite utilise la règle de CI `-W error::pytest.PytestDeprecationWarning`.

| Suite complète | Réussis | Échecs / erreurs | Ignorés | Avertissements | Durée |
|---|---:|---:|---:|---:|---:|
| Implémentation finale | 4 844 | 0 / 0 | 1 | 73 | 104,64 s |
| Copie propre après application du patch | 4 844 | 0 / 0 | 1 | 73 | 100,33 s |

Les deux rapports JUnit contiennent exactement les mêmes identifiants de tests. Les avertissements incluent les dépréciations de discord.py et de `audioop`. Aucune dépense OpenAI et aucune publication sur un serveur Discord réel n’ont été nécessaires pour cette vérification.

Le patch couvre **45 fichiers** et mesure **325 744 octets**. Son SHA-256 est `ca7a0e24a2cbc55669a20cac1e70f76b6b013b4e7f80abd8fe60341603dfce39`. Sur une copie indépendante au commit de base, `git apply --check --whitespace=error` puis `git apply --whitespace=error` ont réussi. Les 45 fichiers reconstruits, les fichiers de l’implémentation testée et ceux du projet de travail concordent après normalisation des fins de ligne Git. Les quatre fichiers déjà modifiés localement dans le chantier Build sont hors du patch.

Le test historique de `cogs.organisation` s’ignore volontairement à l’import, ce parcours ayant été retiré du projet. Le formulaire de l’actuel `organisation.py` est couvert. La qualification initiale a également révélé une simulation de messages d’activité dont l’ordre dépendait de l’horloge et de l’adresse mémoire. Elle utilise désormais des identifiants Discord ordonnés et une heure contrôlée. Le test d’intégration de forge qui crée un lien physique Windows a été exécuté hors du bac à sable.

## Fichiers modifiés

| Périmètre | Fichiers |
|---|---|
| Entrées et parcours du bot | `evo.py`, `activite.py`, `job.py`, `organisation.py`, `cogs/profil.py`, `utils/slash_support.py` |
| Catalogue, sélection, budget et suivi | `utils/evo_agent.py`, `utils/evo_tools.py`, `utils/evo_routing.py`, `utils/evo_catalog.py`, `utils/evo_budget.py`, `utils/evo_trace.py` |
| Données et droits Discord | `utils/evo_entity_resolver.py`, `utils/evo_discord_info.py`, `utils/evo_discord_reading.py`, `utils/evo_digest.py`, `utils/evo_guild_content.py`, `utils/evo_admin.py`, `utils/evo_safety.py` |
| Commandes, médias et publications | `utils/evo_commands.py`, `utils/evo_native.py`, `utils/evo_private_flow.py`, `utils/evo_operations.py`, `utils/evo_publication.py`, `utils/evo_images.py`, `utils/evo_media.py`, `utils/activity_artwork.py` |
| Tests dans `tests/` | `test_activity_workflow.py`, `test_evo_command_inventory.py`, `test_exo_review_ai_isolated.py`, `test_job_command.py` |
| Tests dans `tests_evo/` | `test_adaptive_agent.py`, `test_admin.py`, `test_conversation_delivery.py`, `test_discord_info_workflow.py`, `test_evo_operations.py`, `test_media_tasks.py`, `test_public_history.py`, `test_publication_reads.py`, `test_publication_routing.py`, `test_publication_workflow.py`, `test_requested_discord_paths.py`, `test_semantic_discord_reads.py`, `test_semantic_routing.py` |
| Guide d’exploitation | `docs/EVO.md` |

## Limites d’exploitation

- Le modèle configuré est `gpt-6.2-sol` et le niveau de raisonnement par défaut est `xhigh`. Le comportement linguistique d’un modèle connecté, sa disponibilité et les intents et permissions du serveur réel restent à qualifier.
- Les valeurs de `.env.example` plafonnent la journée à **0,12 USD**. Une image neuve exige une réservation de **0,50 USD**. Avec ces valeurs, Evo conserve le résultat de la lecture et signale l’interruption avant publication. La réutilisation d’une image existante reste possible. Les tests de génération utilisent un budget de simulation compatible.
- Le recensement est borné à 5 000 membres et la recherche d’annonces à 200 messages par consultation. Les pages, limites de rendu et sources incomplètes sont signalées. Les parcours sensibles restent soumis aux confirmations et aux interactions personnelles de Discord. En cas de dérogations d’accès propres à une commande native ou de droits invérifiables, Evo renvoie vers cette commande dans Discord.
- Le parcours peut enchaîner des lectures, la rédaction et la préparation d’une affiche avant un envoi. Un aperçu accepte une commande métier ou jusqu’à trois opérations d’administration compatibles. Des mutations indépendantes nécessitant des confirmations distinctes peuvent donc demander plusieurs échanges. Le menu contextuel reste disponible dans Discord lorsque l’utilisateur veut sélectionner lui-même un message.
- Le bot conserve son modèle d’exploitation à une instance payante. Après un envoi dont le résultat est incertain, il demande de vérifier le salon avant une nouvelle demande. La prévention des doubles confirmations et les tests de reprise ne constituent pas une garantie transactionnelle entre des instances concurrentes.
