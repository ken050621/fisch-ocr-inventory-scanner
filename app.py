"""Fisch Inventory Scanner — Lightweight Dark-Mode Windows Desktop App."""

from __future__ import annotations

import ctypes
import os
import subprocess
import threading
import time
import tkinter as tk
from pathlib import Path
from typing import Dict, Optional, Tuple

# Ensure consistent physical pixel coordinates across mss, pyautogui, and tkinter on Windows DPI scaling
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

import customtkinter as ctk
from PIL import Image
import pyperclip

from layout import (
    TAB_ORDER,
    LayoutConfig,
    clear_calibration,
    default_layout_config,
    get_app_dir,
    get_output_txt_path,
    load_layout_config,
    save_layout_config,
)
from ocr_parser import cleanup_inventory_text, load_known_items, sync_known_items
from scanner import FischScanner


ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("dark-blue")


class PositionEditorOverlay(tk.Toplevel):
    """Transparent click-through/draggable fullscreen overlay to inspect & adjust all positions."""

    TRANSPARENT_KEY = "#010203"

    def __init__(self, master: tk.Misc, initial_cfg: LayoutConfig, on_save) -> None:
        super().__init__(master)
        self.on_save = on_save
        self.sw = self.winfo_screenwidth()
        self.sh = self.winfo_screenheight()

        # Working copy of coordinates
        self.tabs: Dict[str, Tuple[int, int]] = dict(initial_cfg.tabs)
        self.scrollbar: Tuple[int, int] = initial_cfg.scrollbar
        self.grid_box: list[int] = list(initial_cfg.grid)  # [x0, y0, x1, y1]

        self._drag_target: Optional[str] = None
        self._drag_offset: Tuple[int, int] = (0, 0)
        self._selected: Optional[str] = None

        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.geometry(f"{self.sw}x{self.sh}+0+0")
        self.configure(bg=self.TRANSPARENT_KEY)

        # True click-through transparency on Windows so Roblox is crystal-clear behind markers
        try:
            self.attributes("-transparentcolor", self.TRANSPARENT_KEY)
        except Exception:
            self.attributes("-alpha", 0.70)

        self.canvas = tk.Canvas(
            self,
            bg=self.TRANSPARENT_KEY,
            highlightthickness=0,
            bd=0,
        )
        self.canvas.pack(fill="both", expand=True)

        # Floating control toolbar at top-center
        self._build_toolbar()

        # Canvas item registries
        self._point_items: Dict[str, Tuple[int, int, int]] = {}  # key -> (dot, pill, label)
        self._grid_rect_id: Optional[int] = None
        self._grid_label_bg: Optional[int] = None
        self._grid_label_id: Optional[int] = None
        self._grid_tl_id: Optional[int] = None
        self._grid_br_id: Optional[int] = None

        self._draw_all()

        self.canvas.bind("<Button-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Escape>", lambda _e: self.destroy())
        self.bind("<Left>", lambda e: self._nudge(-1, 0, e))
        self.bind("<Right>", lambda e: self._nudge(1, 0, e))
        self.bind("<Up>", lambda e: self._nudge(0, -1, e))
        self.bind("<Down>", lambda e: self._nudge(0, 1, e))
        self.focus_force()

    def _build_toolbar(self) -> None:
        bar = tk.Frame(self, bg="#0f172a", bd=1, relief="solid", highlightbackground="#38bdf8", highlightthickness=1)
        bar.place(relx=0.5, y=14, anchor="n")

        tk.Label(
            bar,
            text="Drag markers or OCR Grid corners to align  |  Arrow keys nudge selected (Shift=5px)",
            bg="#0f172a",
            fg="#e2e8f0",
            font=("Segoe UI", 10, "bold"),
            padx=12,
            pady=6,
        ).pack(side="left")

        tk.Button(
            bar,
            text="Reset Defaults",
            bg="#334155",
            fg="#ffffff",
            activebackground="#475569",
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=4,
            cursor="hand2",
            command=self._on_reset_defaults,
        ).pack(side="left", padx=(4, 4), pady=4)

        tk.Button(
            bar,
            text="Save Positions",
            bg="#16a34a",
            fg="#ffffff",
            activebackground="#15803d",
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=12,
            pady=4,
            cursor="hand2",
            command=self._on_save_click,
        ).pack(side="left", padx=(4, 4), pady=4)

        tk.Button(
            bar,
            text="Cancel (ESC)",
            bg="#dc2626",
            fg="#ffffff",
            activebackground="#b91c1c",
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=4,
            cursor="hand2",
            command=self.destroy,
        ).pack(side="left", padx=(4, 8), pady=4)

    def _draw_all(self) -> None:
        self.canvas.delete("all")
        self._point_items.clear()

        # 1. OCR Grid bounding box + draggable header + TL/BR corner handles
        x0, y0, x1, y1 = self.grid_box
        self._grid_rect_id = self.canvas.create_rectangle(
            x0, y0, x1, y1, outline="#22d3ee", width=2, dash=(6, 4), tags=("grid_box",)
        )
        self._grid_label_bg = self.canvas.create_rectangle(
            x0, y0 - 22, x0 + 112, y0, fill="#0891b2", outline="#22d3ee", width=1, tags=("grid_move",)
        )
        self._grid_label_id = self.canvas.create_text(
            x0 + 56,
            y0 - 11,
            text="OCR Grid (drag)",
            fill="#ffffff",
            font=("Segoe UI", 8, "bold"),
            tags=("grid_move",),
        )
        r = 7
        self._grid_tl_id = self.canvas.create_rectangle(
            x0 - r, y0 - r, x0 + r, y0 + r, fill="#22d3ee", outline="#0f172a", width=2, tags=("grid_tl",)
        )
        self._grid_br_id = self.canvas.create_rectangle(
            x1 - r, y1 - r, x1 + r, y1 + r, fill="#22d3ee", outline="#0f172a", width=2, tags=("grid_br",)
        )

        # 2. All 8 category tab markers
        for name in TAB_ORDER:
            x, y = self.tabs[name]
            self._create_point_marker(f"tab:{name}", name, x, y, fill="#2563eb", border="#93c5fd")

        # 3. Scrollbar marker (amber)
        sx, sy = self.scrollbar
        self._create_point_marker("scrollbar", "Scrollbar", sx, sy, fill="#d97706", border="#fde68a")

        self._highlight_selected()

    def _create_point_marker(
        self, key: str, label: str, x: int, y: int, fill: str, border: str
    ) -> None:
        tag = f"pt:{key}"
        r = 6
        dot = self.canvas.create_oval(
            x - r, y - r, x + r, y + r, fill=fill, outline="#ffffff", width=2, tags=(tag,)
        )
        pill_w = max(56, len(label) * 7 + 14)
        px0 = x - pill_w // 2
        py0 = y - 28
        px1 = x + pill_w // 2
        py1 = y - 10
        pill = self.canvas.create_rectangle(
            px0, py0, px1, py1, fill=fill, outline=border, width=1, tags=(tag,)
        )
        txt = self.canvas.create_text(
            x, (py0 + py1) // 2, text=label, fill="#ffffff", font=("Segoe UI", 8, "bold"), tags=(tag,)
        )
        self._point_items[key] = (dot, pill, txt)

    def _highlight_selected(self) -> None:
        for key, (dot, _pill, _txt) in self._point_items.items():
            width = 3 if key == self._selected else 2
            outline = "#facc15" if key == self._selected else "#ffffff"
            self.canvas.itemconfigure(dot, width=width, outline=outline)

    def _hit_test(self, x: int, y: int) -> Optional[str]:
        # Check grid corner handles first
        gx0, gy0, gx1, gy1 = self.grid_box
        if abs(x - gx0) <= 14 and abs(y - gy0) <= 14:
            return "grid_tl"
        if abs(x - gx1) <= 14 and abs(y - gy1) <= 14:
            return "grid_br"
        if gx0 <= x <= gx0 + 115 and gy0 - 24 <= y <= gy0 + 4:
            return "grid_move"

        # Check scrollbar & tab markers (dot or label pill)
        candidates: list[Tuple[str, int, int]] = [("scrollbar", self.scrollbar[0], self.scrollbar[1])]
        for name in TAB_ORDER:
            tx, ty = self.tabs[name]
            candidates.append((f"tab:{name}", tx, ty))

        best_key: Optional[str] = None
        best_dist = 999999.0
        for key, px, py in candidates:
            # Hit either the dot or its label pill above it
            in_dot = (x - px) ** 2 + (y - py) ** 2 <= 14 ** 2
            in_pill = abs(x - px) <= 48 and (py - 30) <= y <= (py - 8)
            if in_dot or in_pill:
                d = (x - px) ** 2 + (y - py) ** 2
                if d < best_dist:
                    best_dist = d
                    best_key = key
        return best_key

    def _on_press(self, event) -> None:
        hit = self._hit_test(event.x, event.y)
        self._drag_target = hit
        if hit is not None:
            self._selected = hit
            if hit == "grid_move":
                self._drag_offset = (event.x - self.grid_box[0], event.y - self.grid_box[1])
            elif hit == "scrollbar":
                self._drag_offset = (event.x - self.scrollbar[0], event.y - self.scrollbar[1])
            elif hit.startswith("tab:"):
                name = hit[4:]
                tx, ty = self.tabs[name]
                self._drag_offset = (event.x - tx, event.y - ty)
            else:
                self._drag_offset = (0, 0)
            self._highlight_selected()

    def _on_drag(self, event) -> None:
        if not self._drag_target:
            return
        nx = max(0, min(self.sw - 1, event.x - self._drag_offset[0]))
        ny = max(0, min(self.sh - 1, event.y - self._drag_offset[1]))

        if self._drag_target == "scrollbar":
            self.scrollbar = (nx, ny)
        elif self._drag_target.startswith("tab:"):
            self.tabs[self._drag_target[4:]] = (nx, ny)
        elif self._drag_target == "grid_tl":
            self.grid_box[0] = min(event.x, self.grid_box[2] - 60)
            self.grid_box[1] = min(event.y, self.grid_box[3] - 40)
        elif self._drag_target == "grid_br":
            self.grid_box[2] = max(event.x, self.grid_box[0] + 60)
            self.grid_box[3] = max(event.y, self.grid_box[1] + 40)
        elif self._drag_target == "grid_move":
            w = self.grid_box[2] - self.grid_box[0]
            h = self.grid_box[3] - self.grid_box[1]
            self.grid_box = [nx, ny, nx + w, ny + h]

        self._draw_all()

    def _on_release(self, _event) -> None:
        self._drag_target = None

    def _nudge(self, dx: int, dy: int, event) -> None:
        if not self._selected:
            return
        step = 5 if (event.state & 0x0001) else 1
        dx *= step
        dy *= step
        if self._selected == "scrollbar":
            self.scrollbar = (self.scrollbar[0] + dx, self.scrollbar[1] + dy)
        elif self._selected.startswith("tab:"):
            name = self._selected[4:]
            tx, ty = self.tabs[name]
            self.tabs[name] = (tx + dx, ty + dy)
        elif self._selected == "grid_tl":
            self.grid_box[0] += dx
            self.grid_box[1] += dy
        elif self._selected == "grid_br":
            self.grid_box[2] += dx
            self.grid_box[3] += dy
        elif self._selected == "grid_move":
            self.grid_box = [
                self.grid_box[0] + dx,
                self.grid_box[1] + dy,
                self.grid_box[2] + dx,
                self.grid_box[3] + dy,
            ]
        self._draw_all()

    def _on_reset_defaults(self) -> None:
        cfg = default_layout_config(self.sw, self.sh)
        self.tabs = dict(cfg.tabs)
        self.scrollbar = cfg.scrollbar
        self.grid_box = list(cfg.grid)
        self._draw_all()

    def _on_save_click(self) -> None:
        x0, y0, x1, y1 = self.grid_box
        cfg = LayoutConfig(
            tabs=dict(self.tabs),
            scrollbar=self.scrollbar,
            grid=(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)),
        )
        self.destroy()
        self.on_save(cfg, self.sw, self.sh)


