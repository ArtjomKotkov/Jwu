"""Stage an optional component without changing OpenCode settings."""

import argparse
import os
from pathlib import Path

from jwu_graphify import index
from jwu_graphify.lifecycle import directory, install

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("component", choices=["graphify", "ponytail"])
    parser.add_argument("--stage", type=Path, default=index.home())
    args = parser.parse_args()
    os.umask(0o077)
    dst = args.stage.resolve() / directory(args.component).name
    if (
        dst.exists()
        or dst.is_symlink()
        or dst.is_relative_to(Path(__file__).resolve().parent)
    ):
        parser.error("use a fresh destination outside the source tree")
    install(args.component, dst)
    print(dst)
