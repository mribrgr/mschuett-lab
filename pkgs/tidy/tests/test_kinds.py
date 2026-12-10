import unittest

from tidy import kinds


class KindsTest(unittest.TestCase):
    def test_extensions(self):
        cases = {
            "IMG_0001.JPG": "image",
            "scan.heic": "image",
            "raw.CR3": "image",
            "film.MOV": "video",
            "song.flac": "audio",
            "brief.docx": "document",
            "buch.epub": "document",
            "liste.ods": "spreadsheet",
            "daten.csv": "spreadsheet",
            "notiz.md": "text",
            "config.yaml": "text",
            "skript.ps1": "code",
            "seite.htm": "code",
            "modell.lxf": "lego",
            "modell.io": "lego",
            "modell.bsx.bak": "lego",
            "paket.tar.gz": "archive",
            "sicherung.7z": "archive",
            "setup.exe": "installer",
            "app.dmg": "installer",
            "abbild.iso": "installer",
            "unbekannt.xyz": "other",
            "ohne_endung": "other",
            "punkt.": "other",
            ".bashrc": "other",
        }
        for name, kind in cases.items():
            with self.subTest(name=name):
                self.assertEqual(kinds.classify(name), kind)

    def test_system(self):
        for name in ("Thumbs.db", "ehthumbs.db", "Desktop.ini", ".DS_Store", ".localized", "~$Brief.docx",
                     "._IMG_1.JPG", "x.tmp", "download.crdownload", "teil.part", "Verknüpfung.lnk", "seite.url"):
            with self.subTest(name=name):
                self.assertEqual(kinds.classify(name), "system")

    def test_labels(self):
        self.assertEqual(kinds.label("image", 1), "Bild")
        self.assertEqual(kinds.label("image", 142), "Bilder")
        self.assertEqual(set(kinds.LABELS), set(kinds.KINDS))


if __name__ == "__main__":
    unittest.main()
