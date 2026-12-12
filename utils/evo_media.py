from __future__ import annotations

from dataclasses import dataclass
import hashlib
from io import BytesIO
import logging
import re
import time

import discord

from utils.evo_config import EvoError
from utils.evo_gallery import GalleryPending, validate_gallery
from utils.evo_images import ensure_image_access, reference_attachments, words
from utils.evo_image_transport import ImageInput, prepare_attachment
from utils.evo_routing import publication_target
from utils.evo_safety import public_history


log = logging.getLogger(__name__)


def standalone_image(question):
    key = words(question)
    subject = re.sub(r"\b(?:et )?(?:pour|afin de) (?:annoncer|celebrer|feter|feliciter)\b", "", key)
    if re.search(r"\b(?:et|puis|ensuite|apres quoi|avant de|afin de)\b", subject) or re.search(r"[;\n]", question):
        return False
    return bool(re.match(
        r"^(?:(?:evo|stp|svp|peux tu|pourrais tu|tu peux|tu pourrais) )*(?:(?:me|nous) )?"
        r"(?:gener\w*|cre[ez]\w*|fais|dessin\w*|"
        r"illustr\w*|remplace|retouch\w*|modifi\w*|ajoute|supprime|retire|enleve|rends|garde|change|"
        r"transforme|refais|recadr\w*|fusionne|combine|ameliore|renvoie|reposte|remontre|recupere|"
        r"mets|regenere|plus|moins|une autre|en|sur|avec|sans)\b", key))


def media_request(question):
    head = re.split(r'[:\n«“"]', question.strip(), maxsplit=1)[0]
    key = words(head)
    key = re.split(r"\b(?:pour|afin de) (?:ann(?:oncer|onçant)|expliquer|informer|dire|presenter)\b", key, maxsplit=1)[0]
    if not re.search(r"\b(?:image|photo|affiche|illustration|visuel|poster|banniere)s?\b", key):
        return None
    if re.match(r"^(?:traduis|corrige|reformule|explique|comment|pourquoi)\b", key):
        return None
    if re.search(r"\b(?:sans|pas d|aucune?) (?:une? )?(?:affiche|image|photo|visuel)", key):
        return None
    target = publication_target(question)
    has_publication = target is not None
    has_activity = re.search(r"\b(?:cree|creer|organise|planifie|prepare) (?:une? |la |le )?(?:sortie|donjon|activite)\b", key)
    if not has_publication and not has_activity:
        return None
    use_media = re.search(
        r"\b(?:avec|joins?|joindre|inclu\w*|accompagn\w*|illustre\w*|repren\w*|utilis\w*|"
        r"gener\w*|dessin\w*|cree\w*|publie\w*|poste\w*|envoi\w*) "
        r"(?:(?:l|la|le|une?|cette?|mon|ma|derniere?|precedente?|d|y|en) ){0,4}"
        r"(?:image|photo|affiche|illustration|visuel|poster|banniere)s?\b", key,
    )
    if not use_media:
        return None
    noun = r"(?:image|photo|affiche|illustration|visuel|poster|banniere)s?"
    reuse = re.search(r"\b(?:(?:cette?|mon|ma|derniere?|precedente?) " + noun + r"|"
                      + noun + r" (?:precedente?|derniere?|jointe?|fournie?)|(?:repren\w*|reutilis\w*) "
                      + r"(?:(?:l|la|le|une?) )?" + noun + r")\b", key)
    return {"operation": "publication" if has_publication else "activite",
            "source": "reprendre" if reuse else "generer", "destination": target, "prompt": question}


def image_only_publication(question, media):
    if not media or media["source"] != "reprendre" or not media["destination"]:
        return False
    return bool(re.fullmatch(
        r"(?:(?:stp|svp|peux tu|pourrais tu|tu peux) )*(?:publie|poste|envoie) "
        r"(?:cette?|la|le|mon|ma|l) (?:image|photo|affiche|illustration|visuel)(?: precedente?| jointe?)? "
        r"(?:dans |sur |a )?(?:le salon )?" + re.escape(words(media["destination"])), words(question)))


