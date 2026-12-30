"""Resolution-independent layout & editable position config for Roblox Fisch 'Sell Item' UI."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Tuple


# Ordered list of all 8 category tabs to scan
TAB_ORDER: List[str] = [
    "Boats",
    "Bobbers",
    "Rod Skins",
    "Halos",
    "Lantern",
    "Glider",
    "Booth",
    "Companion Skins",
]

# Panel-relative (u, v) coordinates where (0, 0) is the top-left of the 'Sell Item'
# dark panel and (1, 1) is its bottom-right corner.
PANEL_ASPECT_RATIO = 1.6265  # width / height of the Sell Item panel
DEFAULT_PANEL_TOP_RATIO = 0.3099  # panel top y / screen_h
DEFAULT_PANEL_HEIGHT_RATIO = 0.4323  # panel height / screen_h

TAB_REL_COORDS: Dict[str, Tuple[float, float]] = {
    # Top row (inside the Sell Item panel, below green header)
    "Boats": (0.110, 0.190),
    "Bobbers": (0.312, 0.190),
    "Rod Skins": (0.535, 0.190),
    # Left column (stacked buttons outside the left edge of the Sell Item panel)
    "Halos": (-0.093, 0.190),
    "Lantern": (-0.093, 0.310),
    "Glider": (-0.093, 0.428),
    "Booth": (-0.093, 0.548),
    "Companion Skins": (-0.093, 0.671),
}

# Item grid bounding box relative to the Sell Item panel (excludes scrollbar on the right)
GRID_REL_RECT: Tuple[float, float, float, float] = (0.060, 0.266, 0.946, 0.990)

# Thin vertical grey scrollbar thumb on the right edge of the item grid (~x=0.743, y=0.46 on 4:3)
SCROLLBAR_REL: Tuple[float, float] = (0.961, 0.347)


def get_app_dir() -> Path:
    """Return the folder containing the .exe (when frozen) or script (when running from source)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_output_txt_path() -> Path:
    """Return writable path for fisch_inventory.txt (next to .exe, falling back to Downloads)."""
    preferred = get_app_dir() / "fisch_inventory.txt"
    try:
        preferred.parent.mkdir(parents=True, exist_ok=True)
        if preferred.exists():
            with open(preferred, "a", encoding="utf-8"):
                pass
        else:
            test_file = preferred.parent / ".write_test_fisch"
            test_file.write_text("", encoding="utf-8")
            test_file.unlink(missing_ok=True)
        return preferred
    except OSError:
        downloads = Path.home() / "Downloads"
        downloads.mkdir(parents=True, exist_ok=True)
        return downloads / "fisch_inventory.txt"


def get_calibration_path() -> Path:
    """Return path to custom positions / calibration JSON file."""
    preferred = get_app_dir() / "fisch_calibration.json"
    try:
        preferred.parent.mkdir(parents=True, exist_ok=True)
        return preferred
    except OSError:
        return Path.home() / "Downloads" / "fisch_calibration.json"


@dataclass
class PanelRect:
    """Absolute screen pixel bounding box of the 'Sell Item' panel."""

    x0: int
    y0: int
    x1: int
    y1: int

    @property
    def width(self) -> int:
        return max(1, self.x1 - self.x0)

    @property
    def height(self) -> int:
        return max(1, self.y1 - self.y0)

    def rel_to_screen(self, u: float, v: float) -> Tuple[int, int]:
        return (
            int(round(self.x0 + u * self.width)),
            int(round(self.y0 + v * self.height)),
        )


@dataclass
class LayoutConfig:
    """Full editable set of screen coordinates for tabs, scrollbar, and OCR grid."""

    tabs: Dict[str, Tuple[int, int]]
    scrollbar: Tuple[int, int]
    grid: Tuple[int, int, int, int]  # (x0, y0, x1, y1)

    def get_tab_point(self, tab_name: str) -> Tuple[int, int]:
        return self.tabs[tab_name]

    def get_scrollbar_point(self) -> Tuple[int, int]:
        return self.scrollbar

    def get_scroll_hover_point(self) -> Tuple[int, int]:
        """Return a hover point inside the item grid near the right side for wheel scrolling."""
        x0, y0, x1, y1 = self.grid
        return (
            int(round(x0 + (x1 - x0) * 0.60)),
            int(round(y0 + (y1 - y0) * 0.50)),
        )

    def get_grid_region(self) -> Dict[str, int]:
        """Return an mss-compatible monitor dict {left, top, width, height} for the OCR grid."""
        x0, y0, x1, y1 = self.grid
        left = min(x0, x1)
        top = min(y0, y1)
        return {
            "left": left,
            "top": top,
            "width": max(20, abs(x1 - x0)),
            "height": max(20, abs(y1 - y0)),
        }


