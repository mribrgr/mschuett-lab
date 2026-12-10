"""Einstieg: ``tidy`` bzw. ``python -m tidy``.

Umgebung: TIDY_DATA, TIDY_CONFIG, TIDY_UI_ADDR (127.0.0.1:8080),
TIDY_SYNC_ADDR (0.0.0.0:8081), TIDY_PREVIEW_DIR ($TIDY_DATA/previews), TIDY_USER_HEADER
(X-Forwarded-Preferred-Username), TIDY_DEV_USER (nur Entwicklung).
"""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0
    if argv and argv[0] in ("--version", "-V"):
        from . import __version__

        print(__version__)
        return 0
    from .server import serve

    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
