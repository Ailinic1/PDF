"""PyInstaller entry point: a plain script so the frozen build has no relative imports."""

from emberleaf.app import main

raise SystemExit(main())
