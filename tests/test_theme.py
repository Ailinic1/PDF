#!/usr/bin/env python3
"""Check that both interface palettes and the stylesheet use neutral grays."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from emberleaf.theme import DARK, LIGHT, build_qss  # noqa: E402


def main() -> None:
    for colors in (DARK, LIGHT):
        for value in colors.values():
            match = re.fullmatch(r"#([0-9a-fA-F]{6})", value)
            assert match is not None, f"invalid palette color: {value}"
            red, green, blue = (
                int(match.group(1)[offset : offset + 2], 16) for offset in (0, 2, 4)
            )
            assert red == green == blue, f"non-gray palette color: {value}"

    for name in ("dark", "light"):
        stylesheet = build_qss(name)
        assert not re.search(r"@[a-z0-9_]+", stylesheet), "unresolved stylesheet token"
        assert "#2b1a10" not in stylesheet, "old warm theme color remains"

    print("==> gray theme palettes and stylesheets passed")


if __name__ == "__main__":
    main()
