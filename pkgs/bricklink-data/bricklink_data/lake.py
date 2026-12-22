"""Ablage: ein Parquet-Snapshot (zstd) pro Datensatz und Tag, dazu die Rohantworten.

    <root>/lake/<datensatz>/date=YYYY-MM-DD/<teil>.parquet
    <root>/raw/YYYY-MM-DD/<name>.zst

Snapshots sind unveränderlich; DuckDB liest sie direkt (kein Datenbankserver, der auf dem
knappen Node dauerhaft Speicher hält). Geschrieben wird über eine TSV-Zwischendatei, damit
auch 500.000 Zeilen nie als Python-Objekte im Speicher liegen.
"""

from __future__ import annotations

import csv
import os
import shutil
import uuid
from datetime import date, timedelta
from typing import Any, Iterable

import duckdb
import zstandard


def _q(path: str) -> str:
    return path.replace("'", "''")


class Lake:
    def __init__(self, root: str, memory: str = "384MB") -> None:
        self.root = root
        self._memory = memory
        self._tmp = os.path.join(root, "tmp")
        for sub in ("lake", "raw", "tmp"):
            os.makedirs(os.path.join(root, sub), exist_ok=True)

    def clean_tmp(self) -> None:
        """Reste abgebrochener Läufe. Nur beim Dienststart: ein `kubectl exec … run` daneben
        darf dem laufenden Job nicht die Zwischendateien wegräumen."""
        for name in os.listdir(self._tmp):
            path = os.path.join(self._tmp, name)
            shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)

    def con(self) -> duckdb.DuckDBPyConnection:
        """Eigenes Auslagerungsverzeichnis je Verbindung: DuckDB nennt die Dateien immer gleich
        (duckdb_temp_storage_*), nebeneinander laufende Instanzen (Index-Bau, Jobs, Seiten) überschrieben und
        löschten sie einander sonst — Lesefehler, falsche Werte, Segfault (2026-12-22). DuckDB legt das
        Verzeichnis erst beim ersten Auslagern an und löscht es mit der Verbindung."""
        con = duckdb.connect(":memory:")
        con.execute(f"SET memory_limit='{self._memory}'")
        con.execute("SET threads=2")
        con.execute(f"SET temp_directory='{_q(os.path.join(self._tmp, f'duckdb-{uuid.uuid4().hex}'))}'")
        con.execute("SET preserve_insertion_order=false")
        return con

    # ── Snapshots ──────────────────────────────────────────────────────────
    def dir(self, dataset: str, day: str | None = None) -> str:
        base = os.path.join(self.root, "lake", dataset)
        return os.path.join(base, f"date={day}") if day else base

    def days(self, dataset: str) -> list[str]:
        base = self.dir(dataset)
        if not os.path.isdir(base):
            return []
        return sorted(
            name[5:]
            for name in os.listdir(base)
            if name.startswith("date=") and any(f.endswith(".parquet") for f in os.listdir(os.path.join(base, name)))
        )

    def latest(self, dataset: str) -> str | None:
        days = self.days(dataset)
        return days[-1] if days else None

    def glob(self, dataset: str, day: str | None = None) -> str:
        """Pfadmuster für read_parquet: ein Tag oder alle."""
        return os.path.join(self.dir(dataset, day) if day else os.path.join(self.dir(dataset), "*"), "*.parquet")

    def write(
        self,
        dataset: str,
        day: str,
        columns: dict[str, str],
        rows: Iterable[Iterable[Any]],
        part: str = "data",
    ) -> int:
        """Schreibt einen Teil eines Tages-Snapshots atomar. Leere Eingabe schreibt nichts."""
        tsv = os.path.join(self._tmp, f"{uuid.uuid4().hex}.tsv")
        count = 0
        with open(tsv, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh, delimiter="\t", lineterminator="\n")
            for row in rows:
                writer.writerow(["" if v is None else v for v in row])
                count += 1
        try:
            if count == 0:
                return 0
            target = self.dir(dataset, day)
            os.makedirs(target, exist_ok=True)
            tmp = os.path.join(self._tmp, f"{uuid.uuid4().hex}.parquet")
            cols = ", ".join(f"'{name}': '{typ}'" for name, typ in columns.items())
            con = self.con()
            try:
                con.execute(
                    f"COPY (SELECT * FROM read_csv('{_q(tsv)}', delim='\t', header=false, "
                    f"auto_detect=false, quote='\"', escape='\"', nullstr='', columns={{{cols}}})) "
                    f"TO '{_q(tmp)}' (FORMAT parquet, COMPRESSION zstd)"
                )
            finally:
                con.close()
            os.replace(tmp, os.path.join(target, f"{part}.parquet"))
            return count
        finally:
            if os.path.exists(tsv):
                os.remove(tsv)

    def write_query(self, con: duckdb.DuckDBPyConnection, dataset: str, day: str, sql: str, part: str = "data") -> int:
        """Ergebnis einer Abfrage direkt als Tagesteil schreiben (atomar, ohne Umweg über Python) —
        für abgeleitete Datensätze mit vielen Zeilen (Beziehungsgraph)."""
        target = self.dir(dataset, day)
        os.makedirs(target, exist_ok=True)
        tmp = os.path.join(self._tmp, f"{uuid.uuid4().hex}.parquet")
        con.execute(f"COPY ({sql}) TO '{_q(tmp)}' (FORMAT parquet, COMPRESSION zstd)")
        n = con.execute(f"SELECT count(*) FROM read_parquet('{_q(tmp)}')").fetchone()[0]
        os.replace(tmp, os.path.join(target, f"{part}.parquet"))
        return n

    def temp_table(self, con: duckdb.DuckDBPyConnection, name: str, columns: dict[str, str], rows: Iterable[Iterable[Any]]) -> int:
        """Python-Zeilen als TEMP-Tabelle — über eine TSV-Datei, weil DuckDB große Listen als
        Parameter extrem langsam bindet (30.000 Ziele: 63 s gegen 0,1 s)."""
        tsv = os.path.join(self._tmp, f"{uuid.uuid4().hex}.tsv")
        count = 0
        try:
            with open(tsv, "w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh, delimiter="\t", lineterminator="\n")
                for row in rows:
                    writer.writerow(["" if v is None else v for v in row])
                    count += 1
            cols = ", ".join(f"'{n}': '{t}'" for n, t in columns.items())
            con.execute(
                f"CREATE OR REPLACE TEMP TABLE {name} AS SELECT * FROM read_csv('{_q(tsv)}', delim='\t', header=false, "
                f"auto_detect=false, quote='\"', escape='\"', nullstr='', columns={{{cols}}})"
            )
        finally:
            if os.path.exists(tsv):
                os.remove(tsv)
        return count

    def ingest_csv_gz(self, dataset: str, day: str, source_path: str, part: str = "data") -> int:
        """Eine (gzip-)CSV-Datei als Tages-Snapshot ablegen. DuckDB erkennt Spalten und Typen
        selbst und streamt — auch die 1,3 Mio Zeilen von inventory_parts passen ins Limit."""
        target = self.dir(dataset, day)
        os.makedirs(target, exist_ok=True)
        tmp = os.path.join(self._tmp, f"{uuid.uuid4().hex}.parquet")
        con = self.con()
        try:
            con.execute(
                f"COPY (SELECT * FROM read_csv('{_q(source_path)}', auto_detect=true, header=true, "
                "sample_size=-1)) "
                f"TO '{_q(tmp)}' (FORMAT parquet, COMPRESSION zstd)"
            )
            count = con.execute(f"SELECT count(*) FROM read_parquet('{_q(tmp)}')").fetchone()[0]
        finally:
            con.close()
        os.replace(tmp, os.path.join(target, f"{part}.parquet"))
        return int(count)

    # ── Rohantworten ───────────────────────────────────────────────────────
    def archive_raw(self, day: str, name: str, data: bytes) -> str:
        target = os.path.join(self.root, "raw", day)
        os.makedirs(target, exist_ok=True)
        path = os.path.join(target, f"{name}.zst")
        tmp = path + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(zstandard.ZstdCompressor(level=10).compress(data))
        os.replace(tmp, path)
        return path

    def prune_raw(self, keep_days: int) -> int:
        """Rohantworten löschen, die älter als keep_days sind. 0 = nie (Vorgabe)."""
        if keep_days <= 0:
            return 0
        cutoff = (date.today() - timedelta(days=keep_days)).isoformat()
        base = os.path.join(self.root, "raw")
        removed = 0
        for name in os.listdir(base):
            if name < cutoff:
                shutil.rmtree(os.path.join(base, name), ignore_errors=True)
                removed += 1
        return removed

    def prune(self, dataset: str, keep_days: int, protect: Iterable[str | None] = ()) -> int:
        """Tagesstände älter als keep_days löschen; 0 = nie (Vorgabe). `protect` (z.B. der Tag,
        auf den ein Snapshot-Zeiger zeigt) bleibt immer stehen."""
        if keep_days <= 0:
            return 0
        cutoff = (date.today() - timedelta(days=keep_days)).isoformat()
        keep = {d for d in protect if d}
        removed = 0
        for day in self.days(dataset):
            if day < cutoff and day not in keep:
                shutil.rmtree(self.dir(dataset, day), ignore_errors=True)
                removed += 1
        return removed

    def usage(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for sub in ("lake", "raw"):
            total = 0
            for dirpath, _dirs, files in os.walk(os.path.join(self.root, sub)):
                total += sum(os.path.getsize(os.path.join(dirpath, f)) for f in files)
            out[sub] = total
        return out
