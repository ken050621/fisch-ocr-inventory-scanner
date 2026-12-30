"""Auto-click, auto-scroll, and in-memory screen capture scanner for Roblox Fisch."""

from __future__ import annotations

import ctypes
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import cv2
import mss
import numpy as np
import pyautogui
from pynput import keyboard

from layout import TAB_ORDER, get_app_dir, load_layout_config
from ocr_parser import FischOCREngine, InventoryAggregator


# Enable pyautogui corner failsafe (slam mouse to any screen corner to abort)
pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.04


# Native Win32 SendInput structs for reliable Roblox mouse input (64-bit safe)
INPUT_MOUSE = 0
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_ulong),
        ("wParamL", ctypes.c_ushort),
        ("wParamH", ctypes.c_ushort),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_ulong),
        ("union", _INPUT_UNION),
    ]


_user32 = ctypes.windll.user32
_user32.SendInput.argtypes = (ctypes.c_uint, ctypes.POINTER(_INPUT), ctypes.c_int)
_user32.SendInput.restype = ctypes.c_uint
_user32.SetCursorPos.argtypes = (ctypes.c_int, ctypes.c_int)
_user32.SetCursorPos.restype = ctypes.c_bool


def _send_mouse_input(flags: int, dx: int = 0, dy: int = 0) -> None:
    inp = _INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(
            mi=_MOUSEINPUT(dx=dx, dy=dy, mouseData=0, dwFlags=flags, time=0, dwExtraInfo=None)
        ),
    )
    _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


class ScanCancelled(Exception):
    """Raised when the user stops the scan via Stop button, F8 hotkey, or corner failsafe."""


