"""The Unraid template in unraid/, and the icon beside it."""

import re
import struct
import tomllib
import xml.etree.ElementTree as ElementTree
import zlib
from pathlib import Path

ROOT = Path(__file__).parent.parent
UNRAID = ROOT / "unraid"
TEMPLATE = UNRAID / "stocker.xml"
DRAWING = UNRAID / "stocker.svg"
ICON = UNRAID / "stocker.png"
STYLESHEET = ROOT / "src/stocker/web/static/css/input.css"
PUBLISHED = "ghcr.io/greatdane/stocker"
RAW = "https://raw.githubusercontent.com/Greatdane/stocker/main/unraid/"
REPOSITORY = "https://github.com/Greatdane/stocker"
# The settings that hold a secret: masked where they are typed, and never given a default.
SECRETS = ("STOCKER_PASSWORD", "STOCKER_SECRET_KEY")


def template() -> ElementTree.Element:
    return ElementTree.parse(TEMPLATE).getroot()


def text_of(name: str) -> str:
    element = template().find(name)
    assert element is not None, name
    return element.text or ""


def configs(kind: str) -> list[ElementTree.Element]:
    return [config for config in template().iter("Config") if config.get("Type") == kind]


def minor_version() -> str:
    version: str = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    return version.rsplit(".", 1)[0]


def colour(name: str) -> str:
    """A colour of the stylesheet's light theme, as `#rrggbb`."""
    found = re.search(rf"--color-{name}: (#[0-9a-f]{{6}});", STYLESHEET.read_text())
    assert found, name
    return found[1]


