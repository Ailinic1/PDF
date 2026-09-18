# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Emberleaf.

Build with:  pyinstaller packaging/emberleaf.spec --noconfirm --clean
"""

from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
RESOURCES = ROOT / "resources"

# Bundled under sys._MEIPASS/resources, which is where config.resource_dir() looks.
datas = [
    (str(RESOURCES / "icon.svg"), "resources"),
    (str(RESOURCES / "icons"), "resources/icons"),
    (str(RESOURCES / "theme"), "resources/theme"),
]

# Libraries the host is missing that Qt needs anyway, dropped in by build.sh. They go
# to the bundle root, which PyInstaller puts on the library search path at startup.
binaries = [
    (str(path), ".") for path in sorted((ROOT / "build" / "vendor").glob("*.so*"))
]

# Qt ships far more than a PDF reader needs; dropping these keeps the binary small.
excludes = [
    "PySide6.Qt3DAnimation", "PySide6.Qt3DCore", "PySide6.Qt3DExtras",
    "PySide6.Qt3DInput", "PySide6.Qt3DLogic", "PySide6.Qt3DRender",
    "PySide6.QtBluetooth", "PySide6.QtCharts", "PySide6.QtDataVisualization",
    "PySide6.QtDesigner", "PySide6.QtGraphs", "PySide6.QtHelp",
    "PySide6.QtLocation", "PySide6.QtMultimedia", "PySide6.QtMultimediaWidgets",
    "PySide6.QtNfc", "PySide6.QtPositioning", "PySide6.QtQml", "PySide6.QtQuick",
    "PySide6.QtQuick3D", "PySide6.QtQuickControls2", "PySide6.QtQuickWidgets",
    "PySide6.QtRemoteObjects", "PySide6.QtScxml", "PySide6.QtSensors",
    "PySide6.QtSerialPort", "PySide6.QtSpatialAudio", "PySide6.QtSql",
    "PySide6.QtStateMachine", "PySide6.QtTest", "PySide6.QtTextToSpeech",
    "PySide6.QtWebChannel", "PySide6.QtWebEngineCore", "PySide6.QtWebEngineQuick",
    "PySide6.QtWebEngineWidgets", "PySide6.QtWebSockets",
    "tkinter", "unittest", "pydoc_data", "cairosvg", "cairocffi",
]

a = Analysis(
    [str(ROOT / "packaging" / "emberleaf_entry.py")],
    pathex=[str(ROOT / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=["emberleaf"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="emberleaf",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "packaging" / "emberleaf.ico"),
)
