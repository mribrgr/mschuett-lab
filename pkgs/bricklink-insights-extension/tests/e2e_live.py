"""Live-E2E gegen PRODUKTION: echte bricklink.com-Seiten, echte Insights-API, echte Shopdaten.

Die Erweiterung wird UNVERÄNDERT geladen (Produktions-Manifest, Produktions-Hosts). Zwei Wege:
  * E2E_CDP=http://127.0.0.1:9333 — an einen laufenden Chromium hängen, der mit
    --load-extension=<extension/> gestartet ist und in dem man sich normal im Chat angemeldet
    hat. Der ehrlichste Test: echte Sitzung, echtes Cookie, nichts nachgebaut.
  * E2E_OWUI_TOKEN=… — eigener Chromium, Token als Cookie `token` auf E2E_BASE gesetzt.

    E2E_CDP=http://127.0.0.1:9333 E2E_STORE=steinaberfein \
      nix develop .#bricklink-insights-e2e -c python pkgs/bricklink-insights-extension/tests/e2e_live.py

Geprüft wird nur, was ohne Kenntnis der Zahlen sicher ist: Anmeldung klappt, Panel/Badges
erscheinen ohne Fehler, die Zahlen im Panel stimmen mit der API überein.
"""

import json
import os
import pathlib
import sys
import tempfile
import urllib.request

from playwright.sync_api import sync_playwright

HERE = pathlib.Path(__file__).resolve().parent
EXT = HERE.parent / "extension"
SHOTS = pathlib.Path(os.environ.get("E2E_SHOTS", HERE.parent / "e2e-shots"))
TOKEN = os.environ.get("E2E_OWUI_TOKEN", "")
CDP = os.environ.get("E2E_CDP", "")
# Kopie eines Profils, in dem man im Chat (und ggf. bei BrickLink) angemeldet ist — stört den
# laufenden Browser nicht.
PROFILE = os.environ.get("E2E_PROFILE", "")
BASE = os.environ.get("E2E_BASE", "https://chat.steinaberfein.de").rstrip("/")
STORE = os.environ.get("E2E_STORE", "")
FAILS = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        FAILS.append(what)


SW = None


