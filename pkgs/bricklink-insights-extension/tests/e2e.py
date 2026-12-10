"""End-to-End-Test der Erweiterung gegen die ECHTE Insights-API (lokal, Test-DB).

Kette, die geprüft wird: BrickLink-Seite → Content-Skript erkennt Items → Hintergrund
liest Chat-Cookie → POST/GET an insights/api.py (echter Code) → Prüfung des Bearers bei
(Fake-)OpenWebUI → Abfrage der SQLite-DB → Badge/Panel im DOM. Für Detailseiten zusätzlich:
API reiht Marktabruf ein → Sammler (echter Code, Fake-BrickLink) holt ihn → Panel lädt nach.

  chromium  BrickLink-Seiten aus tests/fixtures (echte, minimierte Seiten), deterministisch
  firefox   ECHTE www.bricklink.com-Seiten (Netz nötig), Selenium + geckodriver,
            Erweiterung temporär installiert (unsigniert geht nur so)

    nix develop .#bricklink-insights-e2e -c python pkgs/bricklink-insights-extension/tests/e2e.py [chromium] [firefox]

Screenshots landen in $E2E_SHOTS (Standard: ./e2e-shots, gitignoriert).
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = pathlib.Path(__file__).resolve().parent
EXT_SRC = HERE.parent / "extension"
MCP_PKG = HERE.parent.parent / "bricklink-mcp"
FIX = HERE / "fixtures"
SHOTS = pathlib.Path(os.environ.get("E2E_SHOTS", HERE.parent / "e2e-shots"))
TOKEN = "dummy"  # Platzhalter: Cookie für den lokalen Fake-Server (127.0.0.1), kein echtes Token
FAILS: list[str] = []


def check(cond: bool, what: str) -> None:
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        FAILS.append(what)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ── Backend: Test-DB, Fake-OpenWebUI, echte API, echter Sammler ──────────────


def setup_backend() -> tuple[int, object]:
    data = pathlib.Path(tempfile.mkdtemp(prefix="bli-e2e-"))
    os.environ["BRICKLINK_DATA_DIR"] = str(data)
    sys.path.insert(0, str(MCP_PKG))
    # Fake-BrickLink aus den Unit-Tests wiederverwenden (eine Quelle für Testdaten)
    spec = importlib.util.spec_from_file_location("bli_unit", MCP_PKG / "tests" / "test_insights.py")
    unit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(unit)
    from bricklink_mcp.insights import db as idb
    from bricklink_mcp.insights.query import ensure_names
    from bricklink_mcp.insights.score import recompute
    from bricklink_mcp.insights.sync import Collector

    api = unit.FakeApi()
    # Zusätzliche Bestellung mit den ersten Teilen aus dem Setinventar-Fixture, damit die
    # Set-Zusammenfassung etwas zu zählen hat.
    inv = (FIX / "setinv_31058.html").read_text()
    parts = re.findall(r"catalogitem\.page\?P=([^&\"]+)&amp;idColor=(\d+)", inv)[:6]
    api.heads.append({"order_id": 77, "date_ordered": unit.d(3), "status": "PAID", "unique_count": len(parts),
                      "total_count": 2 * len(parts), "cost": {"subtotal": "3.00", "currency_code": "EUR"}})
    api.items[77] = [[{"item": {"no": no, "type": "PART"}, "color_id": int(c), "quantity": 2, "new_or_used": "U",
                       "unit_price": "0.15", "unit_price_final": "0.15"} for no, c in parts]]
    path = idb.default_path(str(data))
    col = Collector(path, {"steinaberfein": api}, crawl_budget=500, ondemand_budget=500, quota_reserve=0)
    col.sync_orders("steinaberfein")
    col.sync_inventory("steinaberfein")
    col.fetch_market("P", "3001", 11, "U")
    db = idb.connect(path)
    ensure_names(db)
    db.execute("INSERT OR REPLACE INTO colors VALUES (11,'Black','212121'),(5,'Red','C91A09')")
    db.execute("INSERT OR REPLACE INTO names VALUES ('P','3001','Brick 2 x 4','Brick')")
    db.commit()
    recompute(db, "steinaberfein")
    db.close()

    users = {TOKEN: {"email": "max@example.org", "name": "Max", "role": "user"}}

    class Owui(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            user = users.get((self.headers.get("Authorization") or "")[7:])
            self.send_response(200 if user else 401)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(user or {"detail": "no"}).encode())

        def log_message(self, *a):
            pass

    owui = HTTPServer(("127.0.0.1", 0), Owui)
    threading.Thread(target=owui.serve_forever, daemon=True).start()

    port = free_port()
    os.environ.update({
        "INSIGHTS_DB": path,
        "INSIGHTS_OPENWEBUI_URL": f"http://127.0.0.1:{owui.server_port}",
        "INSIGHTS_USERS": "max@example.org=steinaberfein",
    })
    from bricklink_mcp.insights import api as api_mod
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(api_mod.app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()

    def worker():  # der Sammler, wie im MCP-Prozess: Queue abarbeiten, Scores neu
        while True:
            res = col.work_queue(max_items=10)
            if res["done"]:
                d = idb.connect(path)
                recompute(d, "steinaberfein")
                d.close()
            time.sleep(1)

    threading.Thread(target=worker, daemon=True).start()
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    print(f"Backend: API http://127.0.0.1:{port}, DB {path}")
    return port, api


def test_extension_copy(port: int) -> pathlib.Path:
    """Kopie der Erweiterung, die auf die lokale API zeigt (nur der Test darf 127.0.0.1)."""
    dst = pathlib.Path(tempfile.mkdtemp(prefix="bli-ext-")) / "ext"
    shutil.copytree(EXT_SRC, dst)
    man = json.loads((dst / "manifest.json").read_text())
    man["host_permissions"].append("http://127.0.0.1/*")
    (dst / "manifest.json").write_text(json.dumps(man, indent=2))
    bg = (dst / "background.js").read_text()
    bg = bg.replace('baseUrl: "https://chat.steinaberfein.de"', f'baseUrl: "http://127.0.0.1:{port}"')
    (dst / "background.js").write_text(bg)
    return dst


# ── Chromium ─────────────────────────────────────────────────────────────────

ROUTES = [
    (r"store\.bricklink\.com/SteinAberFein", "store_shop.html"),
    (r"/v2/catalog/catalogitem\.page", "item_3001.html"),
    (r"/v2/search\.page", "search_brick.html"),
    (r"/catalogItemInv\.asp", "setinv_31058.html"),
    (r"/catalogPG\.asp", "pg_3001_11.html"),
]


def run_chromium(port: int) -> None:
    from playwright.sync_api import sync_playwright

    print("\n== Chromium (Fixtures)")
    ext = test_extension_copy(port)
    SHOTS.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            tempfile.mkdtemp(prefix="bli-prof-"),
            channel="chromium",
            headless=os.environ.get("E2E_HEADED") != "1",
            args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            viewport={"width": 1280, "height": 900},
            device_scale_factor=2,
        )

        def route(r):
            url = r.request.url
            if re.match(r"https?://(www|store)\.bricklink\.com/", url):
                if r.request.resource_type != "document":
                    return r.abort()
                for pat, name in ROUTES:
                    if re.search(pat, url):
                        return r.fulfill(status=200, content_type="text/html; charset=utf-8", body=(FIX / name).read_bytes())
                return r.fulfill(status=404, body="kein Fixture")
            if url.startswith(f"http://127.0.0.1:{port}") or url.startswith("chrome-extension://"):
                return r.continue_()
            return r.abort()

        ctx.route("**/*", route)
        sw = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event("serviceworker", timeout=15000)
        ext_id = sw.url.split("/")[2]
        check(bool(ext_id), f"Erweiterung geladen (id {ext_id})")

        # 1) Ohne Chat-Login: Schloss-Badges + Hinweis
        page = ctx.new_page()
        page.goto("https://www.bricklink.com/v2/search.page?q=brick%202%20x%204#T=A")
        page.wait_for_selector(".bli-badge.bli-error", timeout=15000)
        check(page.locator(".bli-badge.bli-error").first.inner_text() == "🔒", "ohne Login: Badge zeigt 🔒")
        check(page.locator("#bli-auth-hint").count() == 1, "ohne Login: Anmelde-Hinweis sichtbar")
        page.close()

        ctx.add_cookies([{"name": "token", "value": TOKEN, "url": f"http://127.0.0.1:{port}"}])
        ctx.service_workers[0].evaluate("1")  # SW wach halten

        # 2) Suche: Badges an den Item-Links
        page = ctx.new_page()
        page.goto("https://www.bricklink.com/v2/search.page?q=brick%202%20x%204#T=A")
        page.wait_for_function("document.querySelectorAll('.bli-badge:not(.bli-loading)').length > 20", timeout=20000)
        n_links = page.evaluate("[...document.querySelectorAll('a[href*=\"catalogitem.page?P=\"]')].filter(a=>a.textContent.trim()).length")
        n_badges = page.locator(".bli-badge").count()
        check(n_badges >= 0.9 * n_links and n_badges > 20, f"Suche: {n_badges} Badges für {n_links} Item-Links")
        b3001 = page.locator("a[href*='catalogitem.page?P=3001&'] + .bli-badge").first
        txt = b3001.inner_text()
        check("16×" in txt and "⚠" in txt, f"Suche: Badge 3001 = {txt!r} (16 Stk/365 T, Signal nachkaufen)")
        check("bli-high" in b3001.get_attribute("class") or "bli-mid" in b3001.get_attribute("class")
              or "bli-low" in b3001.get_attribute("class"), "Suche: Badge 3001 hat Ampelfarbe")
        b3001.hover()
        page.wait_for_function("document.querySelector('.bli-host') && document.querySelector('.bli-host').shadowRoot.querySelector('.tip').textContent.includes('Bei dir verkauft')", timeout=5000)
        tip = page.evaluate("document.querySelector('.bli-host').shadowRoot.querySelector('.tip').innerText")
        check("16 Stk in 3 Best." in tip, "Suche: Tooltip zeigt 16 Stk in 3 Bestellungen")
        page.screenshot(path=str(SHOTS / "chromium-search.png"), clip={"x": 0, "y": 0, "width": 1280, "height": 700})
        empty = page.locator(".bli-badge.bli-empty").count()
        check(empty > 0, f"Suche: {empty} Items ohne Daten zeigen „–“")
        page.close()

        # 3) Detailseite: Panel, gewählte Farbe, Marktabruf läuft durch
        page = ctx.new_page()
        page.goto("https://www.bricklink.com/v2/catalog/catalogitem.page?P=3001#T=C&C=11")
        page.wait_for_selector("#bli-panel", timeout=15000)
        page.wait_for_function("document.querySelector('#bli-panel').shadowRoot.querySelector('.grid')", timeout=15000)
        ptxt = page.evaluate("document.querySelector('#bli-panel').shadowRoot.querySelector('.panel').innerText")
        check("16 Stk" in ptxt and "Bestellungen" in ptxt, "Detail: Panel zeigt eigene Verkäufe (16 Stk)")
        sel = page.evaluate("document.querySelector('#bli-panel').shadowRoot.querySelector('tr.sel')?.dataset.color")
        check(sel == "11", f"Detail: gewählte Farbe 11 hervorgehoben (sel={sel})")
        check("Marktdaten werden geholt" in ptxt, "Detail: fehlender Zustand N wird angefordert")
        page.wait_for_function(
            "!document.querySelector('#bli-panel').shadowRoot.querySelector('.loading')"
            " && document.querySelector('#bli-panel').shadowRoot.querySelectorAll('tbody tr').length >= 2",
            timeout=40000,
        )
        rows = page.evaluate("[...document.querySelector('#bli-panel').shadowRoot.querySelectorAll('tbody tr')].map(r=>r.dataset.color+r.dataset.cond)")
        check("11N" in rows and "11U" in rows, f"Detail: nach Abruf beide Zustände da {rows}")
        page.locator("#bli-panel").screenshot(path=str(SHOTS / "chromium-item-panel.png"))
        pg_badges = page.locator("a[href*='catalogPG.asp'] + .bli-badge").count()
        check(pg_badges > 10, f"Detail: Farbliste hat {pg_badges} Badges")
        # Hashwechsel auf andere Farbe → Panel lädt neu und fordert Markt dafür an
        page.evaluate("location.hash = '#T=C&C=5'")
        page.wait_for_function("document.querySelector('#bli-panel').shadowRoot.querySelector('tr.sel')?.dataset.color === '5'"
                               " || document.querySelector('#bli-panel').shadowRoot.textContent.includes('geholt')", timeout=15000)
        check(True, "Detail: Farbwechsel per Hash lädt Panel neu")
        page.close()

        # 4) Setinventar: Badges je Teil + Zusammenfassung
        page = ctx.new_page()
        page.goto("https://www.bricklink.com/catalogItemInv.asp?S=31058-1")
        page.wait_for_function("document.querySelector('#bli-panel') && document.querySelector('#bli-panel').shadowRoot.querySelector('.setsum')", timeout=20000)
        ssum = page.evaluate("document.querySelector('#bli-panel').shadowRoot.querySelector('.setsum').innerText")
        m = re.search(r"(\d+) von (\d+) Lots", ssum)
        check(bool(m) and int(m.group(1)) == 6, f"Set: Zusammenfassung {ssum.strip()[:90]!r}")
        above = page.evaluate("(() => { const p = document.querySelector('#bli-panel'); const t = document.querySelector('tr.IV_ITEM').closest('table');"
                              " return p.nextElementSibling === t; })()")
        check(above, "Set: Panel steht direkt über der Teiletabelle (nicht über der Kopfzeile)")
        page.screenshot(path=str(SHOTS / "chromium-setinv.png"), clip={"x": 0, "y": 0, "width": 1280, "height": 800})
        page.close()

        # 5) Store-Seite (React, nur Bild-URLs): Badges in den Angebots-Zeilen
        page = ctx.new_page()
        page.goto('https://store.bricklink.com/SteinAberFein#/shop?o={"q":"brick 2 x 4"}')
        page.wait_for_function("document.querySelectorAll('article .bli-badge:not(.bli-loading)').length > 10", timeout=20000)
        arts = page.locator("article.item").count()
        sb = page.locator("article .bli-badge").count()
        check(sb >= arts - 2, f"Store: {sb} Badges in {arts} Angebotszeilen")
        black = page.evaluate("""[...document.querySelectorAll('article.item')].find(a => /PT\\/11\\/3001\\./.test(a.querySelector('img')?.src||''))?.querySelector('.bli-badge')?.innerText""")
        check(bool(black) and "16×" in black, f"Store: 3001 schwarz zeigt {black!r}")
        page.screenshot(path=str(SHOTS / "chromium-store.png"), clip={"x": 0, "y": 0, "width": 1280, "height": 800})
        page.close()

        # 6) Preis-Guide-Seite: Panel
        page = ctx.new_page()
        page.goto("https://www.bricklink.com/catalogPG.asp?P=3001&ColorID=11")
        page.wait_for_function("document.querySelector('#bli-panel')?.shadowRoot.querySelector('.grid')", timeout=15000)
        check(page.evaluate("document.querySelector('#bli-panel').parentElement !== document.body"),
              "Preis-Guide: Panel im Hauptinhalt, nicht am Seitenanfang")
        page.close()

        # 7) Popup: Top 10 und Signale
        page = ctx.new_page()
        page.goto(f"chrome-extension://{ext_id}/popup.html")
        page.wait_for_selector("#list li", timeout=10000)
        first = page.locator("#list li").first.inner_text()
        check("3001" in first, f"Popup: Top 1 = {first.strip()[:60]!r}")
        check("max@example.org" in page.locator("#who").inner_text(), "Popup: zeigt angemeldetes Konto")
        page.click("button[data-view=ladenhueter]")
        # (kein wait_for_function: die CSP der Erweiterungsseite verbietet eval)
        page.wait_for_selector("#list li:has-text('3666')", timeout=5000)
        check(True, "Popup: Ladenhüter-Liste zeigt 3666")
        page.screenshot(path=str(SHOTS / "chromium-popup.png"))
        page.close()
        ctx.close()


# ── Chromium mit eingeloggtem BrickLink-Profil (optional) ────────────────────


def run_own_pages(port: int) -> None:
    """Max' EIGENE Seiten (nur eingeloggt erreichbar) — echte BrickLink-DOMs, lokale Test-API.

    E2E_BL_PROFILE = Chromium-Profil mit BrickLink-Sitzung (wird kopiert, nie verändert),
    E2E_BL_ORDER   = eine Bestellnummer für die Detailseite. Screenshots enthalten
    Geschäftsdaten → nur in E2E_SHOTS, nie ins Repo.
    """
    from playwright.sync_api import sync_playwright

    src = os.environ.get("E2E_BL_PROFILE")
    if not src:
        print("\n== eigene Seiten: übersprungen (E2E_BL_PROFILE nicht gesetzt)")
        return
    print("\n== Chromium, eingeloggt (echte eigene Seiten)")
    prof = pathlib.Path(tempfile.mkdtemp(prefix="bli-own-")) / "p"
    shutil.copytree(src, prof, ignore=shutil.ignore_patterns("Singleton*", "*.lock", "Cache", "Code Cache", "GPUCache", "RunningChromeVersion"), symlinks=True, ignore_dangling_symlinks=True)
    ext = test_extension_copy(port)
    pages = [
        ("Inventar", "https://www.bricklink.com/v2/inventory_detail.page?catType=P&q=3001"),
        ("Wanted-List-Suche", "https://www.bricklink.com/v2/wanted/search.page?type=P"),
    ]
    if os.environ.get("E2E_BL_ORDER"):
        pages.append(("Bestelldetail", f"https://www.bricklink.com/orderDetail.asp?ID={os.environ['E2E_BL_ORDER']}"))
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(prof), channel="chromium", headless=os.environ.get("E2E_HEADED") != "1",
            args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            viewport={"width": 1366, "height": 900},
            # macOS: Cookies sind mit dem Schlüsselbund verschlüsselt; Playwrights Mock-Keychain
            # könnte sie nicht lesen → die Kopie wäre ausgeloggt.
            ignore_default_args=["--use-mock-keychain"],
        )
        ctx.add_cookies([{"name": "token", "value": TOKEN, "url": f"http://127.0.0.1:{port}"}])
        for name, url in pages:
            page = ctx.new_page()
            page.goto(url, timeout=60000, wait_until="networkidle")
            page.wait_for_timeout(3000)
            links = page.evaluate("[...document.querySelectorAll('a[href]')].filter(a => /catalogitem\\.page\\?[A-Z]=/i.test(a.getAttribute('href')) && a.textContent.trim() && !a.closest('.blButton,button')).length")
            try:
                page.wait_for_function("document.querySelectorAll('.bli-badge:not(.bli-loading)').length > 0", timeout=20000)
            except Exception:
                pass
            badges = page.locator(".bli-badge:not(.bli-loading)").count()
            errs = page.locator(".bli-badge.bli-error").count()
            check(links > 0 and badges >= 0.8 * links and errs == 0, f"{name}: {badges} Badges für {links} Item-Links, {errs} Fehler")
            page.screenshot(path=str(SHOTS / f"own-{name}.png"))
            page.close()
        ctx.close()


# ── Firefox ──────────────────────────────────────────────────────────────────


def run_firefox(port: int) -> None:
    from selenium import webdriver
    from selenium.webdriver.common.by import By
    from selenium.webdriver.firefox.options import Options
    from selenium.webdriver.support.ui import WebDriverWait

    print("\n== Firefox (echte bricklink.com-Seiten)")
    ext = test_extension_copy(port)
    xpi = shutil.make_archive(str(ext.parent / "bli"), "zip", ext)
    opts = Options()
    binary = os.environ.get("FIREFOX_BIN") or next(
        (b for b in ("/Applications/Nix Apps/Firefox.app/Contents/MacOS/firefox", "/Applications/Firefox.app/Contents/MacOS/firefox",
                     shutil.which("firefox") or "") if b and os.path.exists(b)), None)
    if binary:
        opts.binary_location = binary
    if os.environ.get("E2E_HEADED") != "1":
        opts.add_argument("-headless")
    drv = webdriver.Firefox(options=opts)
    try:
        print("  Firefox", drv.capabilities.get("browserVersion"))
        drv.install_addon(xpi, temporary=True)
        drv.get(f"http://127.0.0.1:{port}/bricklink-insights/healthz")
        drv.add_cookie({"name": "token", "value": TOKEN, "path": "/"})
        wait = WebDriverWait(drv, 40)

        drv.get("https://www.bricklink.com/v2/catalog/catalogitem.page?P=3001#T=C&C=11")
        host = wait.until(lambda d: d.find_elements(By.ID, "bli-panel") and d.find_element(By.ID, "bli-panel"))
        wait.until(lambda d: d.find_element(By.ID, "bli-panel").shadow_root.find_elements(By.CSS_SELECTOR, ".grid"))
        txt = drv.execute_script("return document.querySelector('#bli-panel').shadowRoot.querySelector('.panel').innerText")
        check("16 Stk" in txt, "Firefox Detail: Panel mit eigenen Verkäufen auf der ECHTEN Seite")
        drv.save_screenshot(str(SHOTS / "firefox-item.png"))

        drv.get("https://www.bricklink.com/v2/search.page?q=brick%202%20x%204#T=A")
        wait.until(lambda d: len(d.find_elements(By.CSS_SELECTOR, ".bli-badge:not(.bli-loading)")) > 10)
        n = len(drv.find_elements(By.CSS_SELECTOR, ".bli-badge"))
        b = drv.execute_script("return document.querySelector(\"a[href*='catalogitem.page?P=3001&'] + .bli-badge\")?.innerText")
        check(n > 10 and b and "16×" in b, f"Firefox Suche: {n} Badges, 3001 = {b!r}")
        drv.save_screenshot(str(SHOTS / "firefox-search.png"))
    finally:
        drv.quit()


if __name__ == "__main__":
    which = sys.argv[1:] or ["chromium", "own", "firefox"]
    port, _api = setup_backend()
    if "chromium" in which:
        run_chromium(port)
    if "own" in which:
        run_own_pages(port)
    if "firefox" in which:
        run_firefox(port)
    print(f"\nScreenshots: {SHOTS}")
    if FAILS:
        print(f"\n{len(FAILS)} FEHLGESCHLAGEN:\n  - " + "\n  - ".join(FAILS))
        sys.exit(1)
    print("\nE2E OK")
