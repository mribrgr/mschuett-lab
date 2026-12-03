"""Beziehungsgraph (Co-Purchase) aus dem Verkaufs-Ledger — im Hintergrund gepflegt, täglich neu.

Warum: Käufer auf BrickLink kaufen Wanted Lists. Die Buy-Seite sortiert Stores danach, wie viele Teile
und Lots einer Liste sie abdecken — wer mehr eines typischen Warenkorbs führt, bekommt die Bestellung.
Also zählt nicht das einzelne Teil, sondern was zusammen gekauft wird.

Methode (übliche Praxis für Ergänzungs-Empfehlungen):
  1. Körbe: eine Bestellung = Ledger-Zeilen mit gleichem Zeitstempel (ms), Käufer- und Händlerland.
  2. Graph: Knoten = Teil+Farbe; Kante = gemeinsam in Körben. Gewichte: Anzahl, Lift und NPMI
     (normalisierte Pointwise Mutual Information, −1…1, unabhängig von der Popularität). Körbe über
     `relations_max_basket` Teile (Großabnahmen) liefern keine Kanten — sie würden Millionen schwacher
     Paare erzeugen —, zählen aber für die Abdeckung. Je Knoten bleiben die `relations_topk` stärksten
     Nachbarn (NPMI × ln(1+Anzahl): stark UND belegt).
  3. Graph-Nähe: Personalized PageRank mit Neustart im eigenen Lager (Haveliwala), anschließend durch
     √Popularität geteilt, damit nicht nur ohnehin populäre Teile oben landen (vgl. RecWalk).
  4. Abdeckungsgewinn: für jedes Teil, das ein Store nicht führt, die Summe über alle Körbe mit diesem
     Teil von „Anteil des Korbs, den der Store schon abdeckt“ — wie viel Warenkorb ein Kauf erschließt.
     „Fast komplett“: Körbe, die mit dem Teil zu ≥ 80 % abgedeckt wären.

Ergebnis (Lake, abgeleitet, jederzeit neu berechenbar; nur die letzten Tage bleiben):
  relations/edges       Kanten in beide Richtungen (für die Teilseite und die Navigation)
  relations/candidates  je Store (und „alle“) die Teile mit Abdeckungsgewinn / Graph-Nähe
"""

from __future__ import annotations

import logging
import re
import threading
import time
from datetime import date, timedelta
from typing import Any

import duckdb

from .context import Context
from .reports import connect

log = logging.getLogger(__name__)

EDGES = "relations/edges"
CANDIDATES = "relations/candidates"
KEEP_DAYS = 7
ALPHA = 0.15  # Neustart-Wahrscheinlichkeit des Random Walks
ITERATIONS = 20
NEAR = 0.8  # Korb gilt als „fast komplett“, wenn der Store mit dem Teil ≥ 80 % abdeckt
MAX_CANDIDATES = 5000
# Gemessen 4–5 min (2026-12-03, 17,5 Mio. Ledger-Zeilen). Hängt ein Lauf, hielte er die Job-Sperre für alle
# anderen Jobs fest — nach dieser Zeit bricht DuckDB die laufende Abfrage ab und der Lauf scheitert sauber.
TIMEOUT_S = 1800