@dataclass(frozen=True)
class MediaAsset:
    image: ImageInput
    digest: str
    session_key: tuple
    requires_history: bool
    gallery_entries: tuple = ()

    def file(self):
        return discord.File(BytesIO(self.image.data), filename=self.image.filename)


def check_attachment_rights(ctx, channel):
    if not all(channel.permissions_for(person).attach_files for person in (ctx.member, ctx.guild.me)):
        raise EvoError("Le demandeur et le bot doivent pouvoir joindre des fichiers dans le salon cible.")


async def validate_asset(ctx, target):
    asset = getattr(ctx, "media_asset", None)
    if asset is None:
        return
    if asset.session_key != ctx.session_key or len(asset.image.data) > min(ctx.guild.filesize_limit, 8 * 1024 ** 2):
        raise EvoError("Cette affiche est trop volumineuse ou appartient à un autre échange.")
    await validate_gallery(ctx, asset.gallery_entries, target)
    if asset.requires_history:
        ctx.image_requires_history = True
        await ensure_image_access(ctx)
        from utils.evo_publication import publication_read_context

        if not public_history(ctx.channel, ctx.guild) or not publication_read_context(ctx).readable_here(ctx.channel):
            raise EvoError("La lecture publique de l’historique source de cette affiche n’est pas autorisée.")


async def prepare_asset(ctx, service, sessions, intent, supplied, origin, previous_token, prompt):
    if getattr(ctx, "media_asset", None):
        return
    await ctx.ensure_access()
    if intent["source"] == "reprendre":
        previous = sessions.get(ctx.session_key)
        attachments = supplied
        if not attachments and origin is not None:
            attachments = await reference_attachments(ctx, origin, previous=previous)
        if len(attachments) > 1:
            raise EvoError("Précise une seule affiche à joindre.")
        if attachments:
            image = await prepare_attachment(attachments[0])
        else:
            if previous is None or previous.token != previous_token or len(previous.images) != 1:
                raise EvoError("L’affiche demandée est absente ou a expiré. Joins-la dans cette conversation.")
            await ensure_image_access(ctx, previous)
            ctx.image_requires_history = previous.requires_history
            ctx.gallery_entries = previous.gallery_entries
            image = previous.images[0]
    else:
        images = await service()
        result = await images.handle(ctx, "Affiche pour cette demande : " + prompt[:1800], ctx.trigger_id,
                                     mode="generate", attachments=supplied, origin=origin)
        image = result.image
    ctx.media_asset = MediaAsset(image, hashlib.sha256(image.data).hexdigest(),
                                ctx.session_key, ctx.image_requires_history, ctx.gallery_entries)
    log.debug("evo media prepared operation=%s source=%s bytes=%s", intent["operation"], intent["source"], len(image.data))


@dataclass
class MediaFollowup:
    question: str
    intent: dict
    attachments: tuple
    origin: object
    previous_token: str | None
    expires: float
    message_id: int | None = None
    gallery_pending: GalleryPending | None = None

    def resume(self, answer, *, is_reply=False):
        if (time.monotonic() >= self.expires or len(answer) > 350 or not answer.strip()
                or words(answer) in {"annule", "abandonne", "merci", "stop", "non"}):
            return None
        if self.intent["operation"] == "publication" and not self.intent["destination"]:
            raw = self.destination(answer)
            if not re.fullmatch(r"(?:<#\d+>|[#\w][\w-]{0,80})[.!]?", raw):
                return None
            return self.question + " dans " + raw.rstrip(".!")
        if is_reply or re.search(r"\b(?:demain|aujourd|lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche|\d{1,2}h|\d{1,2}/\d{1,2})", words(answer)):
            return self.question + ". Précisions du demandeur : " + answer
        return None

    @staticmethod
    def destination(answer):
        return re.sub(r"^(?:dans\s+)?(?:le salon\s+)?", "", answer.strip(), flags=re.I).strip().rstrip(".!")
