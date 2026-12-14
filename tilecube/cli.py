"""`tilecube` command: only a dispatcher. Every command is a module with `main(argv)` that also runs on its own
(`python -m tilecube.<module>`); this file holds no logic, so the two ways are the same code.

    tilecube tune      -> tilecube/tune.py       tile size / alignment search, configured grid, plot
    tilecube catalog   -> tilecube/catalog.py    tiles (default: tiles.parquet + coverage csv + map png/html) | regions
    tilecube backfill  -> tilecube/backfill.py   build + validate + register tiles from the scene stores
    tilecube runner    -> tilecube/runner.py     daily update of registered tiles
    tilecube retrieve  -> tilecube/retrieve.py   get | locate
"""
from __future__ import annotations

import importlib
import sys

COMMANDS = {  # command -> (module, one-line help)
    "tune": ("tune", "choose tile size and alignment; show the configured grid; plot it"),
    "catalog": ("catalog", "build the tile catalog, coverage table and map (tiles); seed/list conf/regions.yml (regions)"),
    "backfill": ("backfill", "build, validate and register tiles of one dataset from the scene stores"),
    "runner": ("runner", "daily update of the registered tiles (store endpoint, used by Prefect)"),
    "retrieve": ("retrieve", "get a region, bbox or points from the cube (get); find the tile of a coordinate (locate)"),
}


def usage() -> str:
    rows = "\n".join(f"  {name:<9} {help_}   [python -m tilecube.{mod}]" for name, (mod, help_) in COMMANDS.items())
    return f"usage: tilecube COMMAND [ARGS...]    (tilecube COMMAND --help for a command's arguments)\n\n{rows}"


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(usage())
        return 0
    if argv[0] not in COMMANDS:
        print(f"unknown command {argv[0]!r}\n\n{usage()}", file=sys.stderr)
        return 2
    return importlib.import_module(f"tilecube.{COMMANDS[argv[0]][0]}").main(argv[1:])


def cli() -> None:  # console-script entry point
    sys.exit(main())


if __name__ == "__main__":
    cli()
