"""J'inscris le titre après la génération pour conserver son orthographe exacte."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from importlib.util import find_spec
from io import BytesIO
import logging
from pathlib import Path
import re

from PIL import Image, ImageDraw, ImageFont

from utils.evo_config import EvoError
from utils.evo_image_transport import ImageInput, MAX_IMAGE_EDGE, MAX_OUTPUT_BYTES

log = logging.getLogger(__name__)


def _typeface(size: int) -> ImageFont.FreeTypeFont:
    """Je privilégie la police fournie avec Matplotlib, sans accès réseau."""
    filename = "DejaVuSerif-Bold.ttf"
    package = find_spec("matplotlib")
    candidates = [filename, "DejaVuSans-Bold.ttf"]
    if package and package.origin:
        folder = Path(package.origin).parent / "mpl-data" / "fonts" / "ttf"
        candidates.insert(0, str(folder / filename))
    for candidate in candidates:
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    log.debug("evo poster local font unavailable")
    raise EvoError("La police du titre est indisponible sur le serveur.")


def _title_layout(draw, title: str, width: int, unit: int):
    """Je mesure aussi les accents et les jambages avant de centrer le bloc."""
    minimum = max(12, unit // 38)
    maximum = max(minimum, unit // 15)
    font = _typeface(maximum)
    spacing = max(2, unit // 100)
    options = [title]
    if "\n" not in title:
        breaks = [m.start() for m in re.finditer(r" (?=[^\s!?:;,\.])", title)]
        if breaks:
            middle = min(breaks, key=lambda i: abs(2 * i - len(title)))
            options.append(title[:middle] + "\n" + title[middle + 1:])
    for size in range(maximum, minimum - 1, -1):
        face = font.font_variant(size=size)
        for label in options:
            if label != title and size > unit // 20:
                continue
            box = draw.multiline_textbbox((0, 0), label, font=face, spacing=spacing, align="center")
            if box[2] - box[0] <= width * 9 // 10 and box[3] - box[1] <= unit * 13 // 100:
                return label, face, box, spacing
    log.debug("evo poster title does not fit dimensions=%sx%s", width, unit)
    raise EvoError("Le titre ne tient pas sur le bandeau. Choisis un titre plus court.")


def _render(image: ImageInput, title: str) -> ImageInput:
    if not isinstance(title, str) or not title.strip() or len(title.splitlines()) > 2:
        raise EvoError("Indique un titre d'une ou deux lignes pour l'affiche.")
    with Image.open(BytesIO(image.data)) as source:
        if (source.format != "PNG" or source.size != (image.width, image.height)
                or max(source.size) > MAX_IMAGE_EDGE or source.n_frames != 1):
            raise EvoError("L'image ne correspond pas au format attendu pour l'affiche.")
        canvas = source.convert("RGBA")
    canvas.info.clear()
    width, height = canvas.size
    unit = min(width, height)
    label, font, box, spacing = _title_layout(ImageDraw.Draw(canvas), title.strip(), width, unit)
    text_height = box[3] - box[1]
    depth = max(unit * 14 // 100, text_height + unit * 9 // 100)
    band = Image.new("RGBA", (width, depth))
    draw = ImageDraw.Draw(band)
    for y in range(depth):
        fade = 1 - y / depth
        shade = (8 + int(9 * fade), 17 + int(15 * fade), 33 + int(22 * fade), 249 - int(14 * fade))
        draw.line((0, y, width, y), fill=shade)
    gold = "#E6BD70"
    x, y = width // 2, unit // 55
    margin, radius = width // 20, max(2, unit // 120)
    thickness = max(1, unit // 600)
    draw.line((margin, y, x - 2 * radius, y), fill=gold, width=thickness)
    draw.line((x + 2 * radius, y, width - margin, y), fill=gold, width=thickness)
    draw.polygon(((x, y - radius), (x + radius, y), (x, y + radius), (x - radius, y)), fill=gold)
    position = ((width - box[2] - box[0]) // 2, (depth + y - box[3] - box[1]) // 2)
    draw.multiline_text(position, label, font=font, spacing=spacing, align="center",
                        fill="#FFE3A0", stroke_width=thickness, stroke_fill="#231D24")
    canvas.alpha_composite(band, (0, height - depth))
    output = BytesIO()
    canvas.save(output, format="PNG")
    if output.tell() > MAX_OUTPUT_BYTES:
        log.debug("evo poster exceeds output size bytes=%s", output.tell())
        raise EvoError("L'affiche avec son titre dépasse la taille publiable sur Discord.")
    log.debug("evo poster rendered width=%s height=%s lines=%s", width, height, label.count("\n") + 1)
    return replace(image, data=output.getvalue(), mime_type="image/png")


async def add_title(image: ImageInput, title: str) -> ImageInput:
    """Je déporte le décodage, la composition et l'encodage hors de la boucle Discord."""
    try:
        return await asyncio.to_thread(_render, image, title)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        log.debug("evo poster rendering failed type=%s", type(exc).__name__)
        raise EvoError("Impossible d'inscrire le titre sur cette image.") from None