def api(path):
    if CDP or PROFILE:
        # `handle` ist im klassischen Service-Worker-Skript global; es nimmt dieselbe Anmeldung.
        msg = {"/me": {"type": "me"}}.get(path)
        if msg is None and path.startswith("/top"):
            msg = {"type": "top", "metric": "orders", "days": 365, "limit": 5}
        if msg is None and path.startswith("/item/"):
            _, _, t, no = path.split("?")[0].split("/")
            msg = {"type": "item", "t": t, "no": no, "market": False}
        return SW.evaluate(f"handle({json.dumps(msg)})")
    url = f"{BASE}/bricklink-insights/api/v1{path}" + (("&" if "?" in path else "?") + f"store={STORE}" if STORE else "")
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def main():
    SHOTS.mkdir(parents=True, exist_ok=True)
    global SW
    with sync_playwright() as p:
        if CDP:
            browser = p.chromium.connect_over_cdp(CDP)
            ctx = browser.contexts[0]
            sws = [w for w in ctx.service_workers if w.url.endswith("/background.js")]
            if sws:
                sw = sws[0]
            else:
                # MV3-Worker schläft nach ~30 s Leerlauf; eine BrickLink-Seite weckt ihn (Content-Script).
                with ctx.expect_event("serviceworker", timeout=30000) as ev:
                    wake = ctx.new_page()
                    wake.goto("https://www.bricklink.com/v2/catalog/catalogitem.page?P=3024", timeout=60000)
                sw = ev.value
                wake.close()
        elif PROFILE:
            import shutil

            prof = pathlib.Path(tempfile.mkdtemp(prefix="bli-live-")) / "p"
            shutil.copytree(PROFILE, prof, symlinks=True, ignore_dangling_symlinks=True,
                            ignore=shutil.ignore_patterns("Singleton*", "*.lock", "Cache", "Code Cache", "GPUCache", "RunningChromeVersion"))
            ctx = p.chromium.launch_persistent_context(
                str(prof), channel="chromium", headless=os.environ.get("E2E_HEADED") != "1",
                args=[f"--disable-extensions-except={EXT}", f"--load-extension={EXT}"],
                viewport={"width": 1366, "height": 900}, device_scale_factor=2,
                ignore_default_args=["--use-mock-keychain"],  # sonst sind die Cookies unlesbar
            )
            sw = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event("serviceworker", timeout=15000)
        else:
            ctx = p.chromium.launch_persistent_context(
                tempfile.mkdtemp(prefix="bli-live-"), channel="chromium", headless=os.environ.get("E2E_HEADED") != "1",
                args=[f"--disable-extensions-except={EXT}", f"--load-extension={EXT}"],
                viewport={"width": 1366, "height": 900}, device_scale_factor=2,
            )
            sw = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event("serviceworker", timeout=15000)
            ctx.add_cookies([{"name": "token", "value": TOKEN, "url": BASE + "/"}])
        SW = sw
        sw.evaluate(f"chrome.storage.local.set({json.dumps({'baseUrl': BASE, 'store': STORE})})")
        me = api("/me")
        check(bool(me.get("email")), f"API /me: {me.get('email')} · Shop {me.get('store')} · {me.get('freshness')}")
        top = api("/top?metric=orders&days=365&limit=5")["rows"]
        check(len(top) > 0, f"API /top: {len(top)} Zeilen, Spitze {top[0]['item_no'] if top else '-'}")
        pick = top[0]

        # Detailseite des meistverkauften Teils
        t, no, c = pick["item_type"], pick["item_no"], pick.get("color_id")
        url = f"https://www.bricklink.com/v2/catalog/catalogitem.page?{t}={no}" + (f"#T=C&C={c}" if t == "P" and c is not None else "")
        page = ctx.new_page()
        page.goto(url, timeout=60000)
        page.wait_for_function("document.querySelector('#bli-panel')?.shadowRoot.querySelector('.grid, .err, .muted')", timeout=30000)
        txt = page.evaluate("document.querySelector('#bli-panel').shadowRoot.querySelector('.panel').innerText")
        detail = api(f"/item/{t}/{no}?market=0")
        want = f"{detail['totals']['qty_365']} Stk"
        check(want in txt, f"Live-Detail {t} {no}: Panel zeigt {want} (wie die API)")
        check("Nicht angemeldet" not in txt and "abgelaufen" not in txt, "Live-Detail: kein Anmeldefehler")
        page.wait_for_timeout(1500)
        page.screenshot(path=str(SHOTS / "live-item.png"), clip={"x": 0, "y": 80, "width": 1366, "height": 560})
        page.close()

        # Suche nach dem Namen → Badges, der gesuchte Artikel hat Verkäufe
        page = ctx.new_page()
        page.goto(f"https://www.bricklink.com/v2/search.page?q={urllib.parse.quote(no)}#T=A", timeout=60000)
        page.wait_for_function("document.querySelectorAll('.bli-badge:not(.bli-loading)').length > 0", timeout=30000)
        errs = page.locator(".bli-badge.bli-error").count()
        n = page.locator(".bli-badge").count()
        check(n > 0 and errs == 0, f"Live-Suche: {n} Badges, {errs} Fehler")
        page.screenshot(path=str(SHOTS / "live-search.png"), clip={"x": 0, "y": 0, "width": 1366, "height": 900})
        page.close()

        # Setinventar (öffentlich)
        page = ctx.new_page()
        page.goto("https://www.bricklink.com/catalogItemInv.asp?S=31058-1", timeout=60000)
        page.wait_for_function("document.querySelector('#bli-panel')?.shadowRoot.querySelector('.setsum')", timeout=30000)
        ssum = page.evaluate("document.querySelector('#bli-panel').shadowRoot.querySelector('.setsum').innerText")
        check("Lots" in ssum, f"Live-Setinventar: {ssum.strip()[:110]}")
        page.screenshot(path=str(SHOTS / "live-setinv.png"), clip={"x": 0, "y": 0, "width": 1366, "height": 900})
        page.close()

        # Popup
        ext_id = sw.url.split("/")[2]
        page = ctx.new_page()
        page.goto(f"chrome-extension://{ext_id}/popup.html")
        page.wait_for_selector("#list li", timeout=15000)
        check(page.locator("#list li").count() > 0, f"Live-Popup: Top-Liste, 1. {page.locator('#list li').first.inner_text()[:60]!r}")
        page.screenshot(path=str(SHOTS / "live-popup.png"))
        page.close()
        if not CDP:
            ctx.close()
    if FAILS:
        print(f"\n{len(FAILS)} FEHLGESCHLAGEN")
        sys.exit(1)
    print("\nLIVE-E2E OK")


if __name__ == "__main__":
    import urllib.parse  # noqa: F401  (für quote oben)

    main()
