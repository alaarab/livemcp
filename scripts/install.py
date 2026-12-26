#!/usr/bin/env python3
"""Install from a checkout using the package's staged installer."""

import platform
import sys
from pathlib import Path


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from livemcp.installer import install

    # Keep the checkout installer’s macOS development symlink default.
    install(use_symlink=platform.system() == "Darwin")


if __name__ == "__main__":
    main()
