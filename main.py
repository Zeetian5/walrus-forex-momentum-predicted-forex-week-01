"""Walrus Forex Momentum entrypoint.

The trading decisions for this bot are prepared ahead of time and stored
in PREDICTED.json.  This entrypoint has one narrow job: publish that file
to the output location the sandbox collects, byte for byte, so repeated
runs produce identical results.

In the sandbox the source is /bot/PREDICTED.json and the destination is
/output/PREDICTED.json.  For a local check, when the sandbox source is
absent, the PREDICTED.json sitting beside this file is used instead and
the copy lands in ./output (or /output when that directory exists).

Only the standard library is used and no network access is attempted.
"""

from pathlib import Path

SANDBOX_SOURCE = Path("/bot/PREDICTED.json")
SANDBOX_OUTPUT_DIR = Path("/output")
MANIFEST_NAME = "PREDICTED.json"


def choose_source() -> Path:
    """Return the manifest to publish, preferring the sandbox location."""
    if SANDBOX_SOURCE.is_file():
        return SANDBOX_SOURCE
    return Path(__file__).resolve().parent / MANIFEST_NAME


def choose_destination(source: Path) -> Path:
    """Return where the manifest copy belongs for the given source."""
    if source == SANDBOX_SOURCE or SANDBOX_OUTPUT_DIR.is_dir():
        return SANDBOX_OUTPUT_DIR / MANIFEST_NAME
    return Path.cwd() / "output" / MANIFEST_NAME


def publish(source: Path, destination: Path) -> None:
    """Copy the manifest bytes unchanged, creating the folder if needed."""
    payload = source.read_bytes()
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(payload)


def main() -> int:
    source = choose_source()
    publish(source, choose_destination(source))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
