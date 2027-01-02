"""``python -m world`` runs the CLI, like the ``world`` script."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
