"""Build standalone FischScanner.exe via PyInstaller with automatic pre/post cleanup."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path


PROJECT_DIR = Path(__file__).resolve().parent
DIST_DIR = PROJECT_DIR / "dist"
BUILD_DIR = PROJECT_DIR / "build"
DOWNLOADS_DIR = Path.home() / "Downloads"


def _stop_running_exe() -> None:
    """Terminate any running FischScanner.exe processes so old binaries can be deleted."""
    subprocess.run(
        ["taskkill", "/F", "/IM", "FischScanner.exe"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    time.sleep(0.4)


def _safe_unlink(path: Path) -> None:
    try:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        elif path.exists():
            path.unlink()
    except OSError:
        pass


def cleanup_old_artifacts(include_dist_exe: bool = True) -> None:
    """Remove old FischScanner executables, build/ folders, diagnostic files, and temp files."""
    # 1. Project build/ folder & diagnostic files
    _safe_unlink(BUILD_DIR)
    for pattern in ("DiagTest*", "diag_*.txt", "*.old.exe", ".write_test_fisch"):
        for p in PROJECT_DIR.glob(pattern):
            _safe_unlink(p)

    # 2. Old EXEs / diagnostic directories inside dist/
    if DIST_DIR.exists():
        for p in DIST_DIR.iterdir():
            if not include_dist_exe and p.name == "FischScanner.exe":
                continue
            if p.name.startswith(("FischScanner", "DiagTest")) or p.suffix.lower() == ".exe":
                _safe_unlink(p)

    # 3. Any stray FischScanner*.exe copies directly in Downloads/
    if DOWNLOADS_DIR.exists():
        for p in DOWNLOADS_DIR.glob("FischScanner*.exe"):
            _safe_unlink(p)


def main() -> int:
    _stop_running_exe()
    cleanup_old_artifacts(include_dist_exe=True)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "FischScanner.spec",
    ]
    print("Running:", " ".join(cmd))
    rc = subprocess.call(cmd)
    if rc != 0:
        return rc

    # Post-build cleanup: remove temporary build/ folder and any leftover temp files
    cleanup_old_artifacts(include_dist_exe=False)

    final_exe = DIST_DIR / "FischScanner.exe"
    if final_exe.exists():
        size_mb = final_exe.stat().st_size / (1024 * 1024)
        print(f"Clean build complete: {final_exe} ({size_mb:.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
