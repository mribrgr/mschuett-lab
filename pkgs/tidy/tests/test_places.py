"""Orte ergänzen: Ingest des g-Felds, Serien, Nachbarn, Speichern, Export, HTTP."""

import json

from helpers import T0, StoreCase
from test_server import ServerCase

from tidy import cards, export, places

H = 3600


def foto(p, a, **g):
    """Datei im photos-Root mit g-Feld (Aufnahme a in Sekunden ab T0)."""
    return ("photos", p, 1000, T0, True, {"g": {"a": T0 + a, "z": 3600, **g}})


SERIE = [
    foto("photos/2026/2026-02/A.jpg", 0, h="k", la=48.1, lo=11.5),  # Anker davor
    foto("photos/2026/2026-02/B.jpg", 1 * H, h="n", q=[48.2, 11.6, 900, "niedrig"]),
    foto("photos/2026/2026-02/C.jpg", 2 * H, h="n"),
    foto("photos/2026/2026-02/D.jpg", 2 * H + 60, h="n", s=1),  # Screenshot: nie in der Liste
    foto("photos/2026/2026-02/E.jpg", 6 * H, h="n"),  # > 3 h Pause → neue Serie
    foto("photos/2026/2026-02/F.jpg", 7 * H, h="a", c="mittel", la=48.3, lo=11.7),  # prüfen + Anker
    foto("photos/2026/2026-02/G.jpg", 8 * H, h="a", c="hoch", la=48.4, lo=11.8),  # sicher: nur Anker
    ("photos", "photos/2026/2026-02/ohne.jpg", 10, T0),  # ohne g
]


