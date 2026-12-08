"""ASGI and command-line entry point for the VRCForge dashboard."""
from backend.host.composition import app, main

__all__ = ["app", "main"]


if __name__ == "__main__":
    raise SystemExit(main())