def run(ctx: Context, day: str) -> dict[str, Any]:
    s = ctx.settings
    started = time.time()
    con, have = connect(ctx)
    timer = threading.Timer(TIMEOUT_S, con.interrupt)
    timer.daemon = True
    timer.start()
    try:
        if "sales" not in have:
            return {"skipped": "kein Ledger"}
        since = (date.fromisoformat(day) - timedelta(days=s.relations_days)).isoformat()
        # Knoten und Körbe mit Ganzzahl-IDs (schnelle Joins).
        con.execute(
            """CREATE TEMP TABLE li AS SELECT DISTINCT
                   dense_rank() OVER (ORDER BY date_ordered, buyer_country, seller_country) AS bid,
                   item_type AS t, item_no AS no, color_id AS c
               FROM sales WHERE date_ordered >= CAST(? AS TIMESTAMP)""", [since])
        con.execute("CREATE TEMP TABLE nodes AS SELECT row_number() OVER () AS id, t, no, c FROM (SELECT DISTINCT t, no, c FROM li)")
        con.execute("CREATE TEMP TABLE bi AS SELECT DISTINCT li.bid, n.id FROM li JOIN nodes n USING (t, no, c)")
        con.execute("CREATE TEMP TABLE bk AS SELECT bid, count(*) AS k FROM bi GROUP BY bid")
        n_baskets, n_multi = con.execute("SELECT count(*), count(*) FILTER (WHERE k >= 2) FROM bk").fetchone()
        if not n_multi:
            return {"skipped": "keine Körbe mit mehreren Teilen", "baskets": n_baskets}
        con.execute("""CREATE TEMP TABLE na AS SELECT bi.id, count(*) AS n, count(*) FILTER (WHERE bk.k >= 2) AS n_multi
                       FROM bi JOIN bk USING (bid) GROUP BY bi.id""")
        # Paare nur aus Körben bis zur Obergrenze; Gewicht 1/(k−1): ein Korb verteilt eine Einheit.
        con.execute(f"""CREATE TEMP TABLE b2 AS SELECT bi.bid, bi.id, bk.k FROM bi JOIN bk USING (bid)
                        WHERE bk.k BETWEEN 2 AND {int(s.relations_max_basket)}""")
        con.execute(f"""CREATE TEMP TABLE pairs AS SELECT a.id AS a, b.id AS b, count(*) AS n, sum(1.0 / (a.k - 1)) AS w
                        FROM b2 a JOIN b2 b ON a.bid = b.bid AND a.id < b.id
                        GROUP BY ALL HAVING count(*) >= {int(s.relations_min_support)}""")
        con.execute(f"""CREATE TEMP TABLE e AS
            WITH m AS (
                SELECT p.a, p.b, p.n, p.w, p.n * {n_baskets}.0 / (x.n * y.n) AS lift,
                       ln(p.n * {n_baskets}.0 / (x.n * y.n)) / nullif(-ln(p.n / {n_baskets}.0), 0) AS npmi
                FROM pairs p JOIN na x ON x.id = p.a JOIN na y ON y.id = p.b),
            d AS (SELECT a AS src, b AS dst, n, w, lift, npmi FROM m WHERE npmi > 0
                  UNION ALL SELECT b, a, n, w, lift, npmi FROM m WHERE npmi > 0)
            SELECT * FROM d QUALIFY row_number() OVER (PARTITION BY src ORDER BY npmi * ln(1 + n) DESC, dst) <= {int(s.relations_topk)}""")
        n_edges = con.execute("SELECT count(*) FROM e").fetchone()[0]
        ctx.lake.write_query(con, EDGES, day, """
            SELECT x.t AS src_type, x.no AS src_no, x.c AS src_color, y.t AS dst_type, y.no AS dst_no, y.c AS dst_color,
                   e.n, round(e.w, 4) AS w, round(e.lift, 3) AS lift, round(e.npmi, 4) AS npmi, ny.n AS dst_baskets
            FROM e JOIN nodes x ON x.id = e.src JOIN nodes y ON y.id = e.dst JOIN na ny ON ny.id = e.dst""")
        stores = [st.slug for st in s.bl.stores]
        written = 0
        if "inventory" in have:
            # Übergangswahrscheinlichkeiten des Random Walks (Zeilen summieren auf 1).
            con.execute("""CREATE TEMP TABLE tr AS SELECT src, dst, wt / sum(wt) OVER (PARTITION BY src) AS p
                           FROM (SELECT src, dst, npmi * ln(1 + n) AS wt FROM e)""")
            con.execute(f"""CREATE TEMP TABLE orders_m AS SELECT id, n * 30.0 / {int(s.relations_days)} AS per_month FROM na""")
            # Typische Menge je Bestellung (für den Mengenvorschlag der Wanted List).
            con.execute("""CREATE TEMP TABLE qo AS SELECT n.id, median(x.quantity) AS q FROM sales x
                           JOIN nodes n ON n.t = x.item_type AND n.no = x.item_no AND n.c = x.color_id
                           WHERE x.date_ordered >= CAST(? AS TIMESTAMP) GROUP BY n.id""", [since])
            parts = []
            for store in ["", *stores]:
                part = _candidates(ctx, con, store, "colors" in have)
                if part:
                    parts.append(part)
            if parts:
                written = ctx.lake.write_query(con, CANDIDATES, day, " UNION ALL ".join(f"SELECT * FROM {p}" for p in parts))
        ctx.lake.prune(EDGES, KEEP_DAYS, protect=[day])
        ctx.lake.prune(CANDIDATES, KEEP_DAYS, protect=[day])
    except duckdb.InterruptException as exc:
        raise RuntimeError(f"Beziehungsgraph nach {TIMEOUT_S // 60} min abgebrochen (Zeitlimit) — alter Stand bleibt gültig") from exc
    finally:
        timer.cancel()
        con.close()
    ctx.state.set("relations:version", day + f"-{int(started)}")
    return {"baskets": n_baskets, "multi": n_multi, "edges": n_edges, "candidates": written,
            "seconds": round(time.time() - started)}


