"""Speicherhungriges in einem eigenen Prozess: endet er, ist sein Speicher zurück.

Im Dienst selbst behielt glibc nach Index-Bau und Tageslauf 0,7–1,1 GB; auf dem 8-GB-Node riss das alle
paar Stunden Argo CD, Postgres & Co. mit in den OOM (2026-12-29). Kein `multiprocessing`: fork verträgt sich
nicht mit den DuckDB-Threads, spawn lädt das Startskript erneut."""

from __future__ import annotations

import os
import pickle
import subprocess
import sys
from typing import Any, Callable

from .context import Context


def run(ctx: Context, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """`fn(ctx, *args, **kwargs)` im Kindprozess; `fn` muss eine Modulfunktion sein. Fehler kommen unverändert zurück."""
    proc = subprocess.run(
        [sys.executable, "-m", "bricklink_data.worker"],
        input=pickle.dumps((ctx.settings, fn, args, kwargs)),
        stdout=subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(p or os.getcwd() for p in sys.path)},
        check=False,
    )
    if proc.returncode:
        raise RuntimeError(f"Arbeitsprozess für {fn.__module__} endete mit {proc.returncode} (-9: Speicher voll)")
    ok, value = pickle.loads(proc.stdout)
    if ok:
        return value
    raise value


def _child() -> None:
    import logging

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    # stdout gehört dem Ergebnis, auch gegen C-Code: DuckDB schreibt seine Fortschrittsanzeige direkt auf fd 1.
    out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    settings, fn, args, kwargs = pickle.load(sys.stdin.buffer)
    try:
        result = (True, fn(Context.open(settings), *args, **kwargs))
    except Exception as exc:  # noqa: BLE001 - der Aufrufer entscheidet
        logging.getLogger("bricklink-data.worker").exception("%s fehlgeschlagen", fn.__module__)
        result = (False, exc)
    try:
        data = pickle.dumps(result)
        pickle.loads(data)
    except Exception:  # noqa: BLE001 - Ausnahmen mit eigenem Konstruktor überstehen pickle nicht immer
        data = pickle.dumps((False, RuntimeError(f"{type(result[1]).__name__}: {result[1]}")))
    with out:
        out.write(data)


if __name__ == "__main__":
    _child()
