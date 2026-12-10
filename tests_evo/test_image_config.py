from dataclasses import replace
import os
from unittest.mock import patch

import pytest

from utils.evo_config import EvoConfig, EvoError
from utils.evo_image_config import ImageConfig
from utils.evo_image_pricing import IMAGE_MODELS, quote_image


def test_images_default_to_flare_with_bounded_shared_budget():
    with patch.dict(os.environ, {}, clear=True):
        settings = ImageConfig.from_env()
    assert settings == ImageConfig()
    assert settings.request_nano == 500_000_000
    assert settings.user_daily_calls == 20
    assert settings.max_inputs == 4
    assert settings.output_format == "png"


def test_image_options_preserve_existing_text_and_server_limits():
    env = {
        "OPENAI_API_KEY": "fixture", "EVO_GUILD_ID": "1",
        "EVO_MONTHLY_USD": "50", "EVO_DAILY_USD": "5", "EVO_REQUEST_USD": "0.12",
        "EVO_IMAGE_REQUEST_USD": "0.70", "EVO_IMAGE_USER_DAILY_CALLS": "30",
        "EVO_IMAGE_QUALITY": "high", "EVO_IMAGE_SIZE": "1536x1024",
        "EVO_IMAGE_MODEL": "gpt-image-2.6-sunburst", "EVO_IMAGE_MAX_INPUTS": "2",
        "EVO_IMAGE_TIMEOUT_SECONDS": "240",
    }
    with patch.dict(os.environ, env, clear=True):
        images = ImageConfig.from_env()
        text = EvoConfig.from_env()
    assert (text.monthly_nano, text.daily_nano, text.request_nano) == (
        50_000_000_000, 5_000_000_000, 120_000_000,
    )
    assert images == ImageConfig(model="gpt-image-2.6-sunburst", quality="high", size="1536x1024",
                                request_nano=700_000_000, user_daily_calls=30,
                                max_inputs=2, timeout_seconds=240)


@pytest.mark.parametrize("name,value", [
    ("EVO_IMAGES_ENABLED", "maybe"), ("EVO_IMAGE_MODEL", "gpt-image-1.5"),
    ("EVO_IMAGE_QUALITY", "auto"), ("EVO_IMAGE_SIZE", "8192x8192"),
    ("EVO_IMAGE_REQUEST_USD", "NaN"), ("EVO_IMAGE_REQUEST_USD", "0"),
    ("EVO_IMAGE_REQUEST_USD", "5.01"), ("EVO_IMAGE_MAX_INPUTS", "5"),
    ("EVO_IMAGE_USER_DAILY_CALLS", "0"), ("EVO_IMAGE_USER_DAILY_CALLS", "181"),
    ("EVO_IMAGE_TIMEOUT_SECONDS", "301"),
])
def test_invalid_image_config_is_rejected(name, value):
    with patch.dict(os.environ, {name: value}, clear=True), pytest.raises(EvoError):
        ImageConfig.from_env()


def test_images_can_be_disabled_without_disabling_text():
    with patch.dict(os.environ, {"EVO_IMAGES_ENABLED": "0"}, clear=True):
        assert not ImageConfig.from_env().enabled


@pytest.mark.parametrize("changes", [
    {"request_nano": True}, {"max_inputs": 0}, {"quality": "auto"},
    {"user_daily_calls": 0}, {"timeout_seconds": 10}, {"output_format": "svg"},
])
def test_programmatic_image_config_preserves_bounds(changes):
    with pytest.raises(EvoError):
        replace(ImageConfig(), **changes)


@pytest.mark.parametrize("model", sorted(IMAGE_MODELS))
def test_image_accounting_uses_each_modality_and_existing_margin(model):
    assert quote_image(1000, 2000, 3000, model=model) == 127_650_000
    assert quote_image(0, 0, 0, model=model) == 0
    assert quote_image(1, 0, 0, model=model) == 5750


@pytest.mark.parametrize("value", [None, True, -1, 0.1, 1_000_001, float("inf")])
def test_invalid_usage_cannot_produce_a_discount(value):
    for fields in ((value, 1, 1), (1, value, 1), (1, 1, value)):
        with pytest.raises(EvoError):
            quote_image(*fields, model="gpt-image-2.6-flare")


def test_unknown_image_tariff_is_rejected():
    with pytest.raises(EvoError):
        quote_image(100, 100, 100, model="unknown")