class FischScanner:
    """Runs the 8-tab automated inventory scan on a background thread."""

    def __init__(
        self,
        on_status: Callable[[str], None],
        on_progress: Callable[[str, int, int, int], None],
        on_finished: Callable[[str, int, bool, Optional[str]], None],
    ) -> None:
        """
        Callbacks (invoked from worker thread — GUI must marshal to main thread):
        - on_status(message)
        - on_progress(tab_name, tab_index_1based, total_tabs, total_items_found)
        - on_finished(formatted_text, total_items, was_cancelled, error_message)
        """
        self.on_status = on_status
        self.on_progress = on_progress
        self.on_finished = on_finished

        self.ocr = FischOCREngine(num_cols=6)
        self.aggregator = InventoryAggregator()

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._hotkey_listener: Optional[keyboard.Listener] = None
        self._is_running = False
        self._save_screenshots_only = False
        self._screenshots_dir: Optional[Path] = None
        self._saved_frames = 0

    @property
    def is_running(self) -> bool:
        return self._is_running

    def start(self, save_screenshots_only: bool = False) -> None:
        if self._is_running:
            return
        self._stop_event.clear()
        self.aggregator.clear()
        self._save_screenshots_only = bool(save_screenshots_only)
        self._saved_frames = 0
        self._screenshots_dir = None
        self._is_running = True
        self._start_hotkey_listener()
        self._thread = threading.Thread(target=self._run_worker, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Signal the scanner to stop immediately."""
        self._stop_event.set()

    def _start_hotkey_listener(self) -> None:
        """Listen globally for F8 emergency stop key without requiring admin rights."""
        self._stop_hotkey_listener()

        def on_press(key):
            try:
                if key == keyboard.Key.f8:
                    self._stop_event.set()
            except Exception:
                pass

        try:
            self._hotkey_listener = keyboard.Listener(on_press=on_press)
            self._hotkey_listener.daemon = True
            self._hotkey_listener.start()
        except Exception:
            self._hotkey_listener = None

    def _stop_hotkey_listener(self) -> None:
        if self._hotkey_listener is not None:
            try:
                self._hotkey_listener.stop()
            except Exception:
                pass
            self._hotkey_listener = None

    def _check_stop(self) -> None:
        if self._stop_event.is_set():
            raise ScanCancelled("Stopped by user")

    def _sleep_interruptible(self, seconds: float) -> None:
        end = time.perf_counter() + seconds
        while time.perf_counter() < end:
            self._check_stop()
            time.sleep(min(0.05, max(0.0, end - time.perf_counter())))

    @staticmethod
    def _frame_diff(prev_gray: np.ndarray, curr_gray: np.ndarray) -> float:
        """Compute mean absolute pixel difference between two grayscale grid frames."""
        if prev_gray.shape != curr_gray.shape:
            return 255.0
        return float(np.mean(np.abs(prev_gray.astype(np.int16) - curr_gray.astype(np.int16))))

    @staticmethod
    def _to_diff_thumb(bgr: np.ndarray) -> np.ndarray:
        """Downsample grid frame (excluding scrollbar strip) for fast pixel-diff checks."""
        h, w = bgr.shape[:2]
        # Exclude rightmost 4% in case scrollbar bleeds into edge
        crop = bgr[:, : max(10, int(w * 0.96))]
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        return cv2.resize(gray, (160, 120), interpolation=cv2.INTER_AREA)

    def _roblox_click(self, x: int, y: int) -> None:
        """Reliable Roblox click using SetCursorPos + native Win32 SendInput MOUSEINPUT."""
        self._check_stop()
        # Preserve corner failsafe check before moving cursor
        cx, cy = pyautogui.position()
        if cx <= 1 and cy <= 1:
            raise pyautogui.FailSafeException("Aborted via top-left corner failsafe.")

        _user32.SetCursorPos(int(x), int(y))
        _send_mouse_input(MOUSEEVENTF_MOVE, dx=1, dy=0)
        _send_mouse_input(MOUSEEVENTF_MOVE, dx=-1, dy=0)
        self._sleep_interruptible(0.05)

        _send_mouse_input(MOUSEEVENTF_LEFTDOWN)
        try:
            time.sleep(0.06)
        finally:
            _send_mouse_input(MOUSEEVENTF_LEFTUP)

        self._sleep_interruptible(0.08)

    def _focus_scrollbar(self, sb_x: int, sb_y: int) -> None:
        """Move to the Scrollbar marker and double-click it so Roblox reliably focuses it."""
        self._roblox_click(sb_x, sb_y)
        self._sleep_interruptible(0.12)
        self._roblox_click(sb_x, sb_y)

    def _scroll_ticks(
        self, x: int, y: int, ticks: int = 3, delta: int = -120, delay: float = 0.05
    ) -> None:
        """Keep cursor on the Scrollbar position and send multiple small scroll ticks."""
        pyautogui.moveTo(x, y, duration=0.02)
        for _ in range(ticks):
            self._check_stop()
            pyautogui.scroll(delta)
            self._sleep_interruptible(delay)

    def _scroll_to_top(self, sct, grid_region: dict, sb_x: int, sb_y: int) -> None:
        """Scroll Roblox's ScrollingFrame all the way back to the top and wait for UI to settle."""
        top_unchanged = 0
        prev_thumb = self._to_diff_thumb(np.asarray(sct.grab(grid_region), dtype=np.uint8)[:, :, :3])

        for _ in range(30):
            self._check_stop()
            self._scroll_ticks(sb_x, sb_y, ticks=8, delta=120, delay=0.03)
            self._sleep_interruptible(0.15)

            curr_thumb = self._to_diff_thumb(
                np.asarray(sct.grab(grid_region), dtype=np.uint8)[:, :, :3]
            )
            diff = self._frame_diff(prev_thumb, curr_thumb)
            prev_thumb = curr_thumb

            if diff < 2.0:
                top_unchanged += 1
                if top_unchanged >= 2:
                    break
            else:
                top_unchanged = 0

        # Wait until any scroll inertia / UI update finishes before starting OCR
        self._sleep_interruptible(0.25)

    def _run_worker(self) -> None:
        cancelled = False
        error_msg: Optional[str] = None
        try:
            if self._save_screenshots_only:
                self._screenshots_dir = get_app_dir() / "screenshots"
                self._screenshots_dir.mkdir(parents=True, exist_ok=True)
                for old_png in self._screenshots_dir.glob("*.png"):
                    try:
                        old_png.unlink()
                    except OSError:
                        pass
                self.on_status("Screenshot-only mode: capturing frames (OCR skipped)...")
            else:
                self.on_status("Loading RapidOCR engine...")
                self.ocr.ensure_loaded()
            self._check_stop()

            mss_ctx = getattr(mss, "MSS", mss.mss)
            with mss_ctx() as sct:
                # Primary monitor dimensions (mss monitors[1] is primary display)
                primary = sct.monitors[1]
                screen_w = int(primary["width"])
                screen_h = int(primary["height"])
                offset_x = int(primary["left"])
                offset_y = int(primary["top"])

                cfg, _ = load_layout_config(screen_w, screen_h)
                grid_region = cfg.get_grid_region()
                grid_region["left"] += offset_x
                grid_region["top"] += offset_y

                sb_x, sb_y = cfg.get_scrollbar_point()
                sb_x += offset_x
                sb_y += offset_y

                total_tabs = len(TAB_ORDER)

                for tab_idx, tab_name in enumerate(TAB_ORDER, start=1):
                    self._check_stop()
                    action_verb = "Capturing" if self._save_screenshots_only else "Scanning"
                    current_count = (
                        self._saved_frames
                        if self._save_screenshots_only
                        else self.aggregator.total_items()
                    )
                    self.on_status(f"{action_verb} {tab_name} ({tab_idx}/{total_tabs})...")
                    self.on_progress(tab_name, tab_idx, total_tabs, current_count)

                    # Click the category tab using held Roblox click
                    tx, ty = cfg.get_tab_point(tab_name)
                    self._roblox_click(tx + offset_x, ty + offset_y)
                    if tab_idx == 1:
                        # Extra focus safety on first tab in case Roblox wasn't foreground yet
                        self._sleep_interruptible(0.10)
                        self._roblox_click(tx + offset_x, ty + offset_y)
                    self._sleep_interruptible(0.35)

                    # Move to Scrollbar marker and double-click it so Roblox focuses the scrollbar
                    self._focus_scrollbar(sb_x, sb_y)

                    # Scroll all the way back to the top and wait until UI settles (for every category)
                    self._scroll_to_top(sct, grid_region, sb_x, sb_y)

                    prev_thumb: Optional[np.ndarray] = None
                    unchanged_streak = 0
                    no_new_items_streak = 0
                    tab_frame_idx = 0
                    safe_tab = tab_name.replace(" ", "_")
                    max_scrolls = 120

                    for _scroll_step in range(max_scrolls):
                        self._check_stop()

                        # Capture item grid directly into RAM
                        raw_grab = sct.grab(grid_region)
                        grid_bgr = np.asarray(raw_grab, dtype=np.uint8)[:, :, :3]

                        # Pixel-diff check against previous frame
                        curr_thumb = self._to_diff_thumb(grid_bgr)
                        if prev_thumb is not None:
                            diff = self._frame_diff(prev_thumb, curr_thumb)
                            if diff < 2.2:
                                unchanged_streak += 1
                            else:
                                unchanged_streak = 0
                        prev_thumb = curr_thumb

                        # Only treat as bottom after 2 consecutive unchanged checks
                        if unchanged_streak >= 2:
                            break

                        # On first unchanged frame, re-click scrollbar and retry scrolling from scrollbar
                        if unchanged_streak == 1:
                            self._focus_scrollbar(sb_x, sb_y)
                            self._scroll_ticks(
                                sb_x, sb_y, ticks=4, delta=-120, delay=0.05
                            )
                            self._sleep_interruptible(0.68)
                            continue

                        if self._save_screenshots_only:
                            self._saved_frames += 1
                            tab_frame_idx += 1
                            assert self._screenshots_dir is not None
                            out_png = (
                                self._screenshots_dir
                                / f"{self._saved_frames:03d}_{safe_tab}_{tab_frame_idx:02d}.png"
                            )
                            cv2.imwrite(str(out_png), grid_bgr)
                            self.on_progress(
                                tab_name,
                                tab_idx,
                                total_tabs,
                                self._saved_frames,
                            )
                        else:
                            # Run in-memory RapidOCR on the captured grid
                            cards = self.ocr.parse_grid_frame(grid_bgr)
                            any_new = False
                            for card in cards:
                                if self.aggregator.add_card(card):
                                    any_new = True

                            if any_new:
                                no_new_items_streak = 0
                            else:
                                no_new_items_streak += 1

                            self.on_progress(
                                tab_name,
                                tab_idx,
                                total_tabs,
                                self.aggregator.total_items(),
                            )

                            # Extra guard for animated icons at the bottom of a long list
                            if no_new_items_streak >= 6 and unchanged_streak >= 1:
                                break

                        # Scroll down directly on the Scrollbar position (3 ticks of -120 for +1 row advance with safe overlap)
                        self._scroll_ticks(
                            sb_x, sb_y, ticks=3, delta=-120, delay=0.05
                        )
                        self._sleep_interruptible(0.68)

        except pyautogui.FailSafeException:
            cancelled = True
            error_msg = "Aborted via corner failsafe."
        except ScanCancelled:
            cancelled = True
            error_msg = "Scan stopped by user (F8 / Stop)."
        except Exception as exc:
            error_msg = f"Scan error: {exc}"
        finally:
            self._stop_hotkey_listener()
            self._is_running = False
            if self._save_screenshots_only:
                out_dir_str = str(self._screenshots_dir or (get_app_dir() / "screenshots"))
                self.on_finished(out_dir_str, self._saved_frames, cancelled, error_msg)
            else:
                formatted = self.aggregator.format_game_guide()
                self.on_finished(formatted, self.aggregator.total_items(), cancelled, error_msg)
