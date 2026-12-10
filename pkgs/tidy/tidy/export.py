"""Export = die Config (``<collection>.nix`` und ``.json``).

Nur wirksame Aktionen. Stapelregeln tragen die konkrete Liste der Dateinamen
zum Zeitpunkt des Exports, beschränkt auf Dateien mit ``m <= am`` (und ohne
die „große Datei“, die immer eine eigene Karte hat) — das NAS-Werkzeug braucht
so keine Klassifikation, und später hinzugekommene Dateien werden nie
mitgerissen.
"""

from __future__ import annotations

import json
import re

from . import kinds, places
from .cards import D_B, D_ID, Ctx
from .store import is_big, now_iso, split_path

_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def nix_str(s: str) -> str:
    """Nix-String in doppelten Anführungszeichen, korrekt escaped.

    ``\\`` → ``\\\\``, ``"`` → ``\\"``, ``$`` → ``\\$`` (deckt ``${`` ab),
    Zeilenumbruch/Wagenrücklauf/Tab → ``\\n``/``\\r``/``\\t``. Andere
    Steuerzeichen und Unicode bleiben roh (Nix-Strings sind Bytefolgen).
    """
    out = (
        s.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{out}"'


def fmt_bin(n: int) -> str:
    """Bytes binär mit deutschem Dezimalkomma: „2,1 GiB“, „486 MiB“."""
    units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]
    v = float(n)
    i = 0
    while v >= 1024 and i < len(units) - 1:
        v /= 1024
        i += 1
    if i == 0:
        return f"{int(v)} B"
    txt = f"{v:.1f}" if v < 10 else f"{v:.0f}"
    return txt.replace(".", ",") + " " + units[i]


def _comment(s: str) -> str:
    return _CTRL.sub(" ", s)


def iter_rules(ctx: Ctx, c, stats: dict, with_files: bool = True):
    """Regeln einzeln erzeugen (sortiert nach root, path, kind).

    Zählt nebenbei ``stats["rules"]`` und ``stats["orphaned"]``.
    """
    inf = ctx.info
    stats.setdefault("rules", 0)
    stats.setdefault("orphaned", 0)
    keys = sorted((k for k, r in ctx.rows.items() if r.effective), key=lambda k: (k[0], k[1], k[3]))
    for key in keys:
        r = ctx.rows.get(key)
        if r is None or not r.effective:
            continue
        e: dict = {"root": r.root, "path": r.path}
        wi = inf.root_index(r.root)
        if r.type == "pile":
            e["kind"] = r.kind
            names: list[str] = []
            d = ctx.store.dir_by_path(c, inf, wi, r.path) if wi is not None else None
            k = kinds.KIND_INDEX.get(r.kind)
            if d is not None and k is not None:
                for name, s, m in c.execute(
                    f"SELECT name, s, m FROM {inf.f} WHERE dir=? AND k=? ORDER BY name", (d[D_ID], k)
                ):
                    if m <= r.at_epoch and not is_big(s, d[D_B]):
                        names.append(name)
                        if not with_files:
                            break
            if not names:
                stats["orphaned"] += 1
            if with_files:
                e["files"] = names
        else:
            exists = False
            if wi is not None:
                if r.type == "folder":
                    exists = ctx.store.dir_by_path(c, inf, wi, r.path) is not None
                else:
                    exists = ctx.store.file_by_path(c, inf, wi, r.path)[1] is not None
            if not exists:
                stats["orphaned"] += 1
        e["action"] = r.action
        e["by"] = r.by
        e["at"] = r.at
        if r.note:
            e["note"] = r.note
        stats["rules"] += 1
        yield e


def count_orphans(ctx: Ctx, c) -> int:
    stats: dict = {}
    for _ in iter_rules(ctx, c, stats, with_files=False):
        pass
    return stats["orphaned"]


def _meta(ctx: Ctx, c, public_url: str, stats: dict) -> dict:
    fs = ctx.progress(c)
    a = fs["actions"]
    open_pct = round(100 * a["open"]["n"] / fs["files"]) if fs["files"] else 0
    return {
        "public_url": public_url,
        "rules": stats.get("rules", 0),
        "orphaned": stats.get("orphaned", 0),
        "delete_b": a["delete"]["b"],
        "archive_b": a["archive"]["b"],
        "private_b": a["private"]["b"],
        "open_pct": open_pct,
    }


def build(ctx: Ctx, c, public_url: str, generated: str | None = None) -> tuple[dict, dict]:
    """(Daten, Kopf-Statistik) als Ganzes — für Tests und kleine Bestände."""
    stats: dict = {}
    rules = list(iter_rules(ctx, c, stats))
    data = {"collection": ctx.s, "generated": generated or now_iso(), "indexState": ctx.info.generated or "", "rules": rules}
    plc = places.export_rows(c, ctx.s)
    if plc:
        data["places"] = plc
    return data, _meta(ctx, c, public_url, stats)


def stream(ctx: Ctx, c, public_url: str, fmt: str, generated: str | None = None):
    """Export Stück für Stück (für die HTTP-Antwort, chunked). Zwei Durchläufe:
    erst zählen (für den Kopfkommentar), dann Regeln einzeln ausgeben."""
    head = {"collection": ctx.s, "generated": generated or now_iso(), "indexState": ctx.info.generated or ""}
    plc = places.export_rows(c, ctx.s)
    if fmt == "nix":
        stats: dict = {}
        for _ in iter_rules(ctx, c, stats, with_files=False):
            pass
        doc = _nix_doc(head, ["\0"] if stats["rules"] else [], _meta(ctx, c, public_url, stats), plc)
        pre, _, post = doc.partition("\0")
        yield pre if stats["rules"] else doc
        if not stats["rules"]:
            return
        first = True
        for e in iter_rules(ctx, c, {}):
            yield ("" if first else "\n") + _rule_nix(e, "    ")
            first = False
        yield post
        return
    doc = _json_doc(head, ["\0"], plc)
    pre, _, post = doc.partition("    \0")
    rules = iter_rules(ctx, c, {})
    first = next(rules, None)
    if first is None:
        yield _json_doc(head, [], plc)
        return
    yield pre + "    " + _rule_json(first)
    for e in rules:
        yield ",\n    " + _rule_json(e)
    yield post


