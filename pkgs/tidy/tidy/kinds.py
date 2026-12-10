"""Arten: Klassifikation von Dateien nach Endung (Spec „Arten“).

Die Reihenfolge von KINDS ist fest: sie bestimmt die Spalten der Ordner-
Aggregate in der Datenbank (``kn<i>``/``kb<i>``) und die Reihenfolge im
Arten-Balken der Oberfläche.
"""

from __future__ import annotations

KINDS: tuple[str, ...] = (
    "image",
    "video",
    "audio",
    "document",
    "spreadsheet",
    "text",
    "code",
    "lego",
    "archive",
    "installer",
    "system",
    "other",
)

KIND_INDEX = {k: i for i, k in enumerate(KINDS)}

# Bezeichnungen für die Oberfläche: (Einzahl, Mehrzahl)
LABELS: dict[str, tuple[str, str]] = {
    "image": ("Bild", "Bilder"),
    "video": ("Video", "Videos"),
    "audio": ("Audiodatei", "Audiodateien"),
    "document": ("Dokument", "Dokumente"),
    "spreadsheet": ("Tabelle", "Tabellen"),
    "text": ("Textdatei", "Textdateien"),
    "code": ("Code-Datei", "Code-Dateien"),
    "lego": ("LEGO-Modell", "LEGO-Modelle"),
    "archive": ("gepackte Datei", "gepackte Dateien"),
    "installer": ("Installationsdatei", "Installationsdateien"),
    "system": ("Systemdatei", "Systemdateien"),
    "other": ("sonstige Datei", "sonstige Dateien"),
}

_EXT: dict[str, str] = {}


def _reg(kind: str, exts: str) -> None:
    for e in exts.split():
        _EXT[e] = kind


_reg("image", "jpg jpeg png gif webp heic heif bmp tif tiff dng cr2 cr3 nef arw raf orf rw2 svg psd")
_reg("video", "mp4 mov m4v avi mkv wmv 3gp mts m2ts webm mpg mpeg flv vob")
_reg("audio", "mp3 m4a m4b aac wav flac ogg opus wma aiff aif mid midi")
_reg("document", "pdf doc docx odt rtf pages epub mobi ppt pptx odp key xps")
_reg("spreadsheet", "xls xlsx xlsm ods csv tsv numbers")
_reg("text", "txt md json xml yaml yml ini cfg conf log nfo")
_reg("code", "py js ts sh bat cmd ps1 c cpp h hpp java cs go rs html htm css php lua rb sql vbs ahk")
_reg("lego", "lxf lxfml io ldr mpd dat bsx")
_reg("archive", "zip rar 7z tar gz tgz bz2 xz zst cab")
_reg("installer", "exe msi dmg pkg apk appx msix deb rpm iso img jar")

_SYS_NAMES = frozenset({"thumbs.db", "ehthumbs.db", "desktop.ini", ".ds_store", ".localized"})
_SYS_EXT = frozenset({"tmp", "temp", "lnk", "url", "crdownload", "part", "partial"})


def classify(name: str) -> str:
    """Art einer Datei aus ihrem Namen (ohne Pfad)."""
    low = name.lower()
    if low in _SYS_NAMES or low.startswith("~$") or low.startswith("._"):
        return "system"
    if low.endswith(".bsx.bak"):
        return "lego"
    dot = low.rfind(".")
    if dot < 0 or dot == len(low) - 1:
        return "other"  # keine Endung
    ext = low[dot + 1 :]
    if ext in _SYS_EXT:
        return "system"
    return _EXT.get(ext, "other")


def label(kind: str, n: int = 2) -> str:
    one, many = LABELS.get(kind, LABELS["other"])
    return one if n == 1 else many