class PlacesStoreTest(StoreCase):
    def setUp(self):
        super().setUp()
        self.ingest(SERIE)
        self.inf = self.store.info("alpha")

    def page(self, mode="offen"):
        with self.store.db() as c:
            return places.page(c, self.inf, "alpha", mode, 0, 10)

    def test_ingest_g_table(self):
        with self.store.db() as c:
            n = c.execute(f"SELECT count(*) FROM g_{self.inf.cid}").fetchone()[0]
            q = c.execute(f"SELECT qla, qlo, qe, qc FROM g_{self.inf.cid} WHERE qla IS NOT NULL").fetchone()
        self.assertEqual(n, 7)
        self.assertEqual(q, (48.2, 11.6, 900, "niedrig"))

    def test_bad_g_is_ignored(self):
        self.ingest([foto("photos/x.jpg", 0, h="k", la=200, lo=11), ("photos", "photos/y.jpg", 1, T0, None, {"g": "kaputt"})])
        inf = self.store.info("alpha")
        with self.store.db() as c:
            rows = c.execute(f"SELECT la, h FROM g_{inf.cid}").fetchall()
        self.assertEqual(rows, [(None, "n")])  # ungültiger Ort fällt weg, Herkunft wird „keiner“

    def test_series_split_and_neighbours(self):
        res = self.page()
        self.assertEqual(res["total"], 2)
        newest, older = res["series"]  # neueste zuerst
        self.assertEqual([i["n"] for i in older["items"]], ["B.jpg", "C.jpg"])
        self.assertEqual([i["n"] for i in newest["items"]], ["E.jpg"])
        self.assertEqual([a["n"] for a in older["before"]], ["A.jpg"])
        self.assertEqual(older["before"][0]["d"], 1 * H)
        self.assertEqual([a["n"] for a in older["after"]], ["F.jpg", "G.jpg"])
        self.assertEqual(older["hint"], {"la": 48.2, "lo": 11.6, "e": 900, "c": "niedrig"})

    def test_pruefen(self):
        res = self.page("pruefen")
        self.assertEqual([[i["n"] for i in s["items"]] for s in res["series"]], [["F.jpg"]])
        self.assertEqual(res["series"][0]["cur"], [48.3, 11.7])

    def test_save_moves_series_to_anchors(self):
        items = [["photos", "photos/2026/2026-02/B.jpg"], ["photos", "photos/2026/2026-02/C.jpg"]]
        places.save(self.store, self.inf, "alpha", "anna", {"items": items, "lat": 48.15, "lon": 11.55})
        res = self.page()
        self.assertEqual(res["total"], 1)
        self.assertEqual([a["n"] for a in res["series"][0]["before"]][:1], ["C.jpg"])  # manueller Ort ist Anker
        self.assertEqual(res["series"][0]["before"][0]["h"], "m")
        places.undo(self.store, "alpha", {"items": items})
        self.assertEqual(self.page()["total"], 2)

    def test_text_and_skip(self):
        places.save(self.store, self.inf, "alpha", "anna",
                    {"items": [["photos", "photos/2026/2026-02/E.jpg"]], "text": "  Strandbar   Barceloneta "})
        places.save(self.store, self.inf, "alpha", "anna", {"items": [["photos", "photos/2026/2026-02/B.jpg"]], "skip": True})
        with self.store.db() as c:
            rows = export.build(cards.get_ctx(self.store, "alpha"), c, "x")[0]["places"]
            cnt = places.counts(c, self.inf, "alpha")
        self.assertEqual([(r["path"], r.get("text")) for r in rows], [("photos/2026/2026-02/E.jpg", "Strandbar Barceloneta")])
        self.assertEqual(cnt["erledigt"], 2)
        self.assertEqual(cnt["offen"]["files"], 1)  # nur C bleibt offen

    def test_validation(self):
        from tidy.store import HttpError

        for bad in ({"items": []}, {"items": [["photos", "../x"]], "lat": 1, "lon": 1},
                    {"items": [["nope", "a.jpg"]], "lat": 1, "lon": 1},
                    {"items": [["photos", "a.jpg"]], "lat": 91, "lon": 1},
                    {"items": [["photos", "a.jpg"]]}):
            with self.assertRaises(HttpError, msg=bad):
                places.save(self.store, self.inf, "alpha", "anna", bad)

    def test_export_formats(self):
        places.save(self.store, self.inf, "alpha", "anna",
                    {"items": [["photos", "photos/2026/2026-02/C.jpg"]], "lat": -33.857, "lon": 151.215, "text": "Sydney"})
        ctx = cards.get_ctx(self.store, "alpha")
        with self.store.db() as c:
            js = json.loads("".join(export.stream(ctx, c, "x", "json")))
            nx = "".join(export.stream(ctx, c, "x", "nix"))
        self.assertEqual(js["places"][0]["lat"], -33.857)
        self.assertEqual(js["rules"], [])
        self.assertIn('places = [', nx)
        self.assertIn('lat = -33.857; lon = 151.215; text = "Sydney";', nx)


class PlacesHttpTest(ServerCase):
    def test_counts_page_save(self):
        self.upload_index(SERIE)
        cnt = self.ui_json("/api/c/alpha/places?counts=1")
        self.assertEqual(cnt["offen"], {"series": 2, "files": 3})
        page = self.ui_json("/api/c/alpha/places?mode=offen&limit=1")
        self.assertEqual((page["total"], len(page["series"])), (2, 1))
        st, res = self.ui_post("/api/c/alpha/places", {"items": [["photos", "photos/2026/2026-02/E.jpg"]], "lat": 1, "lon": 2})
        self.assertEqual((st, res), (200, {"ok": True, "n": 1}))
        st, _ = self.ui_post("/api/c/alpha/places", {"items": [["photos", "photos/2026/2026-02/E.jpg"]], "lat": 1, "lon": 2},
                             csrf=False)
        self.assertEqual(st, 403)
        st, _ = self.ui_post("/api/c/beta/places", {"items": [["photos", "x.jpg"]], "lat": 1, "lon": 2})
        self.assertIn(st, (403, 404))
        st, res = self.ui_post("/api/c/alpha/places-undo", {"items": [["photos", "photos/2026/2026-02/E.jpg"]]})
        self.assertEqual(res["n"], 1)