def _candidates(ctx: Context, con: Any, store: str, colors: bool) -> str | None:
    """Temp-Tabelle mit Kandidaten für einen Store ("" = alle Stores zusammen). Rückgabe: ihr Name."""
    tag = re.sub(r"\W", "_", store) or "all"
    where = f"AND store = '{store}'" if store else ""
    con.execute(f"""CREATE OR REPLACE TEMP TABLE own_{tag} AS SELECT DISTINCT n.id FROM nodes n
                    SEMI JOIN (SELECT item_type AS t, item_no AS no, color_id AS c FROM inventory WHERE qty > 0 {where}) i
                    USING (t, no, c)""")
    n_own = con.execute(f"SELECT count(*) FROM own_{tag}").fetchone()[0]
    if not n_own:
        return None
    # Personalized PageRank: Neustart gleichverteilt über das eigene Lager.
    con.execute(f"CREATE OR REPLACE TEMP TABLE r_{tag} AS SELECT id, 1.0 / {n_own} AS r FROM own_{tag}")
    for _ in range(ITERATIONS):
        con.execute(f"""CREATE OR REPLACE TEMP TABLE r_{tag} AS
            SELECT id, sum(r) AS r FROM (
                SELECT tr.dst AS id, {1 - ALPHA} * r.r * tr.p AS r FROM r_{tag} r JOIN tr ON tr.src = r.id
                UNION ALL SELECT id, {ALPHA} / {n_own} FROM own_{tag}) GROUP BY id""")
    # Abdeckung je Korb (alle Körbe mit ≥ 2 Teilen, auch große: Wanted Lists).
    con.execute(f"""CREATE OR REPLACE TEMP TABLE cov_{tag} AS
        SELECT bk.bid, bk.k, count(o.id) AS have FROM bk JOIN bi USING (bid) LEFT JOIN own_{tag} o ON o.id = bi.id
        WHERE bk.k >= 2 GROUP BY bk.bid, bk.k""")
    con.execute(f"""CREATE OR REPLACE TEMP TABLE g_{tag} AS
        SELECT bi.id, sum(cv.have * 1.0 / cv.k) AS gain,
               count(*) FILTER (WHERE cv.have > 0 AND (cv.have + 1.0) / cv.k >= {NEAR}) AS near
        FROM bi JOIN cov_{tag} cv USING (bid) ANTI JOIN own_{tag} o ON o.id = bi.id
        GROUP BY bi.id HAVING sum(cv.have) > 0""")
    # Begründung: die stärksten Nachbarn im eigenen Lager.
    con.execute(f"""CREATE OR REPLACE TEMP TABLE via_{tag} AS
        SELECT e.src AS id, string_agg(n.no || {"CASE WHEN n.c = 0 THEN '' ELSE coalesce(' ' || col.name, '') END" if colors else "''"}, ', '
                                       ORDER BY e.npmi * ln(1 + e.n) DESC) AS via
        FROM (SELECT * FROM e SEMI JOIN own_{tag} o ON o.id = e.dst
              QUALIFY row_number() OVER (PARTITION BY e.src ORDER BY e.npmi * ln(1 + e.n) DESC) <= 3) e
        JOIN nodes n ON n.id = e.dst {"LEFT JOIN colors col ON col.color_id = n.c" if colors else ""} GROUP BY e.src""")
    con.execute(f"""CREATE OR REPLACE TEMP TABLE cand_{tag} AS
        SELECT '{store}' AS store, n.t AS item_type, n.no AS item_no, n.c AS color_id,
               round(coalesce(g.gain, 0), 3) AS gain, coalesce(g.near, 0) AS near,
               coalesce(r.r, 0) / sqrt(na.n) AS ppr, na.n AS baskets, round(om.per_month, 2) AS orders_month, v.via,
               qo.q AS qty_order
        FROM nodes n JOIN na ON na.id = n.id JOIN orders_m om ON om.id = n.id LEFT JOIN qo ON qo.id = n.id
        LEFT JOIN g_{tag} g ON g.id = n.id LEFT JOIN r_{tag} r ON r.id = n.id LEFT JOIN via_{tag} v ON v.id = n.id
        ANTI JOIN own_{tag} o ON o.id = n.id
        WHERE coalesce(g.gain, 0) > 0 OR coalesce(r.r, 0) > 0
        QUALIFY row_number() OVER (ORDER BY coalesce(g.gain, 0) DESC) <= {MAX_CANDIDATES}
             OR row_number() OVER (ORDER BY coalesce(r.r, 0) / sqrt(na.n) DESC) <= {MAX_CANDIDATES}""")
    return f"cand_{tag}"
