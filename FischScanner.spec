# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for standalone FischScanner.exe (excludes stale wheel MSVCP140.dll)."""

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_dynamic_libs

datas = [("known_items.json", ".")]
binaries = []
hiddenimports = [
    "pynput.keyboard._win32",
    "pynput.mouse._win32",
    "onnxruntime.capi.onnxruntime_pybind11_state",
]

# Collect RapidOCR models, configs, and submodules
tmp_ret = collect_all("rapidocr_onnxruntime")
datas += tmp_ret[0]
binaries += tmp_ret[1]
hiddenimports += tmp_ret[2]

# Collect RapidFuzz C++ extensions
rf_ret = collect_all("rapidfuzz")
datas += rf_ret[0]
binaries += rf_ret[1]
hiddenimports += rf_ret[2]

# Collect ONNXRuntime binaries/data and CustomTkinter assets
binaries += collect_dynamic_libs("onnxruntime")
datas += collect_data_files("onnxruntime")
datas += collect_data_files("customtkinter")

a = Analysis(
    ["app.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)

# Strip stale VC++ runtime DLLs bundled by older wheels (e.g. MSVCP140.dll 14.16)
# which crash modern onnxruntime (VS 2022 std::mutex ABI). Windows loads the
# up-to-date runtime from System32 instead.
STALE_VC_DLLS = {
    "msvcp140.dll",
    "msvcp140_1.dll",
    "msvcp140_2.dll",
    "vcruntime140.dll",
    "vcruntime140_1.dll",
}
a.binaries = [
    b for b in a.binaries if b[0].split("\\")[-1].split("/")[-1].lower() not in STALE_VC_DLLS
]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="FischScanner",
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
)