def png_pixels(content: bytes) -> tuple[int, int, list[list[tuple[int, ...]]]]:
    """Width, height and the rows of pixels of an 8-bit, non-interlaced RGB or RGBA PNG."""
    assert content[:8] == b"\x89PNG\r\n\x1a\n"
    position, data, header = 8, b"", b""
    while position < len(content):
        (length,) = struct.unpack(">I", content[position : position + 4])
        kind = content[position + 4 : position + 8]
        body = content[position + 8 : position + 8 + length]
        if kind == b"IHDR":
            header = body
        elif kind == b"IDAT":
            data += body
        position += 12 + length
    width, height, depth, colour_type, _, _, interlace = struct.unpack(">IIBBBBB", header)
    assert depth == 8 and colour_type in (2, 6) and interlace == 0
    size = 4 if colour_type == 6 else 3
    raw = zlib.decompress(data)
    stride = width * size
    rows: list[bytearray] = []
    previous = bytearray(stride)
    for y in range(height):
        start = y * (stride + 1)
        kind_of_filter = raw[start]
        row = bytearray(raw[start + 1 : start + 1 + stride])
        for x in range(stride):
            left = row[x - size] if x >= size else 0
            up = previous[x]
            up_left = previous[x - size] if x >= size else 0
            if kind_of_filter == 1:
                row[x] = (row[x] + left) & 0xFF
            elif kind_of_filter == 2:
                row[x] = (row[x] + up) & 0xFF
            elif kind_of_filter == 3:
                row[x] = (row[x] + (left + up) // 2) & 0xFF
            elif kind_of_filter == 4:
                guess = left + up - up_left
                nearest = min(
                    (abs(guess - left), 0, left),
                    (abs(guess - up), 1, up),
                    (abs(guess - up_left), 2, up_left),
                )
                row[x] = (row[x] + nearest[2]) & 0xFF
        rows.append(row)
        previous = row
    pixels = [[tuple(row[x * size : x * size + 3]) for x in range(width)] for row in rows]
    return width, height, pixels


def test_the_template_is_well_formed_and_names_a_versioned_image() -> None:
    root = template()
    assert root.tag == "Container" and root.get("version") == "2"
    assert text_of("Name") == "stocker"
    # The minor version, so that Unraid takes a fix without being told; never `latest`.
    assert text_of("Repository") == f"{PUBLISHED}:{minor_version()}"
    assert text_of("Registry") == f"{REPOSITORY}/pkgs/container/stocker"
    assert text_of("Support") == REPOSITORY and text_of("Project") == REPOSITORY
    assert text_of("Category") == "Tools: Productivity:"
    assert text_of("WebUI") == "http://[IP]:[PORT:7865]/"
    assert text_of("TemplateURL") == f"{RAW}stocker.xml"
    assert text_of("Icon") == f"{RAW}stocker.png"
    assert text_of("Network") == "bridge"
    assert "latest" not in TEMPLATE.read_text()


def test_every_variable_is_a_setting_stocker_reads() -> None:
    from stocker.config import Settings

    settings = {f"STOCKER_{field.upper()}" for field in Settings.model_fields}
    variables = {config.get("Target") for config in configs("Variable")}
    assert variables == {
        "STOCKER_PASSWORD",
        "STOCKER_ALLOWED_HOSTS",
        "STOCKER_PUBLIC_URL",
        "STOCKER_SECRET_KEY",
    }
    assert variables <= settings
    hosts = next(c for c in configs("Variable") if c.get("Target") == "STOCKER_ALLOWED_HOSTS")
    description = hosts.get("Description") or ""
    assert "stocks.example.net" in description
    # tower and tower.local are allowed without it (ruling 216).
    assert "tower" not in description
    for config in template().iter("Config"):
        assert config.get("Name") and config.get("Description"), config.get("Target")


def test_the_password_and_the_secret_key_are_masked_and_empty() -> None:
    by_target = {config.get("Target"): config for config in configs("Variable")}
    for name in SECRETS:
        config = by_target[name]
        assert config.get("Mask") == "true", name
        assert config.get("Default", "") == "" and (config.text or "") == "", name
        assert config.get("Required") == "false", name
    assert by_target["STOCKER_SECRET_KEY"].get("Display") == "advanced"
    # No setting but the port and the folder comes with a value.
    for config in configs("Variable"):
        assert config.get("Default", "") == "" and (config.text or "") == "", config.get("Target")


def test_the_data_folder_and_the_port_are_the_images() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    volume = re.search(r"^VOLUME (\S+)$", dockerfile, flags=re.MULTILINE)
    exposed = re.search(r"^EXPOSE (\d+)$", dockerfile, flags=re.MULTILINE)
    assert volume and exposed
    (port,) = configs("Port")
    assert port.get("Target") == exposed[1] == "7865"
    assert port.get("Default") == port.text == "7865"
    assert port.get("Mode") == "tcp"
    (path,) = configs("Path")
    assert path.get("Target") == volume[1] == "/data"
    assert path.get("Default") == path.text == "/mnt/user/appdata/stocker"
    assert path.get("Mode") == "rw"
    assert len(list(template().iter("Config"))) == 6


def test_the_container_is_not_privileged_and_runs_as_unraids_own_user() -> None:
    assert text_of("Privileged") == "false"
    # Unraid's nobody:users, who owns the appdata folder Unraid makes (decision 16).
    assert text_of("ExtraParams") == "--user 99:100"
    for name in ("PostArgs", "Devices"):
        element = template().find(name)
        assert element is None or not (element.text or "").strip(), name


def test_the_overview_carries_the_warning_about_the_port() -> None:
    overview = " ".join(text_of("Overview").split())
    assert "Run it only on your home network or behind a VPN; never forward its port." in overview
    readme = " ".join((ROOT / "README.md").read_text().split())
    first = "stocker is a stock dashboard you run yourself, on your own computer or home server."
    assert overview.startswith(first) and first in readme


def test_the_icon_is_a_512_pixel_png_and_matches_its_drawing() -> None:
    content = ICON.read_bytes()
    assert len(content) < 50_000
    width, height, pixels = png_pixels(content)
    assert (width, height) == (512, 512)
    drawing = DRAWING.read_text()
    root = ElementTree.fromstring(drawing)
    assert root.tag == "{http://www.w3.org/2000/svg}svg"
    assert root.get("viewBox") == "0 0 512 512"
    # Nothing in it but shapes: no words, no script, nothing fetched from elsewhere.
    names = {element.tag.split("}")[1] for element in root.iter()}
    assert names <= {"svg", "rect", "polyline", "circle", "path"}, names
    assert "href" not in drawing and "url(" not in drawing
    assert re.findall(r"https?://[^\"' ]+", drawing) == ["http://www.w3.org/2000/svg"]
    # A rising line in the up colour on the sheet colour, as the stylesheet has them.
    sheet, up = colour("sheet"), colour("up")
    assert set(re.findall(r"#[0-9a-fA-F]{6}", drawing)) == {sheet, up}

    def rgb(value: str) -> tuple[int, ...]:
        return tuple(bytes.fromhex(value[1:]))

    seen = {pixel for row in pixels for pixel in row}
    assert rgb(sheet) in seen and rgb(up) in seen
    # The sheet in the middle of the top edge; the line through the middle.
    assert pixels[24][256] == rgb(sheet)
    assert rgb(up) in pixels[256]


def test_the_readme_adds_the_template_the_way_unraid_still_offers() -> None:
    readme = (ROOT / "README.md").read_text()
    section = readme.split("### On Unraid", 1)[1].split("\n### ", 1)[0]
    # The "Template repositories" box left the Docker tab in Unraid 6.10.
    assert "Template repositories" not in section
    assert "/boot/config/plugins/dockerMan/templates-user/my-stocker.xml" in section
    assert text_of("TemplateURL") in section
    assert "chown -R 99:100 /mnt/user/appdata/stocker" in section
