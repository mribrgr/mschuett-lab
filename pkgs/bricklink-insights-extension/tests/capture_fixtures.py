"""Echte BrickLink-Seiten als Test-Fixtures sichern (einmalig / nach DOM-Änderungen bei BL).

Hängt sich per CDP an einen laufenden Chromium (Standard http://127.0.0.1:9333, der
Store braucht eine Sitzung, die die AWS-WAF-Challenge schon bestanden hat), lädt jede
Seite, wartet aufs Rendern und speichert das DOM MINIMIERT: keine Skripte, Styles,
iframes, Formulare, Kopf-/Fußzeilen (dort stehen Kontoname/Warenkorb) — das Repo ist
öffentlich. Übrig bleibt die Struktur, an der die Erweiterung Items erkennt.

    python tests/capture_fixtures.py [cdp-url]
"""

import pathlib
import re
import sys
import time

from playwright.sync_api import sync_playwright

HERE = pathlib.Path(__file__).parent / "fixtures"

PAGES = {
    "item_3001.html": ("https://www.bricklink.com/v2/catalog/catalogitem.page?P=3001#T=C&C=11", "#item-name-title"),
    "search_brick.html": ("https://www.bricklink.com/v2/search.page?q=brick%202%20x%204#T=A", "td.pspItemClick"),
    "setinv_31058.html": ("https://www.bricklink.com/catalogItemInv.asp?S=31058-1", "tr.IV_ITEM"),
    "pg_3001_11.html": ("https://www.bricklink.com/catalogPG.asp?P=3001&ColorID=11", "a[href*='catalogitem.page']"),
    "store_shop.html": (
        'https://store.bricklink.com/SteinAberFein#/shop?o={"q":"brick 2 x 4","sort":0,"pgSize":25,"showHomeItems":0}',
        "article.item",
    ),
}

STRIP_JS = r"""
() => {
  // ⚠️ KEIN `form`: das Setinventar steht komplett in einem <form>.
  const kill = 'script,style,link,noscript,iframe,svg,video,select,option,input,textarea,button,'
    + '#js-blp-header,#bl-footer,.blp-nav,.blp-footer,header,footer,#blp-header,.bl-media-header,.store-header,'
    + '.dropdown-list,#idFavoriteStoreList,[class*="cookie"],[id*="cookie"],[class*="cart"],[class*="Cart"]';
  document.querySelectorAll(kill).forEach(e => e.remove());
  // Riesige Tabellen (Preis-Guide: tausende Einzelverkäufe) auf 40 Zeilen kürzen
  document.querySelectorAll('tbody').forEach(tb => { [...tb.rows].slice(40).forEach(r => r.remove()); });
  // Inline-Handler/-Styles und Bilder (außer Item-Bildern, die der Store-Erkennung dienen)
  document.querySelectorAll('*').forEach(e => {
    for (const a of [...e.attributes]) if (/^on|^style$|^data-react/.test(a.name)) e.removeAttribute(a.name);
  });
  document.querySelectorAll('img').forEach(i => { if (!/ItemImage\//.test(i.getAttribute('src')||'')) i.remove(); });
  document.querySelectorAll('meta').forEach(m => { if (m.getAttribute('charset') === null) m.remove(); });
  return '<!doctype html>\n' + document.documentElement.outerHTML;
}
"""


def main(cdp: str) -> None:
    HERE.mkdir(exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(cdp)
        page = browser.contexts[0].new_page()
        for name, (url, sel) in PAGES.items():
            page.goto(url, timeout=60000)
            page.wait_for_selector(sel, state="attached", timeout=45000)
            time.sleep(2)
            html = page.evaluate(STRIP_JS)
            # Kommentare (React-Marker) raus, Leerraum eindampfen
            html = re.sub(r"<!--.*?-->", "", html, flags=re.S)
            html = re.sub(r"[ \t]*\n[\s]*", "\n", html)
            (HERE / name).write_text(html)
            print(f"{name}: {len(html)} Bytes")
        page.close()


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:9333")