def render(ctx: Ctx, c, public_url: str, fmt: str, generated: str | None = None) -> str:
    """Export als Text, Regel für Regel erzeugt (speicherschonend)."""
    stats: dict = {}
    head = {"collection": ctx.s, "generated": generated or now_iso(), "indexState": ctx.info.generated or ""}
    plc = places.export_rows(c, ctx.s)
    if fmt == "nix":
        body = [_rule_nix(e, "    ") for e in iter_rules(ctx, c, stats)]
        return _nix_doc(head, body, _meta(ctx, c, public_url, stats), plc)
    body = [_rule_json(e) for e in iter_rules(ctx, c, stats)]
    return _json_doc(head, body, plc)


def _rule_nix(e: dict, ind: str) -> str:
    parts = []
    for k in ("root", "path", "kind"):
        if k in e:
            parts.append(f"{k} = {nix_str(e[k])};")
    tail = []
    for k in ("action", "by", "at", "note"):
        if k in e:
            tail.append(f"{k} = {nix_str(e[k])};")
    if "files" in e and len(e["files"]) > 4:
        inner = ind + "  "
        lines = [ind + "{", inner + " ".join(parts), inner + "files = ["]
        lines += [inner + "  " + nix_str(n) for n in e["files"]]
        lines += [inner + "];", inner + " ".join(tail), ind + "}"]
        return "\n".join(lines)
    if "files" in e:
        lst = " ".join(nix_str(n) for n in e["files"])
        parts.append(f"files = [ {lst} ];" if lst else "files = [ ];")
    return f"{ind}{{ {' '.join(parts + tail)} }}"


def _nix_doc(head: dict, body: list[str], meta: dict, plc: list[dict] | None = None) -> str:
    s = head["collection"]
    head2 = (
        f"# Index state {_comment(head['indexState'])} · {meta['rules']} {'rule' if meta['rules'] == 1 else 'rules'}"
        f" · delete {fmt_bin(meta['delete_b'])} · archive {fmt_bin(meta['archive_b'])}"
        + (f" · private {fmt_bin(meta['private_b'])}" if meta.get("private_b") else "")
        + f" · open {meta['open_pct']} %"
    )
    if meta.get("orphaned"):
        head2 += f" · {meta['orphaned']} orphaned"
    lines = [
        f'# Tidy decisions for "{s}" — generated by {_comment(meta.get("public_url") or "tidy")} at {_comment(head["generated"])}',
        head2,
        f"# Location: nix-config/homelab/tidy/{s}.nix — apply on the NAS: sudo tidy plan {s}",
        "{",
        f"  collection = {nix_str(s)};",
        f"  generated = {nix_str(head['generated'])};",
        f"  indexState = {nix_str(head['indexState'])};",
    ]
    if body:
        lines.append("  rules = [")
        lines.extend(body)
        lines.append("  ];")
    else:
        lines.append("  rules = [ ];")
    if plc:  # Orte ergänzen (angewendet auf dem Mac: photos-geotag manuell)
        lines.append("  places = [")
        lines.extend(_place_nix(e, "    ") for e in plc)
        lines.append("  ];")
    lines.append("}")
    return "\n".join(lines) + "\n"


def _place_nix(e: dict, ind: str) -> str:
    parts = [f"root = {nix_str(e['root'])};", f"path = {nix_str(e['path'])};"]
    if "lat" in e:
        parts.append(f"lat = {e['lat']!r};")
        parts.append(f"lon = {e['lon']!r};")
    for k in ("text", "by", "at"):
        if e.get(k):
            parts.append(f"{k} = {nix_str(e[k])};")
    return f"{ind}{{ {' '.join(parts)} }}"


def _rule_json(e: dict) -> str:
    return json.dumps(e, ensure_ascii=False, separators=(", ", ": "))


def _json_doc(head: dict, body: list[str], plc: list[dict] | None = None) -> str:
    j = lambda v: json.dumps(v, ensure_ascii=False)  # noqa: E731
    out = ["{", f'  "collection": {j(head["collection"])},', f'  "generated": {j(head["generated"])},',
           f'  "indexState": {j(head["indexState"])},']
    if body:
        out.append('  "rules": [')
        out.append(",\n".join("    " + b for b in body))
        out.append("  ]")
    else:
        out.append('  "rules": []')
    if plc:
        out[-1] += ","
        out.append('  "places": [')
        out.append(",\n".join("    " + _rule_json(e) for e in plc))
        out.append("  ]")
    out.append("}")
    return "\n".join(out) + "\n"


def to_nix(data: dict, meta: dict) -> str:
    head = {k: data[k] for k in ("collection", "generated", "indexState")}
    return _nix_doc(head, [_rule_nix(e, "    ") for e in data["rules"]], meta, data.get("places"))


def to_json(data: dict) -> str:
    head = {k: data[k] for k in ("collection", "generated", "indexState")}
    return _json_doc(head, [_rule_json(e) for e in data["rules"]], data.get("places"))


__all__ = ["build", "render", "count_orphans", "to_nix", "to_json", "nix_str", "fmt_bin", "split_path"]
