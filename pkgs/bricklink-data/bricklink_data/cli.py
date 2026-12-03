"""bricklink-data serve | run <job|daily> | status | probe | tool <name> [k=v …]"""

from __future__ import annotations

import argparse
import json
import logging
import sys

from . import jobs, tools
from .context import Context


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bricklink-data", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="HTTP-Dienst und Zeitplan")
    run = sub.add_parser("run", help="einen Job sofort ausführen")
    run.add_argument("job", choices=[*jobs.JOBS, "daily"])
    run.add_argument("--day", help="Stichtag (YYYY-MM-DD), Standard heute")
    run.add_argument("--force", action="store_true", help="daily: auch schon erfolgreiche Jobs wiederholen")
    sub.add_parser("status", help="Zustand als JSON")
    sub.add_parser("probe", help="Zugänge live prüfen (ein API-Call pro Shop)")
    tool = sub.add_parser("tool", help="ein Werkzeug als JSON (wie /api/tools/<name>)")
    tool.add_argument("name", choices=list(tools.TOOLS))
    tool.add_argument("params", nargs="*", help="k=v")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    ctx = Context.open()

    if args.cmd == "serve":
        from .server import serve

        serve(ctx)
        return 0
    if args.cmd == "run":
        try:
            result = (
                jobs.run_daily(ctx, args.day, args.force) if args.job == "daily" else jobs.run_job(ctx, args.job, args.day)
            )
        except jobs.Busy as exc:
            print(exc, file=sys.stderr)
            return 2
        print(json.dumps(result, indent=2, default=str, ensure_ascii=False))
        failed = [r for r in (result.values() if args.job == "daily" else [result]) if not r.get("ok", True)]
        return 1 if failed else 0
    if args.cmd == "probe":
        from . import probe

        result = probe.run(ctx)
        print(json.dumps(result, indent=2, default=str, ensure_ascii=False))
        return 0 if all(e.get("web") == "ok" and e.get("api") == "ok" for e in result.values()) else 1
    if args.cmd == "status":
        print(json.dumps(jobs.status(ctx), indent=2, default=str, ensure_ascii=False))
        return 0
    params = dict(p.split("=", 1) for p in args.params if "=" in p)
    print(json.dumps(tools.run(ctx, args.name, params), indent=2, default=str, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
