"""Run the operator entry point without installing a package."""
from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
