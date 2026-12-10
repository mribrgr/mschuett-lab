import calendar
import json
from datetime import date

from helpers import T0, StoreCase

from tidy import cards, game, suggest
from tidy.store import now_iso

GB = 1000 * 1000 * 1000
OLD = calendar.timegm((2005, 6, 1, 12, 0, 0))


class TimeTest(StoreCase):
    def test_berlin_time(self):
        winter = calendar.timegm((2026, 1, 15, 23, 30, 0))
        summer = calendar.timegm((2026, 7, 15, 21, 30, 0))
        self.assertEqual(game.berlin_offset(winter), 3600)
        self.assertEqual(game.berlin_offset(summer), 7200)
        self.assertEqual(game.day_of(winter), "2026-01-16")  # 00:30 Uhr in Berlin
        self.assertEqual(game.day_of(summer), "2026-07-15")  # 23:30 Uhr in Berlin
        # Umstellung: 29.3.2026 01:00 UTC
        self.assertEqual(game.berlin_offset(calendar.timegm((2026, 3, 29, 0, 59, 0))), 3600)
        self.assertEqual(game.berlin_offset(calendar.timegm((2026, 3, 29, 1, 0, 0))), 7200)
        self.assertEqual(game.berlin_offset(calendar.timegm((2026, 10, 25, 1, 0, 0))), 3600)

    def test_streak_rules(self):
        def days(*ds):
            return {d: (12, 12, 0, 0) for d in ds}

        today = date(2026, 11, 27)  # Freitag, Woche 48
        # KW45 + KW46 je 2 aktive Tage, KW47 nur 1 Tag (Lücke), diese Woche erst 1 Tag
        d = days("2026-11-02", "2026-11-04", "2026-11-09", "2026-11-12", "2026-11-17", "2026-11-25")
        s = game.streak(d, today)
        self.assertEqual(s["weeks"], 2)  # Lücke durch die Start-Pausenwoche überbrückt
        self.assertEqual(s["pauses"], 0)
        self.assertFalse(s["this_week"]["counts"])
        self.assertEqual(s["this_week"]["active_days"], 1)
        self.assertEqual([v["status"] for v in s["history"]][-2:], ["pause", "open"])
        # zweiter aktiver Tag diese Woche → Woche zählt sofort
        s2 = game.streak(dict(d, **days("2026-11-26")), today)
        self.assertEqual(s2["weeks"], 3)
        self.assertEqual([v["status"] for v in s2["history"]][-2:], ["pause", "ok"])
        # nur 9 Entscheidungen = kein aktiver Tag
        s3 = game.streak({"2026-11-23": (9, 9, 0, 0), "2026-11-24": (9, 9, 0, 0)}, today)
        self.assertEqual(s3["weeks"], 0)
        # zwei verpasste Wochen ohne Pausen → neue Serie, beste bleibt
        d4 = days("2026-10-05", "2026-10-06", "2026-10-12", "2026-10-13", "2026-11-23", "2026-11-24")
        s4 = game.streak(d4, today)
        self.assertEqual(s4["weeks"], 1)
        self.assertEqual(s4["best"], 2)


class GameCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.ingest(
            [
                ("users", "lego/a.lxf", 10, T0),
                ("users", "lego/b.lxf", 20, T0),
                ("users", "lego/sub/c.io", 30, T0),
                ("users", "work/x.pdf", 100, T0),
                ("users", "work/y.pdf", 6 * GB, T0),
                ("users", "documents/d.pdf", 5, T0),
                ("users", "alt/z.jpg", 7, OLD),
                ("users", "Thumbs.db", 1, T0),
                ("photos", "photos/2019/2019-07/i1.jpg", 1000, T0),
                ("photos", "photos/2020/2020-01/i2.jpg", 3000, T0),
            ]
        )

    def post_decide(self, item_type, path, action, user="anna", root="users", kind="", confirmed=True):
        """Wie der Server: Verlauf + neu-Block (ohne HTTP)."""
        ctx = self.ctx()
        wi = ctx.info.root_index(root)
        key = (root, path, item_type, kind)
        old = ctx.rows.get(key)
        counted = game.counts(old.action if old else None, action)
        with self.store.db() as c:
            n0, b0, mmin = game.scope_open(ctx, c, item_type, wi, path)
            if item_type == "file":
                mmin = self.store.file_by_path(c, ctx.info, wi, path)[1][4]
            before = game.room_states(ctx, c)

        def after(c, uid):
            n1, b1, _ = game.scope_open(ctx, c, item_type, wi, path)
            game.journal(c, "alpha", user, action or "reset", counted=counted, n=n0 - n1, b=b0 - b1,
                          item_type=item_type, root=root, path=path, kind=kind, mmin=mmin, batch=uid)

        new = {"action": action, "by": user, "at": now_iso(), "suggested": 0}
        self.store.write_changes("alpha", user, [(key, new)], "t", old_of=ctx.rows.get, on_chunk=ctx.apply, after=after)
        return game.new_block(self.store, ctx, user, before if counted else None)

    def game(self, user="anna"):
        ctx = self.ctx()
        with self.store.db() as c:
            return game.game_state(self.store, ctx, c, user, {"anna": "Anna", "admin": "Admin"})


