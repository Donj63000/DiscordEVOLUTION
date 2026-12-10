from __future__ import annotations

from utils.evo_config import EvoError

IMAGE_MODELS = frozenset({"gpt-image-2.6-flare", "gpt-image-2.6-sunburst"})
IMAGE_TEXT_INPUT_NANO = 5000
IMAGE_INPUT_NANO = 8000
IMAGE_OUTPUT_NANO = 30000


def quote_image(text_tokens: int, image_tokens: int, output_tokens: int, *, model: str) -> int:
    if model not in IMAGE_MODELS:
        raise EvoError("Tarif du modèle image inconnu.")
    if any(type(value) is not int or not 0 <= value <= 1_000_000
           for value in (text_tokens, image_tokens, output_tokens)):
        raise EvoError("Le comptage des images est invalide. La réservation est conservée.")
    base = (text_tokens * IMAGE_TEXT_INPUT_NANO
            + image_tokens * IMAGE_INPUT_NANO
            + output_tokens * IMAGE_OUTPUT_NANO)
    return (base * 115 + 99) // 100
