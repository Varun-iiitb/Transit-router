"""Enable ``python -m transit_router`` to invoke the CLI."""

from transit_router.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
