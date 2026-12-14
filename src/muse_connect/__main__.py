"""Allow running MuseConnect via `python -m muse_connect`."""

from muse_connect.main import cli

if __name__ == "__main__":
    raise SystemExit(cli())
