# -*- mode: python ; coding: utf-8 -*-
"""OPS-03: портативная onedir-сборка TorrAi (Windows).

Сборка:  python -m PyInstaller tools/build_portable.spec --noconfirm
Артефакт: dist/TorrAi/TorrAi.exe (+ соседние DLL/_internal).

SPEC_FILE/SPECPATH внутри spec указывают на каталог tools/, поэтому
корень проекта вычисляется относительно него — сборку можно запускать
из любого рабочего каталога.
"""
import shutil
import sys
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent  # tools/ -> корень репозитория
# OPS-12: иконка .ico работает только на Windows; UPX — только если бинарь есть
# (на чистом ubuntu-latest его нет, сборка без него валидна).
USE_UPX = shutil.which("upx") is not None
ICON = str(ROOT / "tools" / "torrai.ico") if sys.platform == "win32" else None

# Bundle libtorrent native binaries when available (public DHT support).
_libtorrent_binaries = []
_libtorrent_datas = []
_libtorrent_hidden = []
try:
    from PyInstaller.utils.hooks import collect_all
    _lt_datas, _lt_bins, _lt_hidden = collect_all('libtorrent')
    _libtorrent_datas += _lt_datas
    _libtorrent_binaries += _lt_bins
    _libtorrent_hidden += _lt_hidden
except Exception:
    pass

a = Analysis(
    [str(ROOT / "run.py")],
    pathex=[str(ROOT)],
    binaries=_libtorrent_binaries,
    datas=_libtorrent_datas,
    hiddenimports=[
        "torr_ai.ui.app",
        "torr_ai.ui.main_window",
        "torr_ai.ui.chat_view",
        "torr_ai.ui.torrents_view",
        "torr_ai.ui.settings_view",
        "torr_ai.ui.statistics_view",
        "torr_ai.ui.orchestrator_view",
        "torr_ai.ui.details_panel",
        "torr_ai.ui.dialogs",
        "torr_ai.ui.toasts",
        "torr_ai.ui.i18n",
        "torr_ai.ui.theme",
        "torr_ai.app.service",
        "torr_ai.app.catalog",
        "torr_ai.app.state",
        "torr_ai.core.models",
        "torr_ai.core.rules",
        "torr_ai.inference.api",
        "torr_ai.inference.gateway",
        "torr_ai.inference.node",
        "torr_ai.inference.gguf",
        "torr_ai.inference.tokenizer",
        "torr_ai.inference.sampler",
        "torr_ai.trust.signing",
        "torr_ai.trust.reputation",
        "torr_ai.trust.credits",
        "torr_ai.trust.export_import",
        "torr_ai.trust.observer_key",
        "torr_ai.swarm.dht",
        "torr_ai.swarm.backend",
        "torr_ai.swarm.bep19",
        "torr_ai.swarm.discovery",
        "torr_ai.pack.bundle",
        "torr_ai.pack.fetch",
        "torr_ai.storage.cache",
        "libtorrent",
        "nacl.signing",
        "cryptography",
    ] + _libtorrent_hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="TorrAi",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=USE_UPX,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=ICON,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=USE_UPX,
    upx_exclude=[],
    name="TorrAi",
)