def combine_screenshots_to_pdf(screenshots_dir: Path, pdf_name: str = "fisch_inventory.pdf") -> Tuple[Optional[Path], int]:
    """Merge all numbered PNGs in screenshots_dir in order into a single multi-page PDF."""
    png_paths = sorted(screenshots_dir.glob("*.png"))
    if not png_paths:
        return None, 0

    pages = []
    try:
        for p in png_paths:
            with Image.open(p) as im:
                pages.append(im.convert("RGB"))
        pdf_path = screenshots_dir / pdf_name
        pages[0].save(
            str(pdf_path),
            "PDF",
            resolution=100.0,
            save_all=True,
            append_images=pages[1:],
        )
        return pdf_path, len(pages)
    finally:
        for im in pages:
            try:
                im.close()
            except Exception:
                pass


class FischScannerApp(ctk.CTk):
    """Main dark-mode GUI for scanning Roblox Fisch 'Sell Item' inventory."""

    def __init__(self) -> None:
        super().__init__()

        self.title("Fisch Inventory Scanner")
        self.geometry("470x625")
        self.minsize(440, 580)
        self.resizable(False, True)

        self._output_path: Path = get_output_txt_path()
        self._last_result_text: str = ""
        self._countdown_after_id: Optional[str] = None
        self._countdown_remaining: int = 0
        self._last_scan_was_screenshots: bool = False
        self._last_scan_combine_pdf: bool = False

        self.scanner = FischScanner(
            on_status=self._threadsafe_status,
            on_progress=self._threadsafe_progress,
            on_finished=self._threadsafe_finished,
        )

        self._build_ui()
        self._refresh_calibration_badge()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self) -> None:
        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=18, pady=16)

        # Header
        header = ctk.CTkLabel(
            container,
            text="Fisch Inventory Scanner",
            font=ctk.CTkFont(family="Segoe UI", size=20, weight="bold"),
        )
        header.pack(anchor="w")

        subtitle = ctk.CTkLabel(
            container,
            text="Auto-scans all 8 Sell Item tabs -> Game.Guide list  |  Emergency Stop: F8",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color="#94a3b8",
        )
        subtitle.pack(anchor="w", pady=(2, 12))

        # Status card
        status_card = ctk.CTkFrame(container, corner_radius=10, fg_color="#161b26")
        status_card.pack(fill="x", pady=(0, 12))

        self.status_label = ctk.CTkLabel(
            status_card,
            text="Ready — open Roblox Fisch 'Sell Item' menu, then click Start Scan.",
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            text_color="#e2e8f0",
            wraplength=400,
            justify="left",
        )
        self.status_label.pack(anchor="w", padx=12, pady=(10, 4))

        meta_row = ctk.CTkFrame(status_card, fg_color="transparent")
        meta_row.pack(fill="x", padx=12, pady=(0, 10))

        self.items_label = ctk.CTkLabel(
            meta_row,
            text="Items found: 0",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color="#38bdf8",
        )
        self.items_label.pack(side="left")

        self.cal_label = ctk.CTkLabel(
            meta_row,
            text="Layout: Auto",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color="#94a3b8",
        )
        self.cal_label.pack(side="right")

        self.progress_bar = ctk.CTkProgressBar(container, height=8, corner_radius=4)
        self.progress_bar.pack(fill="x", pady=(0, 10))
        self.progress_bar.set(0.0)

        # Save Screenshots Only toggle (skips OCR completely)
        self.screenshots_only_var = ctk.BooleanVar(value=False)
        self.screenshots_only_cb = ctk.CTkCheckBox(
            container,
            text="Save Screenshots Only (save grid PNGs to screenshots/, skip OCR)",
            variable=self.screenshots_only_var,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color="#cbd5e1",
            checkbox_width=18,
            checkbox_height=18,
        )
        self.screenshots_only_cb.pack(anchor="w", pady=(0, 6))

        # Combine screenshots into 1 PDF toggle
        self.combine_pdf_var = ctk.BooleanVar(value=False)
        self.combine_pdf_cb = ctk.CTkCheckBox(
            container,
            text="Combine screenshots into 1 PDF",
            variable=self.combine_pdf_var,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color="#cbd5e1",
            checkbox_width=18,
            checkbox_height=18,
        )
        self.combine_pdf_cb.pack(anchor="w", pady=(0, 10))

        # Primary action buttons (3x2 grid)
        btn_grid = ctk.CTkFrame(container, fg_color="transparent")
        btn_grid.pack(fill="x", pady=(0, 10))
        btn_grid.grid_columnconfigure(0, weight=1)
        btn_grid.grid_columnconfigure(1, weight=1)

        self.start_btn = ctk.CTkButton(
            btn_grid,
            text="Start Scan",
            height=38,
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            fg_color="#2563eb",
            hover_color="#1d4ed8",
            command=self._on_start_click,
        )
        self.start_btn.grid(row=0, column=0, padx=(0, 6), pady=(0, 8), sticky="ew")

        self.stop_btn = ctk.CTkButton(
            btn_grid,
            text="Stop (F8)",
            height=38,
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            fg_color="#dc2626",
            hover_color="#b91c1c",
            state="disabled",
            command=self._on_stop_click,
        )
        self.stop_btn.grid(row=0, column=1, padx=(6, 0), pady=(0, 8), sticky="ew")

        self.copy_btn = ctk.CTkButton(
            btn_grid,
            text="Copy to Clipboard",
            height=34,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            fg_color="#334155",
            hover_color="#475569",
            command=self._on_copy_click,
        )
        self.copy_btn.grid(row=1, column=0, padx=(0, 6), pady=(0, 8), sticky="ew")

        self.open_btn = ctk.CTkButton(
            btn_grid,
            text="Open Output TXT",
            height=34,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            fg_color="#334155",
            hover_color="#475569",
            command=self._on_open_txt_click,
        )
        self.open_btn.grid(row=1, column=1, padx=(6, 0), pady=(0, 8), sticky="ew")

        self.cleanup_btn = ctk.CTkButton(
            btn_grid,
            text="Clean Up",
            height=34,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            fg_color="#0284c7",
            hover_color="#0369a1",
            command=self._on_cleanup_click,
        )
        self.cleanup_btn.grid(row=2, column=0, padx=(0, 6), pady=(0, 8), sticky="ew")

        self.sync_btn = ctk.CTkButton(
            btn_grid,
            text="Sync List",
            height=34,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            fg_color="#334155",
            hover_color="#475569",
            command=self._on_sync_list_click,
        )
        self.sync_btn.grid(row=2, column=1, padx=(6, 0), pady=(0, 8), sticky="ew")

        self.reset_btn = ctk.CTkButton(
            btn_grid,
            text="Reset",
            height=34,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            fg_color="#475569",
            hover_color="#64748b",
            command=self._on_reset_scan_click,
        )
        self.reset_btn.grid(row=3, column=0, padx=(0, 6), pady=(0, 8), sticky="ew")

        self.done_btn = ctk.CTkButton(
            btn_grid,
            text="Done (Save & Close)",
            height=34,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            fg_color="#16a34a",
            hover_color="#15803d",
            command=self._on_done_click,
        )
        self.done_btn.grid(row=3, column=1, padx=(6, 0), pady=(0, 8), sticky="ew")

        self.edit_pos_btn = ctk.CTkButton(
            btn_grid,
            text="Edit Positions",
            height=32,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            fg_color="#1e293b",
            hover_color="#334155",
            command=self._on_edit_positions_click,
        )
        self.edit_pos_btn.grid(row=4, column=0, padx=(0, 6), sticky="ew")

        self.reset_cal_btn = ctk.CTkButton(
            btn_grid,
            text="Reset Cal",
            height=32,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            fg_color="#1e293b",
            hover_color="#334155",
            command=self._on_reset_calibration,
        )
        self.reset_cal_btn.grid(row=4, column=1, padx=(6, 0), sticky="ew")

        # Preview box (expands cleanly when window is resized vertically)
        self.preview_box = ctk.CTkTextbox(
            container,
            height=90,
            font=ctk.CTkFont(family="Consolas", size=11),
            fg_color="#0f172a",
            text_color="#cbd5e1",
            corner_radius=8,
        )
        self.preview_box.pack(fill="both", expand=True, pady=(2, 6))
        self.preview_box.insert("1.0", "Scanned items will appear here in Game.Guide format...")
        self.preview_box.configure(state="disabled")

        # Compact output path footer
        self.path_label = ctk.CTkLabel(
            container,
            text=f"Output: {self._output_path.name}",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color="#64748b",
        )
        self.path_label.pack(anchor="e")

    def _refresh_calibration_badge(self) -> None:
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        _, is_cal = load_layout_config(sw, sh)
        if is_cal:
            self.cal_label.configure(text="Layout: Custom", text_color="#4ade80")
        else:
            self.cal_label.configure(text="Layout: Auto", text_color="#94a3b8")

    # --- Countdown & Scan lifecycle ---

    def _on_start_click(self) -> None:
        if self.scanner.is_running or self._countdown_after_id is not None:
            return
        self._last_scan_was_screenshots = bool(self.screenshots_only_var.get())
        self._last_scan_combine_pdf = bool(self.combine_pdf_var.get())
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.cleanup_btn.configure(state="disabled")
        self.sync_btn.configure(state="disabled")
        self.reset_btn.configure(state="disabled")
        self.done_btn.configure(state="disabled")
        self.edit_pos_btn.configure(state="disabled")
        self.screenshots_only_cb.configure(state="disabled")
        self.combine_pdf_cb.configure(state="disabled")
        self.progress_bar.set(0.0)
        self.items_label.configure(
            text="Screenshots saved: 0" if self._last_scan_was_screenshots else "Items found: 0"
        )

        self._countdown_remaining = 4
        self._tick_countdown()

    def _tick_countdown(self) -> None:
        if self._countdown_remaining > 0:
            self.status_label.configure(
                text=f"Starting in {self._countdown_remaining}s... Switch to Roblox Fisch now! (F8 to abort)"
            )
            self._countdown_remaining -= 1
            self._countdown_after_id = self.after(1000, self._tick_countdown)
        else:
            self._countdown_after_id = None
            self.status_label.configure(text="Minimizing & scanning... Press F8 anytime to stop.")
            # Auto-minimize so the app never blocks Roblox or steals focus
            self.iconify()
            self.after(
                200,
                lambda: self.scanner.start(
                    save_screenshots_only=self._last_scan_was_screenshots
                ),
            )

    def _on_stop_click(self) -> None:
        if self._countdown_after_id is not None:
            self.after_cancel(self._countdown_after_id)
            self._countdown_after_id = None
            self.start_btn.configure(state="normal")
            self.stop_btn.configure(state="disabled")
            self.cleanup_btn.configure(state="normal")
            self.sync_btn.configure(state="normal")
            self.reset_btn.configure(state="normal")
            self.done_btn.configure(state="normal")
            self.edit_pos_btn.configure(state="normal")
            self.screenshots_only_cb.configure(state="normal")
            self.combine_pdf_cb.configure(state="normal")
            self.status_label.configure(text="Countdown cancelled.")
            return
        if self.scanner.is_running:
            self.status_label.configure(text="Stopping scan...")
            self.scanner.stop()

    # --- Thread-safe callbacks from FischScanner ---

    def _threadsafe_status(self, message: str) -> None:
        self.after(0, lambda: self.status_label.configure(text=message))

    def _threadsafe_progress(
        self, tab_name: str, tab_idx: int, total_tabs: int, total_items: int
    ) -> None:
        def update():
            self.status_label.configure(
                text=f"Tab {tab_idx}/{total_tabs}: {tab_name}  (Press F8 to stop)"
            )
            counter_prefix = "Screenshots saved" if self._last_scan_was_screenshots else "Items found"
            self.items_label.configure(text=f"{counter_prefix}: {total_items}")
            self.progress_bar.set(tab_idx / max(1, total_tabs))

        self.after(0, update)

    def _threadsafe_finished(
        self,
        formatted_text: str,
        total_items: int,
        was_cancelled: bool,
        error_msg: Optional[str],
    ) -> None:
        def finish():
            # Restore window cleanly
            self.deiconify()
            self.lift()
            try:
                self.focus_force()
            except Exception:
                pass

            self.start_btn.configure(state="normal")
            self.stop_btn.configure(state="disabled")
            self.cleanup_btn.configure(state="normal")
            self.sync_btn.configure(state="normal")
            self.reset_btn.configure(state="normal")
            self.done_btn.configure(state="normal")
            self.edit_pos_btn.configure(state="normal")
            self.screenshots_only_cb.configure(state="normal")
            self.combine_pdf_cb.configure(state="normal")

            if self._last_scan_was_screenshots:
                self.items_label.configure(text=f"Screenshots saved: {total_items}")
                screenshots_dir = Path(formatted_text) if formatted_text else (get_app_dir() / "screenshots")
                pdf_note = ""
                preview_msg = f"Saved {total_items} grid PNG frames (OCR skipped) to:\n{screenshots_dir}"

                if self._last_scan_combine_pdf and total_items > 0:
                    try:
                        pdf_path, page_count = combine_screenshots_to_pdf(screenshots_dir)
                        if pdf_path is not None:
                            pdf_note = f" & merged {page_count} pages into {pdf_path.name}"
                            preview_msg += f"\n\nCombined PDF ({page_count} pages):\n{pdf_path}"
                    except Exception as pdf_exc:
                        pdf_note = f" (PDF merge failed: {pdf_exc})"
                        preview_msg += f"\n\nPDF merge error: {pdf_exc}"

                self.preview_box.configure(state="normal")
                self.preview_box.delete("1.0", "end")
                self.preview_box.insert("1.0", preview_msg)
                self.preview_box.configure(state="disabled")
                if was_cancelled:
                    self.status_label.configure(
                        text=f"{error_msg or 'Stopped.'} Saved {total_items} screenshots{pdf_note}."
                    )
                elif error_msg:
                    self.status_label.configure(text=error_msg)
                else:
                    self.progress_bar.set(1.0)
                    self.status_label.configure(
                        text=f"Done! Saved {total_items} screenshots{pdf_note}."
                    )
                return

            # If Combine PDF was checked alongside normal OCR scan, merge any PNGs present in screenshots/
            pdf_suffix = ""
            if self._last_scan_combine_pdf:
                screenshots_dir = get_app_dir() / "screenshots"
                if screenshots_dir.exists():
                    try:
                        pdf_path, page_count = combine_screenshots_to_pdf(screenshots_dir)
                        if pdf_path is not None:
                            pdf_suffix = f" | PDF: {pdf_path.name} ({page_count}p)"
                    except Exception:
                        pass

            final_text = formatted_text
            final_count = total_items
            cleanup_note = ""

            # Auto-run Stage-2 Clean Up (known_items.json + rapidfuzz) when items were scanned
            if formatted_text:
                known = load_known_items()
                res = cleanup_inventory_text(formatted_text, known_items=known, threshold=88.0)
                final_text = res.formatted_text
                final_count = res.total_items
                note_parts = [f"{res.fixed_count} fixed"]
                if res.unmatched_count > 0:
                    note_parts.append(f"{res.unmatched_count} unmatched")
                cleanup_note = f" (auto-cleaned: {', '.join(note_parts)})"

            self.items_label.configure(text=f"Items found: {final_count}")
            self._last_result_text = final_text

            # Update preview
            self.preview_box.configure(state="normal")
            self.preview_box.delete("1.0", "end")
            if final_text:
                self.preview_box.insert("1.0", final_text)
            else:
                self.preview_box.insert("1.0", "(No items detected)")
            self.preview_box.configure(state="disabled")

            if was_cancelled:
                self.status_label.configure(
                    text=f"{error_msg or 'Stopped.'} {final_count} items ready{cleanup_note} — click Done to save & copy."
                )
            elif error_msg:
                self.status_label.configure(text=error_msg)
            else:
                self.progress_bar.set(1.0)
                if final_count > 0:
                    self.status_label.configure(
                        text=f"Scan complete! {final_count} items{cleanup_note}{pdf_suffix}. Click Done to save & copy."
                    )
                else:
                    self.status_label.configure(
                        text="Scan complete, but 0 items found. Use 'Edit Positions' to align markers."
                    )

        self.after(0, finish)

    # --- Utility buttons ---

    def _save_output_txt(self, text: str) -> bool:
        """Write scan results to fisch_inventory.txt."""
        try:
            self._output_path = get_output_txt_path()
            self._output_path.write_text(text + "\n", encoding="utf-8")
            return True
        except OSError:
            return False

    def _copy_to_clipboard(self, text: str) -> None:
        try:
            pyperclip.copy(text)
        except Exception:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update()

    def _on_copy_click(self) -> None:
        text = self._last_result_text
        if not text and self._output_path.exists():
            try:
                text = self._output_path.read_text(encoding="utf-8").strip()
            except OSError:
                text = ""
        if not text:
            self.status_label.configure(text="Nothing to copy yet — run a scan first.")
            return
        self._copy_to_clipboard(text)
        self.status_label.configure(text="Copied inventory list to clipboard!")

    def _on_open_txt_click(self) -> None:
        if self._last_result_text:
            self._save_output_txt(self._last_result_text)
        if not self._output_path.exists():
            self.status_label.configure(text="Output file not created yet — run a scan first.")
            return
        try:
            os.startfile(str(self._output_path))
        except Exception:
            subprocess.Popen(["notepad.exe", str(self._output_path)])

    def _on_cleanup_click(self) -> None:
        if self.scanner.is_running or self._countdown_after_id is not None:
            return
        raw_text = self._last_result_text
        if not raw_text and self._output_path.exists():
            try:
                raw_text = self._output_path.read_text(encoding="utf-8").strip()
            except OSError:
                raw_text = ""
        if not raw_text:
            self.status_label.configure(text="Nothing to clean yet — run a scan first.")
            return

        t0 = time.perf_counter()
        known = load_known_items()
        res = cleanup_inventory_text(raw_text, known_items=known, threshold=88.0)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        self._last_result_text = res.formatted_text
        self.items_label.configure(text=f"Items found: {res.total_items}")

        self.preview_box.configure(state="normal")
        self.preview_box.delete("1.0", "end")
        self.preview_box.insert("1.0", res.formatted_text or "(No items detected)")
        self.preview_box.configure(state="disabled")

        parts = [f"Cleaned in {elapsed_ms:.0f}ms! Fixed {res.fixed_count} items"]
        if res.merged_duplicates > 0:
            parts.append(f"merged {res.merged_duplicates} duplicates")
        if res.unmatched_count > 0:
            parts.append(f"{res.unmatched_count} unmatched at bottom")
        self.status_label.configure(text=", ".join(parts) + ".")

    def _on_sync_list_click(self) -> None:
        if self.scanner.is_running or self._countdown_after_id is not None:
            return
        self.sync_btn.configure(state="disabled")
        self.cleanup_btn.configure(state="disabled")
        self.status_label.configure(text="Syncing official Fisch item list from Game.Guide...")

        def worker():
            try:
                items, out_path = sync_known_items()
                msg = f"Synced {len(items)} official Game.Guide items -> {out_path.name}!"
            except Exception as exc:
                msg = f"Sync failed: {exc}"

            def done():
                self.sync_btn.configure(state="normal")
                self.cleanup_btn.configure(state="normal")
                self.status_label.configure(text=msg)

            self.after(0, done)

        threading.Thread(target=worker, daemon=True).start()

    def _on_reset_scan_click(self) -> None:
        if self.scanner.is_running or self._countdown_after_id is not None:
            return
        self.scanner.aggregator.clear()
        self._last_result_text = ""
        self.progress_bar.set(0.0)
        self.items_label.configure(text="Items found: 0")
        self.preview_box.configure(state="normal")
        self.preview_box.delete("1.0", "end")
        self.preview_box.insert("1.0", "Scanned items will appear here in Game.Guide format...")
        self.preview_box.configure(state="disabled")
        self.status_label.configure(text="Reset complete — ready for a fresh scan.")

    def _on_done_click(self) -> None:
        if self.scanner.is_running or self._countdown_after_id is not None:
            return
        if self._last_result_text:
            self._save_output_txt(self._last_result_text)
            self._copy_to_clipboard(self._last_result_text)
        self._on_close()

    def _on_edit_positions_click(self) -> None:
        if self.scanner.is_running or self._countdown_after_id is not None:
            return
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        cfg, _ = load_layout_config(sw, sh)
        self.withdraw()
        self.after(150, lambda: self._open_position_editor(cfg))

    def _open_position_editor(self, cfg: LayoutConfig) -> None:
        editor = PositionEditorOverlay(self, cfg, self._on_positions_saved)
        editor.bind("<Destroy>", self._on_editor_destroyed)

    def _on_editor_destroyed(self, event) -> None:
        if isinstance(event.widget, PositionEditorOverlay):
            self.deiconify()
            self.lift()

    def _on_positions_saved(self, cfg: LayoutConfig, sw: int, sh: int) -> None:
        save_layout_config(cfg, sw, sh)
        self._refresh_calibration_badge()
        self.status_label.configure(text="Custom positions saved to fisch_calibration.json!")

    def _on_reset_calibration(self) -> None:
        clear_calibration()
        self._refresh_calibration_badge()
        self.status_label.configure(text="Positions reset to automatic resolution scaling.")

    def _on_close(self) -> None:
        if self._countdown_after_id is not None:
            self.after_cancel(self._countdown_after_id)
        self.scanner.stop()
        self.destroy()


def main() -> None:
    app = FischScannerApp()
    app.mainloop()


if __name__ == "__main__":
    main()