class CountingTest(GameCase):
    def test_counting_rules(self):
        news = self.post_decide("folder", "work", "keep")
        self.assertEqual(news["today"], 1)
        self.post_decide("folder", "work", "archive")  # Umentscheiden zählt nicht doppelt
        self.post_decide("folder", "alt", "later")  # Später zählt nicht als Entscheidung
        self.post_decide("folder", "lego", "split")
        g = self.game()
        self.assertEqual(g["today"]["decisions"], 1)
        self.assertEqual(g["today"]["cards"], 3)  # behalten + archiv + später
        self.assertEqual(g["today"]["files"], 2)  # work hat 2 Dateien, nur einmal neu geklärt
        self.assertEqual(g["today"]["bytes"], 100 + 6 * GB)
        # Rückgängig nimmt die Zählung zurück (spaeter, archiv, …)
        ctx = self.ctx()
        for _ in range(3):
            self.store.pop_undo("alpha", "anna", old_of=ctx.rows.get, on_chunk=ctx.apply)
        g = self.game()
        self.assertEqual(g["today"]["decisions"], 1)  # „behalten“ steht noch
        self.store.pop_undo("alpha", "anna", old_of=ctx.rows.get, on_chunk=ctx.apply)
        g = self.game()
        self.assertEqual(g["today"]["decisions"], 0)
        # Abzeichen bleiben trotz Rückgängig
        self.assertIsNotNone(next(a for a in g["badges"] if a["id"] == "first-step")["earned"])

    def test_never_reward_deleting(self):
        a = self.post_decide("folder", "work", "delete")
        stats_del = self.game()
        ctx = self.ctx()
        self.store.pop_undo("alpha", "anna", old_of=ctx.rows.get, on_chunk=ctx.apply)
        self.store.write_changes("alpha", "anna", [(("users", "work", "folder", ""), None)], None, old_of=ctx.rows.get, on_chunk=ctx.apply)
        with self.store.db() as c:
            c.execute("DELETE FROM journal")
            c.execute("DELETE FROM badges")
        b = self.post_decide("folder", "work", "keep")
        stats_keep = self.game()
        self.assertEqual(a["today"], b["today"])
        self.assertEqual([x["id"] for x in a["badges"]], [x["id"] for x in b["badges"]])
        for k in ("today", "person", "total", "rooms_done"):
            self.assertEqual(stats_del[k], stats_keep[k], k)

    def test_batch_counts_once(self):
        ctx = self.ctx()
        stats = {}
        with self.store.db() as c:
            plan = suggest.plan_apply(ctx, c, "system", "anna", stats)

            def after(c2, uid):
                game.journal(c2, "alpha", "anna", "delete", counted=1, n=stats["n"], b=stats["b"], item_type="group", path="system", batch=uid)

            self.store.write_changes("alpha", "anna", plan, "V", old_of=ctx.rows.get, on_chunk=ctx.apply, after=after)
        g = self.game()
        self.assertEqual((g["today"]["decisions"], g["today"]["cards"], g["today"]["files"]), (1, 0, 1))


