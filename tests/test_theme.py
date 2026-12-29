#!/usr/bin/env python3
"""Check that both interface palettes and the stylesheet are valid and match Writex tokens."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from emberleaf.theme import DARK, LIGHT, build_qss  # noqa: E402


def main() -> None:
    assert DARK.keys() == LIGHT.keys(), "dark and light palettes must share the same keys"
    for colors in (DARK, LIGHT):
        for value in colors.values():
            match = re.fullmatch(r"#([0-9a-fA-F]{6})", value)
            assert match is not None, f"invalid palette color: {value}"

    assert DARK["window"] == "#202225"
    assert LIGHT["window"] == "#f1f1f2"

    for name in ("dark", "light"):
        stylesheet = build_qss(name)
        assert not re.search(r"@[a-z0-9_]+", stylesheet), "unresolved stylesheet token"
        assert "#2b1a10" not in stylesheet, "old warm theme color remains"

    print("==> Writex theme palettes and stylesheets passed")


if __name__ == "__main__":
    main()
