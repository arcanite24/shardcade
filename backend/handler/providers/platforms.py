import re
from functools import lru_cache

from unidecode import unidecode

from endpoints.responses.providers import ContentKind


def normalize(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", unidecode(value).lower()))


# Longer names precede their parent system (Game Boy Color before Game Boy).
PLATFORM_ALIASES = {
    "Nintendo 3DS": "3ds",
    "New Nintendo 3DS": "3ds",
    "Nintendo DS": "nds",
    "Nintendo DSi": "nds",
    "Game Boy Advance": "gba",
    "Game Boy Color": "gbc",
    "Game Boy": "gb",
    "Nintendo 64": "n64",
    "Super Nintendo": "snes",
    "Super Famicom": "snes",
    "Nintendo Entertainment System": "nes",
    "Famicom Disk System": "fds",
    "GameCube": "ngc",
    "Nintendo GameCube": "ngc",
    "Wii U": "wiiu",
    "Wii": "wii",
    "Nintendo Switch": "switch",
    "Virtual Boy": "virtualboy",
    "Mega Drive": "genesis",
    "Genesis": "genesis",
    "Master System": "sms",
    "Game Gear": "gamegear",
    "Sega CD": "segacd",
    "Mega CD": "segacd",
    "32X": "sega32",
    "Sega Saturn": "saturn",
    "Saturn": "saturn",
    "Sega Dreamcast": "dc",
    "Dreamcast": "dc",
    "PlayStation Portable": "psp",
    "PlayStation Vita": "psvita",
    "PS Vita": "psvita",
    "PlayStation 2": "ps2",
    "PlayStation 3": "ps3",
    "PlayStation 4": "ps4",
    "PlayStation 5": "ps5",
    "PlayStation": "psx",
    "Xbox 360": "xbox360",
    "Xbox One": "xboxone",
    "Xbox": "xbox",
    "Atari 2600": "atari2600",
    "Atari 5200": "atari5200",
    "Atari 7800": "atari7800",
    "Lynx": "lynx",
    "Jaguar CD": "atari-jaguar-cd",
    "Jaguar": "jaguar",
    "PC Engine CD": "turbografx-cd",
    "PC Engine": "turbografx16",
    "TurboGrafx-16": "turbografx16",
    "Neo Geo Pocket Color": "neo-geo-pocket-color",
    "Neo Geo Pocket": "neo-geo-pocket",
    "Neo Geo CD": "neo-geo-cd",
    "Neo Geo": "neogeoaes",
    "WonderSwan Color": "wonderswan-color",
    "WonderSwan": "wonderswan",
    "3DO": "3do",
    "MAME": "arcade",
    "Arcade": "arcade",
    "FinalBurn": "arcade",
    "FBNeo": "arcade",
    "MSX2": "msx2",
    "MSX": "msx",
    "Sharp X68000": "sharp-x68000",
    "X68000": "sharp-x68000",
    "Amiga CD32": "amiga-cd32",
    "Amiga": "amiga",
    "Commodore 64": "c64",
    "ZX Spectrum": "zxs",
    "ColecoVision": "colecovision",
    "Intellivision": "intellivision",
    "Vectrex": "vectrex",
    "PC-FX": "pc-fx",
    "PSP": "psp",
    "PSVITA": "psvita",
    "GBA": "gba",
    "GBC": "gbc",
    "SNES": "snes",
    "NES": "nes",
    "PSX": "psx",
    "PS1": "psx",
    "PS2": "ps2",
    "PS3": "ps3",
    "PS4": "ps4",
    "N64": "n64",
    "3DS": "3ds",
    "NDS": "nds",
    "WIIU": "wiiu",
    "NSW": "switch",
    "SWITCH": "switch",
    "GCN": "ngc",
    "NGC": "ngc",
    "XBOX360": "xbox360",
    "SMS": "sms",
    "TG16": "turbografx16",
}


_ALIASES = [
    (f" {normalize(name)} ", slug)
    for name, slug in sorted(PLATFORM_ALIASES.items(), key=lambda item: -len(item[0]))
]


@lru_cache(maxsize=8192)
def infer_platform(value: str) -> str:
    text = f" {normalize(value)} "
    for name, slug in _ALIASES:
        if name in text:
            return slug
    return ""


def title_from_filename(filename: str) -> str:
    title = filename.rsplit(".", 1)[0]
    return re.sub(r"\s*[\[(].*?[\])]", "", title).strip() or filename


def region_from_filename(filename: str) -> str:
    regions = re.findall(
        r"\b(World|USA|Europe|Japan|Spain|France|Germany|Korea|Asia|Australia|Brazil|China|Taiwan)\b",
        filename,
        re.IGNORECASE,
    )
    return ", ".join(dict.fromkeys(regions)) or "Unknown"


_DLC_PATTERN = re.compile(
    r"(\((?:addon|add-on|dlc|expansion|bonus|theme|avatar|soundtrack|ost)\)|"
    r"\b(?:car pack|track pack|expansion pack|season pass|map pack|dlc pack|"
    r"bonus pack|collector'?s edition pack|vip membership|booster pack|add-on)\b)",
    re.IGNORECASE,
)
_UPDATE_PATTERN = re.compile(
    r"(\((?:title update|update|patch|tu\d+|v\d+(?:\.\d+)*)\)|\btitle update\b)",
    re.IGNORECASE,
)
_DEMO_PATTERN = re.compile(
    r"(\((?:demo|beta|proto|prototype|sample|kiosk|preview|trial)\b)",
    re.IGNORECASE,
)
_BIOS_PATTERN = re.compile(
    r"(\[bios\]|\((?:bios|firmware|system)\b|\bbios\b)",
    re.IGNORECASE,
)


def infer_content_kind(filename: str, collection: str = "") -> ContentKind:
    """Classify a ROM filename/collection as base game, DLC, update, demo, or BIOS."""
    text = f"{filename} {collection}"
    if _BIOS_PATTERN.search(text):
        return "bios"
    if _UPDATE_PATTERN.search(filename) or "title updates" in collection.lower():
        return "update"
    if (
        _DLC_PATTERN.search(filename)
        or "digital" in collection.lower()
        and ("dlc" in collection.lower() or "addon" in collection.lower())
    ):
        return "dlc"
    if _DEMO_PATTERN.search(filename):
        return "demo"
    return "game"