def default_panel_rect(screen_w: int, screen_h: int) -> PanelRect:
    """Compute aspect-aware default Sell Item panel box for any screen resolution."""
    panel_h = DEFAULT_PANEL_HEIGHT_RATIO * screen_h
    panel_w = panel_h * PANEL_ASPECT_RATIO

    max_w = screen_w * 0.65
    if panel_w > max_w:
        panel_w = max_w
        panel_h = panel_w / PANEL_ASPECT_RATIO

    x0 = int(round((screen_w - panel_w) / 2.0))
    y0 = int(round(DEFAULT_PANEL_TOP_RATIO * screen_h))
    x1 = int(round(x0 + panel_w))
    y1 = int(round(y0 + panel_h))
    return PanelRect(x0=x0, y0=y0, x1=x1, y1=y1)


def layout_from_panel(panel: PanelRect) -> LayoutConfig:
    """Derive all 8 tabs, scrollbar, and OCR grid from a Sell Item PanelRect."""
    tabs = {name: panel.rel_to_screen(*TAB_REL_COORDS[name]) for name in TAB_ORDER}
    scrollbar = panel.rel_to_screen(*SCROLLBAR_REL)
    gx0, gy0 = panel.rel_to_screen(GRID_REL_RECT[0], GRID_REL_RECT[1])
    gx1, gy1 = panel.rel_to_screen(GRID_REL_RECT[2], GRID_REL_RECT[3])
    return LayoutConfig(tabs=tabs, scrollbar=scrollbar, grid=(gx0, gy0, gx1, gy1))


def default_layout_config(screen_w: int, screen_h: int) -> LayoutConfig:
    """Compute default positions for all 8 tabs, scrollbar, and OCR grid."""
    return layout_from_panel(default_panel_rect(screen_w, screen_h))


def load_layout_config(screen_w: int, screen_h: int) -> Tuple[LayoutConfig, bool]:
    """Load saved custom positions if available; otherwise return resolution-scaled defaults.

    Returns (LayoutConfig, is_calibrated).
    """
    default_cfg = default_layout_config(screen_w, screen_h)
    cal_path = get_calibration_path()
    if not cal_path.exists():
        return default_cfg, False

    try:
        data = json.loads(cal_path.read_text(encoding="utf-8"))

        # Version 2: explicit per-marker relative coordinates
        if data.get("version") == 2 and "tabs" in data and "grid" in data:
            tabs: Dict[str, Tuple[int, int]] = {}
            for name in TAB_ORDER:
                if name in data["tabs"]:
                    u, v = data["tabs"][name]
                    tabs[name] = (int(round(u * screen_w)), int(round(v * screen_h)))
                else:
                    tabs[name] = default_cfg.tabs[name]

            if "scrollbar" in data:
                su, sv = data["scrollbar"]
                scrollbar = (int(round(su * screen_w)), int(round(sv * screen_h)))
            else:
                scrollbar = default_cfg.scrollbar

            u0, v0, u1, v1 = data["grid"]
            grid = (
                int(round(u0 * screen_w)),
                int(round(v0 * screen_h)),
                int(round(u1 * screen_w)),
                int(round(v1 * screen_h)),
            )
            if abs(grid[2] - grid[0]) >= 60 and abs(grid[3] - grid[1]) >= 40:
                return LayoutConfig(tabs=tabs, scrollbar=scrollbar, grid=grid), True

        # Backward compatibility with Version 1 panel-box calibration
        if all(k in data for k in ("x0_rel", "y0_rel", "x1_rel", "y1_rel")):
            x0 = int(round(data["x0_rel"] * screen_w))
            y0 = int(round(data["y0_rel"] * screen_h))
            x1 = int(round(data["x1_rel"] * screen_w))
            y1 = int(round(data["y1_rel"] * screen_h))
            if x1 - x0 >= 100 and y1 - y0 >= 80:
                return layout_from_panel(PanelRect(x0=x0, y0=y0, x1=x1, y1=y1)), True
    except Exception:
        pass

    return default_cfg, False


def save_layout_config(cfg: LayoutConfig, screen_w: int, screen_h: int) -> Path:
    """Persist custom tab, scrollbar, and OCR grid positions as relative coordinates."""
    cal_path = get_calibration_path()
    sw = max(1, screen_w)
    sh = max(1, screen_h)
    gx0, gy0, gx1, gy1 = cfg.grid
    payload = {
        "version": 2,
        "tabs": {
            name: [cfg.tabs[name][0] / sw, cfg.tabs[name][1] / sh]
            for name in TAB_ORDER
        },
        "scrollbar": [cfg.scrollbar[0] / sw, cfg.scrollbar[1] / sh],
        "grid": [
            min(gx0, gx1) / sw,
            min(gy0, gy1) / sh,
            max(gx0, gx1) / sw,
            max(gy0, gy1) / sh,
        ],
        "screen_w": screen_w,
        "screen_h": screen_h,
    }
    cal_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return cal_path


def clear_calibration() -> None:
    """Remove saved calibration file to revert to default coordinates."""
    cal_path = get_calibration_path()
    try:
        cal_path.unlink(missing_ok=True)
    except OSError:
        pass
