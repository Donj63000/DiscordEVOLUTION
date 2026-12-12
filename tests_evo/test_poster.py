from dataclasses import replace
from io import BytesIO
import threading

from PIL import Image, ImageDraw
import pytest

from utils.evo_config import EvoError
from utils.evo_image_transport import ImageInput
from utils.evo_poster import add_title

pytestmark = pytest.mark.asyncio


def illustration(size=(512, 512), color=(44, 104, 85, 180)):
    stream = BytesIO()
    Image.new("RGBA", size, color).save(stream, "PNG")
    return ImageInput(stream.getvalue(), "affiche.png", "image/png", *size)


@pytest.mark.parametrize(("size", "title"), [
    ((1024, 1024), "Pandi a enfin son Tabi !"),
    ((1536, 1024), "Évolution fête l’arrivée du Tabi"),
    ((1024, 1536), "Félicitations à Pandi pour son Tabi tant attendu par toute la guilde !"),
    ((512, 512), "Une quête achevée\nBravo à Pandi !"),
])
async def test_exact_french_title_fits_lower_band_and_preserves_artwork(monkeypatch, size, title):
    source = illustration(size)
    thread = threading.get_ident()
    labels = []
    render = ImageDraw.ImageDraw.multiline_text

    def record(draw, position, label, **options):
        assert threading.get_ident() != thread
        layout = {key: options[key] for key in ("font", "spacing", "align", "stroke_width")}
        x1, y1, x2, y2 = draw.multiline_textbbox(position, label, **layout)
        assert 0 < x1 < x2 < draw.im.size[0]
        assert 0 < y1 < y2 < draw.im.size[1]
        labels.append(label)
        return render(draw, position, label, **options)

    monkeypatch.setattr(ImageDraw.ImageDraw, "multiline_text", record)
    result = await add_title(source, title)
    assert len(labels) == 1
    assert labels[0].replace("\n", " ") == title.replace("\n", " ")
    assert result.filename == source.filename and result.mime_type == "image/png"
    assert (result.width, result.height) == size
    with Image.open(BytesIO(result.data)) as rendered:
        width, height = size
        assert rendered.format == "PNG" and rendered.size == size
        assert rendered.crop((0, 0, width, height * 3 // 4)).getcolors() == [
            (width * (height * 3 // 4), (44, 104, 85, 180)),
        ]
        assert rendered.getpixel((0, height - 1))[2] > rendered.getpixel((0, height - 1))[0]
        assert any(color == (255, 227, 160, 255) for _, color in rendered.getcolors(65536))


@pytest.mark.parametrize("title", ["", "  ", "Pandi\nun\nTabi", "W" * 250],
                         ids=["empty", "spaces", "three_lines", "unbroken"])
async def test_unusable_title_is_not_replaced_or_truncated(title):
    with pytest.raises(EvoError, match="titre"):
        await add_title(illustration(), title)


@pytest.mark.parametrize("changes", [{"data": b"invalid"}, {"width": 500}])
async def test_wrong_input_never_produces_an_unverified_poster(changes):
    with pytest.raises(EvoError):
        await add_title(replace(illustration(), **changes), "La guilde")


async def test_size_is_checked_after_drawing(monkeypatch):
    source = illustration()
    monkeypatch.setattr("utils.evo_poster.MAX_OUTPUT_BYTES", len(source.data))
    with pytest.raises(EvoError, match="taille publiable"):
        await add_title(source, "Pandi a enfin son Tabi !")
