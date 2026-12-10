from __future__ import annotations

from dataclasses import dataclass
import os

from utils.evo_config import EvoError, flag, integer, money
from utils.evo_image_pricing import IMAGE_MODELS

IMAGE_SIZES = frozenset({"1024x1024", "1536x1024", "1024x1536"})
IMAGE_QUALITIES = frozenset({"low", "medium", "high"})


@dataclass(frozen=True)
class ImageConfig:
    enabled: bool = True
    model: str = "gpt-image-2.6-flare"
    quality: str = "medium"
    size: str = "1024x1024"
    output_format: str = "png"
    request_nano: int = 500_000_000
    user_daily_calls: int = 20
    max_inputs: int = 4
    timeout_seconds: int = 180

    def __post_init__(self):
        if type(self.enabled) is not bool:
            raise EvoError("EVO_IMAGES_ENABLED doit activer ou désactiver les images.")
        if self.model not in IMAGE_MODELS:
            raise EvoError("EVO_IMAGE_MODEL doit être gpt-image-2.6-flare ou gpt-image-2.6-sunburst.")
        if self.quality not in IMAGE_QUALITIES:
            raise EvoError("EVO_IMAGE_QUALITY doit être low, medium ou high.")
        if self.size not in IMAGE_SIZES or self.output_format != "png":
            raise EvoError("Les images utilisent PNG en 1024x1024, 1536x1024 ou 1024x1536.")
        for value, lower, upper in (
            (self.request_nano, 1000, 5_000_000_000),
            (self.user_daily_calls, 1, 180),
            (self.max_inputs, 1, 4),
            (self.timeout_seconds, 30, 300),
        ):
            if type(value) is not int or not lower <= value <= upper:
                raise EvoError("Un plafond de génération d'images est invalide.")

    @classmethod
    def from_env(cls) -> "ImageConfig":
        return cls(
            enabled=flag("EVO_IMAGES_ENABLED", True),
            model=os.getenv("EVO_IMAGE_MODEL", "gpt-image-2.6-flare").strip(),
            quality=os.getenv("EVO_IMAGE_QUALITY", "medium").strip().lower(),
            size=os.getenv("EVO_IMAGE_SIZE", "1024x1024").strip().lower(),
            request_nano=money("EVO_IMAGE_REQUEST_USD", "0.50", "5"),
            user_daily_calls=integer("EVO_IMAGE_USER_DAILY_CALLS", 20, 1, 180),
            max_inputs=integer("EVO_IMAGE_MAX_INPUTS", 4, 1, 4),
            timeout_seconds=integer("EVO_IMAGE_TIMEOUT_SECONDS", 180, 30, 300),
        )
