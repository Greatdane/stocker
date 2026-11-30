"""The README's six pictures, as they are committed: no browser is needed to read them."""

import re
import struct
from pathlib import Path

ROOT = Path(__file__).parent.parent
SHOTS = ROOT / "docs" / "screenshots"
README = ROOT / "README.md"

# Decision 20: four at 1280 pixels, one dark, one at 375, each at device scale 2.
PICTURES = {
    "dashboard.png": 2560,
    "stock.png": 2560,
    "holdings.png": 2560,
    "alerts.png": 2560,
    "dashboard-dark.png": 2560,
    "stock-phone.png": 750,
}
MOST_BYTES = 3_000_000
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# What can carry words, a time or a camera's notes: none is wanted in a picture.
METADATA = {b"tEXt", b"iTXt", b"zTXt", b"eXIf", b"tIME"}


def _chunks(path: Path) -> list[tuple[bytes, bytes]]:
    """The chunks of a PNG file, in order: each one's type and its data."""
    data = path.read_bytes()
    assert data.startswith(PNG_SIGNATURE), path.name
    found: list[tuple[bytes, bytes]] = []
    at = len(PNG_SIGNATURE)
    while at < len(data):
        (length,) = struct.unpack(">I", data[at : at + 4])
        kind = data[at + 4 : at + 8]
        found.append((kind, data[at + 8 : at + 8 + length]))
        at += 12 + length
    return found


def _width(path: Path) -> int:
    kind, header = _chunks(path)[0]
    assert kind == b"IHDR", path.name
    width: int = struct.unpack(">I", header[:4])[0]
    return width


def test_the_six_pictures_are_there_and_small() -> None:
    assert sorted(path.name for path in SHOTS.glob("*.png")) == sorted(PICTURES)
    for name, width in PICTURES.items():
        assert _width(SHOTS / name) == width, name
    assert sum((SHOTS / name).stat().st_size for name in PICTURES) <= MOST_BYTES


def test_the_readme_shows_each_picture_with_words_for_it() -> None:
    readme = README.read_text()
    for name in PICTURES:
        shown = re.findall(rf"!\[([^\]]*)\]\(docs/screenshots/{re.escape(name)}\)", readme)
        assert len(shown) == 1, name
        assert len(shown[0].split()) >= 4, name
        # Linked nowhere else, in any other form.
        assert readme.count(f"docs/screenshots/{name}") == 1, name


def test_the_readme_says_the_pictures_show_made_up_stocks() -> None:
    flowing = " ".join(README.read_text().split())
    said = "The pictures in this README show made-up stocks"
    assert said in flowing
    # Said at the top, beside the first two, before the reader is told how to run it.
    assert flowing.index(said) < flowing.index("## Run it")
    assert "made-up trades" in flowing[flowing.index(said) :][:400]


def test_no_picture_carries_metadata() -> None:
    for name in PICTURES:
        kinds = {kind for kind, _ in _chunks(SHOTS / name)}
        assert not kinds & METADATA, (name, kinds & METADATA)