class RoomsTest(GameCase):
    def test_room_states_and_completion(self):
        g = self.game()
        r = {x["id"]: x for x in g["rooms"]}
        self.assertEqual(set(r), {"users/lego", "users/work", "users/documents", "users/alt", "photos"})
        self.assertTrue(r["photos"]["wide"])
        self.assertEqual([j["year"] for j in r["photos"]["years"]], [2019, 2020])
        self.assertTrue(r["users/documents"]["protected"])
        self.assertEqual((r["users/lego"]["color"], r["users/lego"]["symbol"]), ("yellow", "lego"))
        self.assertEqual(r["users/lego"]["state"], "untouched")
        self.post_decide("folder", "lego/sub", "keep")
        self.assertEqual({x["id"]: x for x in self.game()["rooms"]}["users/lego"]["state"], "started")
        self.post_decide("file", "lego/b.lxf", "archive")
        self.assertEqual({x["id"]: x for x in self.game()["rooms"]}["users/lego"]["state"], "almost_done")  # 50/60 Bytes
        news = self.post_decide("file", "lego/a.lxf", "delete")
        self.assertEqual([x["id"] for x in news["rooms_finished"]], ["users/lego"])
        self.assertEqual(news["rooms_finished"][0]["actions"], {"keep": 30, "delete": 10, "archive": 20, "private": 0})
        ids = {a["id"] for a in news["badges"]}
        self.assertIn("first-room", ids)
        self.assertIn("lego-box", ids)
        # ein zweites Mal gibt es keine Feier
        news2 = self.post_decide("file", "lego/a.lxf", "keep")
        self.assertEqual(news2["rooms_finished"], [])
        self.assertNotIn("first-room", {a["id"] for a in news2["badges"]})

    def test_badges_special(self):
        news = self.post_decide("folder", "work", "archive")
        self.assertIn("big-win", {a["id"] for a in news["badges"]})  # 6 GB, egal welche Aktion
        news = self.post_decide("file", "alt/z.jpg", "keep")
        self.assertIn("time-travel", {a["id"] for a in news["badges"]})
        self.post_decide("folder", "documents", "keep", user="admin")
        g = self.game("anna")
        self.assertIsNotNone(g["together"])
        self.assertEqual({x["user"] for x in g["together"]["week"]}, {"anna", "admin"})
        self.assertIsNotNone(next(a for a in g["badges"] if a["id"] == "together")["earned"])
        prog = {a["id"]: a for a in g["badges"]}
        self.assertEqual((prog["hundred"]["current"], prog["hundred"]["goal"]), (2, 100))
        self.assertEqual(len(game.BADGES), 16)

    def test_later_is_now(self):
        for p in ("lego", "work", "documents", "alt", "lego/sub"):
            self.post_decide("folder", p, "later")
        for p in ("lego", "work", "documents", "alt", "lego/sub"):
            news = self.post_decide("folder", p, "keep")
        self.assertIn("later-is-now", {a["id"] for a in news["badges"]})


# HTTP-Prüfung im Server-Testmodul (gleiche Infrastruktur)
from test_server import ServerCase  # noqa: E402


class GameHttpTest(ServerCase):
    def setUp(self):
        super().setUp()
        self.upload_index()

    def test_game_endpoint_and_new(self):
        g = self.ui_json("/api/c/alpha/game")
        for k in ("today", "total", "rooms", "streak", "badges", "constants", "rooms_done", "rooms_total"):
            self.assertIn(k, g)
        self.assertEqual(g["today"]["decisions"], 0)
        st, res = self.ui_post("/api/c/alpha/decide", {"type": "folder", "root": "users", "path": "b", "action": "keep"})
        self.assertEqual(st, 200)
        self.assertEqual(res["new"]["today"], 1)
        self.assertEqual([r["id"] for r in res["new"]["rooms_finished"]], ["users/b"])
        self.assertIn("first-step", {a["id"] for a in res["new"]["badges"]})
        st, res = self.ui_post("/api/c/alpha/undo", {})
        self.assertEqual(res["new"]["today"], 0)
        self.assertEqual(self.ui_get("/api/c/beta/game")[0], 403)
        # Sync-/Export-Vertrag unverändert: kein „neu“ o. Ä. im Export
        st, h, data = self.req(self.sync, "GET", "/sync/v1/alpha/export.json")
        self.assertEqual(set(json.loads(data)), {"collection", "generated", "indexState", "rules"})
