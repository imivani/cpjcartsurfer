#!/usr/bin/env python3
"""
Capture a Chrome window (Club Penguin), normalize it to 1920x1080 client size,
set zoom to 100%, and display live mouse coordinates relative to the window.

Controls in preview window:
- q or Esc: Quit
- c: Save a screenshot of the captured client area
- b: Mark bbox start at current mouse position (relative to captured window)
- e: Mark bbox end at current mouse position and print bbox info
- r: Reset current bbox
- F1: Start bot steering logic
- F2: Stop bot steering logic
"""

from __future__ import annotations

import argparse
from collections import Counter
import csv
import ctypes
import datetime as dt
import os
import re
import sys
import time
from dataclasses import dataclass
from typing import Callable, Optional

try:
    import cv2
    import mss
    import numpy as np
    import win32api
    import win32con
    import win32gui
except ImportError as exc:
    print(
        "Missing dependency: "
        f"{exc}. Install with: pip install opencv-python mss numpy pywin32",
        file=sys.stderr,
    )
    raise

try:
    import pytesseract
except ImportError:
    pytesseract = None

try:
    import tkinter as tk
except ImportError:
    tk = None


@dataclass
class Rect:
    left: int
    top: int
    width: int
    height: int


@dataclass
class PendingAction:
    name: str
    keys: tuple[int, ...]
    start_at: float
    release_at: float
    block_until: float
    key_down: bool = False


@dataclass
class RuntimeTuning:
    reaction_delay: float
    hold_seconds: float
    cooldown_seconds: float
    signal_mode: str
    dark_max: int
    crash_white_min: int
    life_tolerance: int
    space_tap_ms: float
    space_cooldown_seconds: float
    combo_interval_seconds: float
    combo_animation_seconds: float
    combo_tap_ms: float
    combo_step_gap_ms: float


SIGNAL_MODE_VALUES = ["dark", "yellow", "auto"]


def enable_dpi_awareness() -> None:
    # Avoid DPI virtualization so window pixels and mouse coordinates line up.
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor DPI aware
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def find_chrome_window(title_contains: str) -> Optional[int]:
    needle = title_contains.lower().strip()
    matches: list[int] = []

    def _callback(hwnd: int, _: int) -> None:
        if not win32gui.IsWindowVisible(hwnd):
            return
        title = win32gui.GetWindowText(hwnd)
        if not title:
            return
        cls = win32gui.GetClassName(hwnd)
        if "chrome_widgetwin" not in cls.lower():
            return
        if needle in title.lower():
            matches.append(hwnd)

    win32gui.EnumWindows(_callback, 0)
    return matches[0] if matches else None


def list_chrome_titles(limit: int = 20) -> list[str]:
    titles: list[str] = []

    def _callback(hwnd: int, _: int) -> None:
        if not win32gui.IsWindowVisible(hwnd):
            return
        title = win32gui.GetWindowText(hwnd)
        if not title:
            return
        cls = win32gui.GetClassName(hwnd)
        if "chrome_widgetwin" not in cls.lower():
            return
        titles.append(title)

    win32gui.EnumWindows(_callback, 0)
    return titles[:limit]


def focus_window(hwnd: int) -> None:
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    else:
        win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        # Best-effort fallback: click title bar area to force activation.
        left, top, _, _ = win32gui.GetWindowRect(hwnd)
        win32api.SetCursorPos((left + 20, top + 10))
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass


def resize_window_client(hwnd: int, client_w: int, client_h: int) -> None:
    # Compute non-client frame thickness from current geometry, then resize.
    # This avoids relying on win32gui.AdjustWindowRectEx, which is missing in
    # some pywin32 builds.
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    window_w = max(1, right - left)
    window_h = max(1, bottom - top)

    c_left, c_top, c_right, c_bottom = win32gui.GetClientRect(hwnd)
    client_now_w = max(1, c_right - c_left)
    client_now_h = max(1, c_bottom - c_top)

    frame_w = window_w - client_now_w
    frame_h = window_h - client_now_h

    target_outer_w = max(100, client_w + frame_w)
    target_outer_h = max(100, client_h + frame_h)
    win32gui.MoveWindow(hwnd, left, top, target_outer_w, target_outer_h, True)

    # One correction pass in case window chrome changed after resize.
    c_left, c_top, c_right, c_bottom = win32gui.GetClientRect(hwnd)
    client_after_w = max(1, c_right - c_left)
    client_after_h = max(1, c_bottom - c_top)
    err_w = client_w - client_after_w
    err_h = client_h - client_after_h
    if err_w != 0 or err_h != 0:
        win32gui.MoveWindow(
            hwnd,
            left,
            top,
            max(100, target_outer_w + err_w),
            max(100, target_outer_h + err_h),
            True,
        )


def send_ctrl_zero() -> None:
    win32api.keybd_event(win32con.VK_CONTROL, 0, 0, 0)
    win32api.keybd_event(0x30, 0, 0, 0)  # '0'
    win32api.keybd_event(0x30, 0, win32con.KEYEVENTF_KEYUP, 0)
    win32api.keybd_event(win32con.VK_CONTROL, 0, win32con.KEYEVENTF_KEYUP, 0)


def get_client_rect_on_screen(hwnd: int) -> Rect:
    client = win32gui.GetClientRect(hwnd)
    (x0, y0) = win32gui.ClientToScreen(hwnd, (0, 0))
    width = client[2] - client[0]
    height = client[3] - client[1]
    return Rect(left=x0, top=y0, width=width, height=height)


def parse_point(value: str) -> tuple[int, int]:
    parts = [p.strip() for p in value.split(",")]
    if len(parts) != 2:
        raise argparse.ArgumentTypeError("Point must be 'x,y'.")
    try:
        return (int(parts[0]), int(parts[1]))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Point values must be integers.") from exc


def parse_rect(value: str) -> tuple[int, int, int, int]:
    parts = [p.strip() for p in value.split(",")]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("Rect must be 'x1,y1,x2,y2'.")
    try:
        x1, y1, x2, y2 = (int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3]))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Rect values must be integers.") from exc
    if x2 <= x1 or y2 <= y1:
        raise argparse.ArgumentTypeError("Rect must satisfy x2>x1 and y2>y1.")
    return (x1, y1, x2, y2)


def is_key_down(vk_code: int) -> bool:
    return bool(win32api.GetAsyncKeyState(vk_code) & 0x8000)


def sample_bgr(frame: np.ndarray, point: tuple[int, int]) -> Optional[tuple[int, int, int]]:
    x, y = point
    h, w = frame.shape[:2]
    if not (0 <= x < w and 0 <= y < h):
        return None
    b, g, r = frame[y, x]
    return int(b), int(g), int(r)


def bgr_to_hex(color: Optional[tuple[int, int, int]]) -> str:
    if color is None:
        return "out"
    b, g, r = color
    return f"#{r:02X}{g:02X}{b:02X}"


def parse_hex_rgb(value: str) -> tuple[int, int, int]:
    text = value.strip().lstrip("#")
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    if len(text) != 6:
        raise argparse.ArgumentTypeError("Hex color must be 3 or 6 hex chars, e.g. #999 or #999999.")
    try:
        rgb = int(text, 16)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Invalid hex color.") from exc
    return ((rgb >> 16) & 0xFF, (rgb >> 8) & 0xFF, rgb & 0xFF)


def point_in_rect(point: tuple[int, int], rect: tuple[int, int, int, int]) -> bool:
    x, y = point
    x1, y1, x2, y2 = rect
    return x1 <= x < x2 and y1 <= y < y2


def is_yellow_pixel(
    color_bgr: Optional[tuple[int, int, int]],
    hue_min: int,
    hue_max: int,
    sat_min: int,
    val_min: int,
) -> bool:
    if color_bgr is None:
        return False
    b, g, r = color_bgr
    pixel = np.array([[[b, g, r]]], dtype=np.uint8)
    h, s, v = cv2.cvtColor(pixel, cv2.COLOR_BGR2HSV)[0, 0]
    return hue_min <= int(h) <= hue_max and int(s) >= sat_min and int(v) >= val_min


def is_dark_pixel(color_bgr: Optional[tuple[int, int, int]], dark_max: int) -> bool:
    if color_bgr is None:
        return False
    b, g, r = color_bgr
    return int(max(r, g, b)) <= dark_max


def is_white_pixel(color_bgr: Optional[tuple[int, int, int]], white_min: int) -> bool:
    if color_bgr is None:
        return False
    b, g, r = color_bgr
    return int(min(r, g, b)) >= white_min


def is_color_close(
    color_bgr: Optional[tuple[int, int, int]],
    target_rgb: tuple[int, int, int],
    tolerance: int,
) -> bool:
    if color_bgr is None:
        return False
    b, g, r = color_bgr
    tr, tg, tb = target_rgb
    return abs(r - tr) <= tolerance and abs(g - tg) <= tolerance and abs(b - tb) <= tolerance


def find_white_in_rect(
    frame: np.ndarray,
    rect: tuple[int, int, int, int],
    white_min: int,
) -> Optional[tuple[int, int]]:
    x1, y1, x2, y2 = rect
    h, w = frame.shape[:2]
    x1 = max(0, min(x1, w))
    x2 = max(0, min(x2, w))
    y1 = max(0, min(y1, h))
    y2 = max(0, min(y2, h))
    if x2 <= x1 or y2 <= y1:
        return None

    roi = frame[y1:y2, x1:x2]
    if roi.size == 0:
        return None

    mask = np.min(roi, axis=2) >= white_min
    if not np.any(mask):
        return None

    ys, xs = np.where(mask)
    cx = (x2 - x1) / 2.0
    cy = (y2 - y1) / 2.0
    idx = int(np.argmin((xs - cx) ** 2 + (ys - cy) ** 2))
    return (x1 + int(xs[idx]), y1 + int(ys[idx]))


def tap_key(vk_code: int, hold_seconds: float = 0.06) -> None:
    win32api.keybd_event(vk_code, 0, 0, 0)
    time.sleep(max(0.0, hold_seconds))
    win32api.keybd_event(vk_code, 0, win32con.KEYEVENTF_KEYUP, 0)


def press_keys(keys: tuple[int, ...]) -> None:
    for vk in keys:
        win32api.keybd_event(vk, 0, 0, 0)


def release_keys(keys: tuple[int, ...]) -> None:
    for vk in keys:
        win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)


def click_client_point(client_rect: Rect, point: tuple[int, int]) -> None:
    x, y = point
    sx = client_rect.left + x
    sy = client_rect.top + y
    win32api.SetCursorPos((sx, sy))
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)


def _ocr_numeric_candidates(gray: np.ndarray, max_digits: int = 0) -> list[int]:
    if pytesseract is None:
        return []
    blur = cv2.GaussianBlur(gray, (3, 3), 0)
    variants = [
        gray,
        blur,
        cv2.threshold(blur, 120, 255, cv2.THRESH_BINARY_INV)[1],
        cv2.threshold(blur, 170, 255, cv2.THRESH_BINARY)[1],
        cv2.adaptiveThreshold(blur, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 21, 4),
    ]
    out: list[int] = []
    for img in variants:
        try:
            text = pytesseract.image_to_string(img, config="--psm 7 -c tessedit_char_whitelist=0123456789")
        except Exception:
            continue
        digits = re.sub(r"\D+", "", text or "")
        if max_digits > 0 and len(digits) > max_digits:
            digits = digits[-max_digits:]
        if not digits:
            continue
        try:
            out.append(int(digits))
        except ValueError:
            continue
    return out


def _select_stable_int(candidates: list[int]) -> Optional[int]:
    if not candidates:
        return None
    counts = Counter(candidates)
    best_freq = max(counts.values())
    if best_freq >= 2:
        tied = sorted(v for v, freq in counts.items() if freq == best_freq)
        return tied[len(tied) // 2]
    # No repeated hit: use median to avoid high outliers.
    ordered = sorted(candidates)
    return ordered[len(ordered) // 2]


def parse_score_ocr(frame: np.ndarray, score_rect: tuple[int, int, int, int], max_digits: int = 6) -> Optional[str]:
    if pytesseract is None:
        return None
    x1, y1, x2, y2 = score_rect
    h, w = frame.shape[:2]
    if x1 < 0 or y1 < 0 or x2 > w or y2 > h or x2 <= x1 or y2 <= y1:
        return None

    roi = frame[y1:y2, x1:x2]
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    value = _select_stable_int(_ocr_numeric_candidates(gray, max_digits=max_digits))
    if value is None:
        return None
    return str(value)


def parse_numeric_ocr(frame: np.ndarray, rect: tuple[int, int, int, int], max_digits: int = 0) -> Optional[int]:
    if pytesseract is None:
        return None
    x1, y1, x2, y2 = rect
    h, w = frame.shape[:2]
    if x1 < 0 or y1 < 0 or x2 > w or y2 > h or x2 <= x1 or y2 <= y1:
        return None

    roi = frame[y1:y2, x1:x2]
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    return _select_stable_int(_ocr_numeric_candidates(gray, max_digits=max_digits))


def append_game_stats_csv(csv_path: str, row: dict[str, object]) -> None:
    fieldnames = [
        "timestamp",
        "run_id",
        "end_reason",
        "duration_s",
        "score",
        "coins",
        "crashes_total",
        "crashes_white",
        "crashes_life",
        "turns_total",
        "turns_left",
        "turns_right",
        "combo_a",
        "combo_b",
    ]

    parent = os.path.dirname(csv_path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    exists = os.path.isfile(csv_path) and os.path.getsize(csv_path) > 0
    with open(csv_path, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if not exists:
            writer.writeheader()
        out = {k: row.get(k, "") for k in fieldnames}
        writer.writerow(out)


def _parse_int(value: object) -> Optional[int]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def load_stats_summary(csv_path: str, coins_history_limit: int = 80) -> dict[str, object]:
    summary = {
        "logged_runs": 0,
        "max_run_id": 0,
        "high_score": None,
        "last_score": None,
        "last_coins": None,
        "last_crashes_total": 0,
        "last_turns_left": 0,
        "last_turns_right": 0,
        "last_combo_a": 0,
        "last_combo_b": 0,
        "coins_sum": 0,
        "coins_count": 0,
        "coins_history": [],
        "score_history": [],
        "crash_history": [],
        "crashes_sum": 0,
        "crashes_count": 0,
    }
    if not os.path.isfile(csv_path):
        return summary

    try:
        with open(csv_path, "r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            coins_history: list[int] = []
            for row in reader:
                summary["logged_runs"] = int(summary["logged_runs"]) + 1
                run_id = _parse_int(row.get("run_id"))
                if run_id is not None:
                    summary["max_run_id"] = max(int(summary["max_run_id"]), run_id)

                score_history: list[int] = summary["score_history"]  # type: ignore[assignment]
                score = _parse_int(row.get("score"))
                if score is not None:
                    summary["last_score"] = score
                    high_score = summary["high_score"]
                    summary["high_score"] = score if high_score is None else max(int(high_score), score)
                    score_history.append(score)
                    if len(score_history) > coins_history_limit:
                        summary["score_history"] = score_history[-coins_history_limit:]

                coins = _parse_int(row.get("coins"))
                if coins is not None:
                    summary["last_coins"] = coins
                    summary["coins_sum"] = int(summary["coins_sum"]) + coins
                    summary["coins_count"] = int(summary["coins_count"]) + 1
                    coins_history.append(coins)
                    if len(coins_history) > coins_history_limit:
                        coins_history = coins_history[-coins_history_limit:]

                crashes_total = _parse_int(row.get("crashes_total"))
                turns_left = _parse_int(row.get("turns_left"))
                turns_right = _parse_int(row.get("turns_right"))
                combo_a = _parse_int(row.get("combo_a"))
                combo_b = _parse_int(row.get("combo_b"))
                if crashes_total is not None:
                    summary["last_crashes_total"] = crashes_total
                    summary["crashes_sum"] = int(summary["crashes_sum"]) + crashes_total
                    summary["crashes_count"] = int(summary["crashes_count"]) + 1
                    crash_history = summary["crash_history"]  # type: ignore[assignment]
                    crash_history.append(crashes_total)
                    if len(crash_history) > coins_history_limit:
                        summary["crash_history"] = crash_history[-coins_history_limit:]
                if turns_left is not None:
                    summary["last_turns_left"] = turns_left
                if turns_right is not None:
                    summary["last_turns_right"] = turns_right
                if combo_a is not None:
                    summary["last_combo_a"] = combo_a
                if combo_b is not None:
                    summary["last_combo_b"] = combo_b

            summary["coins_history"] = coins_history
    except Exception as exc:
        print(f"Warning: failed reading stats CSV {csv_path}: {exc}")
    return summary


class DashboardUI:
    def __init__(self, defaults: RuntimeTuning) -> None:
        if tk is None:
            raise RuntimeError("tkinter is not available")

        self.root = tk.Tk()
        self.root.title("Club Penguin Bot Dashboard")
        self.root.geometry("1220x860")
        self.root.minsize(1100, 760)
        self.root.configure(bg="#0B1020")
        self.alive = True
        self.root.protocol("WM_DELETE_WINDOW", self.close)

        self._graph_last_data: dict[str, tuple[int, ...]] = {
            "coins": (),
            "score": (),
            "crash": (),
        }
        self._graph_next_at = 0.0
        self._debug_active = False
        self._request_start = False
        self._request_stop = False
        self._request_toggle_debug: Optional[bool] = None
        self._event_lines: list[str] = []
        self._event_max = 220

        # Keep only core knobs in dashboard. Advanced thresholds stay in config/debug.
        self.reaction_delay_ms = tk.DoubleVar(value=round(defaults.reaction_delay * 1000.0))
        self.hold_ms = tk.DoubleVar(value=round(defaults.hold_seconds * 1000.0))

        self.card_vars = {
            "runs": tk.StringVar(value="0"),
            "session_runs": tk.StringVar(value="0"),
            "high_score": tk.StringVar(value="n/a"),
            "avg_coins": tk.StringVar(value="n/a"),
            "session_coins": tk.StringVar(value="0"),
            "total_coins": tk.StringVar(value="0"),
            "avg_crashes": tk.StringVar(value="n/a"),
            "last_score": tk.StringVar(value="n/a"),
        }
        self.status_var = tk.StringVar(value="STOPPED")
        self.debug_var = tk.StringVar(value="DEBUG OFF")
        self.run_vars = {
            "state": tk.StringVar(value="IDLE"),
            "run_id": tk.StringVar(value="-"),
            "duration": tk.StringVar(value="0.0s"),
            "crashes": tk.StringVar(value="0"),
            "turns": tk.StringVar(value="L0 / R0"),
            "combos": tk.StringVar(value="A0 / B0"),
            "last_coins": tk.StringVar(value="n/a"),
        }

        self._build_layout()

    def _build_layout(self) -> None:
        root_bg = "#0B1020"
        card_bg = "#111A33"
        text_main = "#E7ECF5"
        text_dim = "#9AA6BD"

        outer = tk.Frame(self.root, bg=root_bg)
        outer.pack(fill="both", expand=True, padx=14, pady=14)

        header = tk.Frame(outer, bg=root_bg)
        header.pack(fill="x")
        title_row = tk.Frame(header, bg=root_bg)
        title_row.pack(fill="x")
        tk.Label(
            title_row,
            text="Club Penguin Bot Launcher",
            bg=root_bg,
            fg=text_main,
            font=("Segoe UI", 17, "bold"),
        ).pack(side="left", anchor="w")
        self.status_badge = tk.Label(
            title_row,
            textvariable=self.status_var,
            bg="#7F1D1D",
            fg="#FEE2E2",
            font=("Segoe UI", 10, "bold"),
            padx=10,
            pady=4,
        )
        self.status_badge.pack(side="right", padx=(8, 0))
        self.debug_badge = tk.Label(
            title_row,
            textvariable=self.debug_var,
            bg="#1E293B",
            fg="#BFDBFE",
            font=("Segoe UI", 10, "bold"),
            padx=10,
            pady=4,
        )
        self.debug_badge.pack(side="right")

        tk.Label(
            header,
            text="Use the launcher buttons or F1/F2 hotkeys. Debug capture opens only on demand.",
            bg=root_bg,
            fg=text_dim,
            font=("Segoe UI", 10),
        ).pack(anchor="w", pady=(3, 8))

        actions = tk.Frame(outer, bg=root_bg)
        actions.pack(fill="x", pady=(0, 10))
        self.btn_start = tk.Button(
            actions,
            text="Start Bot (F1)",
            command=self._on_start,
            bg="#065F46",
            fg="#ECFDF5",
            activebackground="#047857",
            activeforeground="#ECFDF5",
            relief="flat",
            bd=0,
            font=("Segoe UI", 10, "bold"),
            padx=12,
            pady=8,
        )
        self.btn_start.pack(side="left", padx=(0, 8))
        self.btn_stop = tk.Button(
            actions,
            text="Stop Bot (F2)",
            command=self._on_stop,
            bg="#7F1D1D",
            fg="#FEF2F2",
            activebackground="#991B1B",
            activeforeground="#FEF2F2",
            relief="flat",
            bd=0,
            font=("Segoe UI", 10, "bold"),
            padx=12,
            pady=8,
        )
        self.btn_stop.pack(side="left", padx=(0, 8))
        self.btn_debug = tk.Button(
            actions,
            text="Show Debug Capture",
            command=self._on_toggle_debug,
            bg="#1D4ED8",
            fg="#EFF6FF",
            activebackground="#2563EB",
            activeforeground="#EFF6FF",
            relief="flat",
            bd=0,
            font=("Segoe UI", 10, "bold"),
            padx=12,
            pady=8,
        )
        self.btn_debug.pack(side="left")

        cards_top = tk.Frame(outer, bg=root_bg)
        cards_top.pack(fill="x", pady=(0, 8))
        self._metric_card(cards_top, "Session Coins", self.card_vars["session_coins"], card_bg, text_main, text_dim).pack(
            side="left", fill="x", expand=True, padx=4
        )
        self._metric_card(cards_top, "Total Coins", self.card_vars["total_coins"], card_bg, text_main, text_dim).pack(
            side="left", fill="x", expand=True, padx=4
        )
        self._metric_card(cards_top, "Avg Coins", self.card_vars["avg_coins"], card_bg, text_main, text_dim).pack(
            side="left", fill="x", expand=True, padx=4
        )
        self._metric_card(cards_top, "High Score", self.card_vars["high_score"], card_bg, text_main, text_dim).pack(
            side="left", fill="x", expand=True, padx=4
        )

        cards_bottom = tk.Frame(outer, bg=root_bg)
        cards_bottom.pack(fill="x", pady=(0, 12))
        self._metric_card(cards_bottom, "Session Runs", self.card_vars["session_runs"], card_bg, text_main, text_dim).pack(
            side="left", fill="x", expand=True, padx=4
        )
        self._metric_card(cards_bottom, "Logged Runs", self.card_vars["runs"], card_bg, text_main, text_dim).pack(
            side="left", fill="x", expand=True, padx=4
        )
        self._metric_card(cards_bottom, "Avg Crashes", self.card_vars["avg_crashes"], card_bg, text_main, text_dim).pack(
            side="left", fill="x", expand=True, padx=4
        )
        self._metric_card(cards_bottom, "Last Score", self.card_vars["last_score"], card_bg, text_main, text_dim).pack(
            side="left", fill="x", expand=True, padx=4
        )

        mid = tk.Frame(outer, bg=root_bg)
        mid.pack(fill="x", pady=(0, 12))

        controls = tk.Frame(mid, bg=card_bg, highlightthickness=1, highlightbackground="#25304A")
        controls.pack(side="left", fill="both", expand=True, padx=(0, 6))
        tk.Label(
            controls,
            text="Core Tuning",
            bg=card_bg,
            fg=text_main,
            font=("Segoe UI", 12, "bold"),
        ).pack(anchor="w", padx=10, pady=(8, 6))
        self._add_slider(controls, "Reaction Delay", self.reaction_delay_ms, 0, 1500, "ms")
        self._add_slider(controls, "Turn Hold", self.hold_ms, 300, 3000, "ms")
        tk.Label(
            controls,
            text="Advanced detection thresholds are fixed in script/debug mode.",
            bg=card_bg,
            fg=text_dim,
            font=("Segoe UI", 9),
        ).pack(anchor="w", padx=10, pady=(8, 10))

        run_panel = tk.Frame(mid, bg=card_bg, highlightthickness=1, highlightbackground="#25304A", width=260)
        run_panel.pack(side="right", fill="both", padx=(6, 0))
        run_panel.pack_propagate(False)
        tk.Label(
            run_panel,
            text="Run Snapshot",
            bg=card_bg,
            fg=text_main,
            font=("Segoe UI", 12, "bold"),
        ).pack(anchor="w", padx=10, pady=(8, 10))
        self._kv(run_panel, "State", self.run_vars["state"], card_bg, text_main, text_dim)
        self._kv(run_panel, "Run ID", self.run_vars["run_id"], card_bg, text_main, text_dim)
        self._kv(run_panel, "Duration", self.run_vars["duration"], card_bg, text_main, text_dim)
        self._kv(run_panel, "Crashes", self.run_vars["crashes"], card_bg, text_main, text_dim)
        self._kv(run_panel, "Turns", self.run_vars["turns"], card_bg, text_main, text_dim)
        self._kv(run_panel, "Combos", self.run_vars["combos"], card_bg, text_main, text_dim)
        self._kv(run_panel, "Last Coins", self.run_vars["last_coins"], card_bg, text_main, text_dim)

        analytics = tk.Frame(outer, bg=root_bg)
        analytics.pack(fill="both", expand=True)

        graphs_col = tk.Frame(analytics, bg=root_bg)
        graphs_col.pack(side="left", fill="both", expand=True, padx=(0, 6))
        self.coins_canvas = self._graph_card(graphs_col, "Coins Trend", card_bg, text_main)
        self.score_canvas = self._graph_card(graphs_col, "Score Trend", card_bg, text_main)
        self.crash_canvas = self._graph_card(graphs_col, "Crashes Per Run", card_bg, text_main)

        log_col = tk.Frame(analytics, bg=card_bg, highlightthickness=1, highlightbackground="#25304A", width=420)
        log_col.pack(side="right", fill="both")
        log_col.pack_propagate(False)
        tk.Label(
            log_col,
            text="Live Activity",
            bg=card_bg,
            fg=text_main,
            font=("Segoe UI", 12, "bold"),
        ).pack(anchor="w", padx=10, pady=(8, 6))
        self.activity_text = tk.Text(
            log_col,
            bg="#0D1428",
            fg="#D8E7FF",
            insertbackground="#D8E7FF",
            wrap="word",
            font=("Consolas", 9),
            relief="flat",
            height=10,
        )
        self.activity_text.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        self.activity_text.configure(state="disabled")

    def _metric_card(self, parent: tk.Frame, title: str, value_var: tk.StringVar, bg: str, fg_main: str, fg_dim: str) -> tk.Frame:
        frame = tk.Frame(parent, bg=bg, highlightthickness=1, highlightbackground="#25304A")
        tk.Label(frame, text=title, bg=bg, fg=fg_dim, font=("Segoe UI", 10)).pack(anchor="w", padx=10, pady=(8, 2))
        tk.Label(frame, textvariable=value_var, bg=bg, fg=fg_main, font=("Segoe UI", 16, "bold")).pack(
            anchor="w", padx=10, pady=(0, 8)
        )
        return frame

    def _kv(self, parent: tk.Frame, label: str, value_var: tk.StringVar, bg: str, fg_main: str, fg_dim: str) -> None:
        row = tk.Frame(parent, bg=bg)
        row.pack(fill="x", padx=10, pady=2)
        tk.Label(row, text=label, bg=bg, fg=fg_dim, font=("Segoe UI", 10)).pack(side="left")
        tk.Label(row, textvariable=value_var, bg=bg, fg=fg_main, font=("Segoe UI", 10, "bold")).pack(side="right")

    def _add_slider(self, parent: tk.Frame, label: str, var: tk.DoubleVar, vmin: float, vmax: float, suffix: str) -> None:
        bg = parent["bg"]
        fg_main = "#E7ECF5"
        fg_dim = "#9AA6BD"
        row = tk.Frame(parent, bg=bg)
        row.pack(fill="x", padx=10, pady=(2, 4))
        value_var = tk.StringVar(value="")

        def update_label(*_: object) -> None:
            val = var.get()
            if abs(val - round(val)) < 1e-6:
                value_var.set(f"{int(round(val))}{suffix}")
            else:
                value_var.set(f"{val:.1f}{suffix}")

        var.trace_add("write", update_label)
        update_label()

        top = tk.Frame(row, bg=bg)
        top.pack(fill="x")
        tk.Label(top, text=label, bg=bg, fg=fg_dim, font=("Segoe UI", 10)).pack(side="left")
        tk.Label(top, textvariable=value_var, bg=bg, fg=fg_main, font=("Segoe UI", 10, "bold")).pack(side="right")
        scale = tk.Scale(
            row,
            variable=var,
            from_=vmin,
            to=vmax,
            orient="horizontal",
            showvalue=0,
            resolution=1,
            bg=bg,
            fg=fg_main,
            troughcolor="#1E293B",
            activebackground="#2DD4BF",
            highlightthickness=0,
            bd=0,
            sliderlength=18,
        )
        scale.pack(fill="x")

    def _graph_card(self, parent: tk.Frame, title: str, bg: str, fg_main: str) -> tk.Canvas:
        frame = tk.Frame(parent, bg=bg, highlightthickness=1, highlightbackground="#25304A")
        frame.pack(fill="both", expand=True, pady=4)
        tk.Label(
            frame,
            text=title,
            bg=bg,
            fg=fg_main,
            font=("Segoe UI", 11, "bold"),
        ).pack(anchor="w", padx=10, pady=(6, 4))
        canvas = tk.Canvas(
            frame,
            bg="#0F172A",
            highlightthickness=1,
            highlightbackground="#26344E",
            height=145,
            relief="flat",
        )
        canvas.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        return canvas

    def _on_start(self) -> None:
        self._request_start = True

    def _on_stop(self) -> None:
        self._request_stop = True

    def _on_toggle_debug(self) -> None:
        self._request_toggle_debug = not self._debug_active

    def consume_actions(self) -> dict[str, object]:
        out = {
            "start": self._request_start,
            "stop": self._request_stop,
            "toggle_debug": self._request_toggle_debug,
        }
        self._request_start = False
        self._request_stop = False
        self._request_toggle_debug = None
        return out

    def _sanitize_event(self, message: str) -> str:
        clean = message.strip()
        if not clean:
            return ""
        clean = re.sub(r"\(\s*\d+\s*,\s*\d+\s*\)", "", clean)
        clean = re.sub(r"#[0-9A-Fa-f]{3,6}", "", clean)
        clean = re.sub(r"\s+", " ", clean).strip(" -|")
        return clean

    def append_event(self, message: str) -> None:
        if not self.alive:
            return
        clean = self._sanitize_event(message)
        if not clean:
            return
        ts = dt.datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {clean}"
        self._event_lines.append(line)
        if len(self._event_lines) > self._event_max:
            self._event_lines = self._event_lines[-self._event_max :]
        try:
            self.activity_text.configure(state="normal")
            self.activity_text.delete("1.0", "end")
            self.activity_text.insert("end", "\n".join(self._event_lines))
            self.activity_text.see("end")
            self.activity_text.configure(state="disabled")
        except Exception:
            pass

    def get_runtime_tuning(self, fallback: RuntimeTuning) -> RuntimeTuning:
        return RuntimeTuning(
            reaction_delay=max(0.0, float(self.reaction_delay_ms.get()) / 1000.0),
            hold_seconds=max(0.0, float(self.hold_ms.get()) / 1000.0),
            cooldown_seconds=fallback.cooldown_seconds,
            signal_mode=fallback.signal_mode,
            dark_max=fallback.dark_max,
            crash_white_min=fallback.crash_white_min,
            life_tolerance=fallback.life_tolerance,
            space_tap_ms=fallback.space_tap_ms,
            space_cooldown_seconds=fallback.space_cooldown_seconds,
            combo_interval_seconds=fallback.combo_interval_seconds,
            combo_animation_seconds=fallback.combo_animation_seconds,
            combo_tap_ms=fallback.combo_tap_ms,
            combo_step_gap_ms=fallback.combo_step_gap_ms,
        )

    def update_stats(self, snapshot: dict[str, object]) -> None:
        def _fmt(value: object) -> str:
            return "n/a" if value is None or value == "" else str(value)

        self.card_vars["runs"].set(_fmt(snapshot.get("logged_runs")))
        self.card_vars["session_runs"].set(_fmt(snapshot.get("session_runs")))
        self.card_vars["high_score"].set(_fmt(snapshot.get("high_score")))
        avg_coins = snapshot.get("avg_coins")
        if isinstance(avg_coins, (int, float)):
            self.card_vars["avg_coins"].set(f"{avg_coins:.1f}")
        else:
            self.card_vars["avg_coins"].set("n/a")
        self.card_vars["session_coins"].set(_fmt(snapshot.get("session_coins_total")))
        self.card_vars["total_coins"].set(_fmt(snapshot.get("total_coins")))
        avg_crashes = snapshot.get("avg_crashes")
        if isinstance(avg_crashes, (int, float)):
            self.card_vars["avg_crashes"].set(f"{avg_crashes:.2f}")
        else:
            self.card_vars["avg_crashes"].set("n/a")
        self.card_vars["last_score"].set(_fmt(snapshot.get("last_score")))

        bot_active = bool(snapshot.get("bot_active"))
        run_active = bool(snapshot.get("run_active"))
        debug_view = bool(snapshot.get("debug_view"))
        self._debug_active = debug_view
        self.debug_var.set("DEBUG ON" if debug_view else "DEBUG OFF")
        self.debug_badge.config(bg=("#14532D" if debug_view else "#1E293B"), fg=("#DCFCE7" if debug_view else "#BFDBFE"))
        self.btn_debug.config(text=("Hide Debug Capture" if debug_view else "Show Debug Capture"))

        if run_active:
            launcher_state = "PLAYING"
            self.status_badge.config(bg="#14532D", fg="#DCFCE7")
        elif bot_active:
            launcher_state = "ARMED"
            self.status_badge.config(bg="#1E3A8A", fg="#DBEAFE")
        else:
            launcher_state = "STOPPED"
            self.status_badge.config(bg="#7F1D1D", fg="#FEE2E2")
        self.status_var.set(launcher_state)
        self.btn_start.config(state=(tk.DISABLED if bot_active else tk.NORMAL))
        self.btn_stop.config(state=(tk.NORMAL if bot_active else tk.DISABLED))

        self.run_vars["state"].set("ACTIVE" if run_active else ("BOT ON" if bot_active else "STOPPED"))
        self.run_vars["run_id"].set(_fmt(snapshot.get("run_id")))
        duration = snapshot.get("run_duration_s")
        if isinstance(duration, (int, float)):
            self.run_vars["duration"].set(f"{duration:.1f}s")
        else:
            self.run_vars["duration"].set("0.0s")
        self.run_vars["crashes"].set(_fmt(snapshot.get("run_crashes")))
        self.run_vars["turns"].set(f"L{_fmt(snapshot.get('run_turns_left'))} / R{_fmt(snapshot.get('run_turns_right'))}")
        self.run_vars["combos"].set(f"A{_fmt(snapshot.get('run_combo_a'))} / B{_fmt(snapshot.get('run_combo_b'))}")
        self.run_vars["last_coins"].set(_fmt(snapshot.get("last_coins")))

        coins_history = self._extract_series(snapshot.get("coins_history"))
        score_history = self._extract_series(snapshot.get("score_history"))
        crash_history = self._extract_series(snapshot.get("crash_history"))
        data_coins = tuple(coins_history[-60:])
        data_scores = tuple(score_history[-60:])
        data_crash = tuple(crash_history[-60:])
        now = time.monotonic()
        if (
            data_coins != self._graph_last_data["coins"]
            or data_scores != self._graph_last_data["score"]
            or data_crash != self._graph_last_data["crash"]
            or now >= self._graph_next_at
        ):
            self._graph_last_data["coins"] = data_coins
            self._graph_last_data["score"] = data_scores
            self._graph_last_data["crash"] = data_crash
            self._graph_next_at = now + 0.2
            self._draw_line_graph(self.coins_canvas, list(data_coins), "#22D3EE", "#67E8F9", "No coin history yet")
            self._draw_line_graph(self.score_canvas, list(data_scores), "#60A5FA", "#BFDBFE", "No score history yet")
            self._draw_bar_graph(self.crash_canvas, list(data_crash), "#F97316", "No crash history yet")

    def _extract_series(self, raw: object) -> list[int]:
        out: list[int] = []
        if isinstance(raw, list):
            for v in raw:
                if isinstance(v, (int, float)):
                    out.append(int(v))
        return out

    def _draw_line_graph(self, canvas: tk.Canvas, values: list[int], line_color: str, dot_color: str, empty_text: str) -> None:
        c = canvas
        c.delete("all")
        width = max(10, int(c.winfo_width()))
        height = max(10, int(c.winfo_height()))
        c.create_rectangle(0, 0, width, height, fill="#0F172A", outline="")

        if not values:
            c.create_text(width // 2, height // 2, text=empty_text, fill="#93A4BC", font=("Segoe UI", 10))
            return

        pad_x = 36
        pad_y = 26
        plot_w = max(10, width - 2 * pad_x)
        plot_h = max(10, height - 2 * pad_y)

        for i in range(5):
            y = pad_y + i * (plot_h / 4.0)
            c.create_line(pad_x, y, width - pad_x, y, fill="#1E2A42", width=1)

        vmin = min(values)
        vmax = max(values)
        if vmax == vmin:
            vmax = vmin + 1

        points: list[float] = []
        for i, value in enumerate(values):
            x = pad_x + (i / max(1, len(values) - 1)) * plot_w
            y = pad_y + (1.0 - ((value - vmin) / (vmax - vmin))) * plot_h
            points.extend((x, y))

        if len(points) >= 4:
            c.create_line(*points, fill=line_color, width=2, smooth=True)
        for i in range(0, len(points), 2):
            x = points[i]
            y = points[i + 1]
            c.create_oval(x - 2, y - 2, x + 2, y + 2, fill=dot_color, outline="")

        c.create_text(pad_x, pad_y - 10, text=f"max {max(values)}", fill="#8FB3D9", anchor="w", font=("Segoe UI", 9))
        c.create_text(pad_x, height - 8, text=f"min {min(values)}", fill="#8FB3D9", anchor="w", font=("Segoe UI", 9))
        c.create_text(width - pad_x, pad_y - 10, text=f"runs {len(values)}", fill="#8FB3D9", anchor="e", font=("Segoe UI", 9))

    def _draw_bar_graph(self, canvas: tk.Canvas, values: list[int], bar_color: str, empty_text: str) -> None:
        c = canvas
        c.delete("all")
        width = max(10, int(c.winfo_width()))
        height = max(10, int(c.winfo_height()))
        c.create_rectangle(0, 0, width, height, fill="#0F172A", outline="")

        if not values:
            c.create_text(width // 2, height // 2, text=empty_text, fill="#93A4BC", font=("Segoe UI", 10))
            return

        pad_x = 36
        pad_y = 24
        plot_w = max(10, width - 2 * pad_x)
        plot_h = max(10, height - 2 * pad_y)
        vmax = max(values)
        if vmax <= 0:
            vmax = 1
        count = len(values)
        bar_w = max(1.0, plot_w / max(1, count))
        for i, v in enumerate(values):
            h = (v / vmax) * plot_h
            x1 = pad_x + i * bar_w + 1
            x2 = pad_x + (i + 1) * bar_w - 1
            y2 = pad_y + plot_h
            y1 = y2 - h
            c.create_rectangle(x1, y1, x2, y2, fill=bar_color, outline="")

        c.create_text(pad_x, pad_y - 10, text=f"max {max(values)}", fill="#8FB3D9", anchor="w", font=("Segoe UI", 9))
        c.create_text(pad_x, height - 8, text=f"avg {sum(values)/len(values):.2f}", fill="#8FB3D9", anchor="w", font=("Segoe UI", 9))
        c.create_text(width - pad_x, pad_y - 10, text=f"runs {len(values)}", fill="#8FB3D9", anchor="e", font=("Segoe UI", 9))

    def pump(self) -> bool:
        if not self.alive:
            return False
        try:
            self.root.update_idletasks()
            self.root.update()
            return True
        except Exception:
            self.alive = False
            return False

    def close(self) -> None:
        if not self.alive:
            return
        self.alive = False
        try:
            self.root.destroy()
        except Exception:
            pass


class StdoutTee:
    def __init__(self, stream: object, on_line: Callable[[str], None]) -> None:
        self.stream = stream
        self.on_line = on_line
        self._buffer = ""

    def write(self, text: str) -> int:
        if not isinstance(text, str):
            text = str(text)
        written = 0
        try:
            written = self.stream.write(text)
        except Exception:
            written = len(text)
        self._buffer += text
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            line = line.rstrip("\r")
            if line:
                try:
                    self.on_line(line)
                except Exception:
                    pass
        return written if isinstance(written, int) else len(text)

    def flush(self) -> None:
        try:
            self.stream.flush()
        except Exception:
            pass

    def isatty(self) -> bool:
        try:
            return bool(self.stream.isatty())
        except Exception:
            return False

    def __getattr__(self, name: str) -> object:
        return getattr(self.stream, name)


def _noop_trackbar(_: int) -> None:
    return


def init_tuning_ui(window_name: str, defaults: RuntimeTuning) -> None:
    cv2.namedWindow(window_name, cv2.WINDOW_NORMAL)
    cv2.resizeWindow(window_name, 980, 520)
    cv2.createTrackbar("Delay", window_name, int(round(defaults.reaction_delay * 1000.0)), 3000, _noop_trackbar)
    cv2.createTrackbar("Hold", window_name, int(round(defaults.hold_seconds * 1000.0)), 4000, _noop_trackbar)
    cv2.createTrackbar("TurnCD", window_name, int(round(defaults.cooldown_seconds * 1000.0)), 2000, _noop_trackbar)
    cv2.createTrackbar("Mode", window_name, SIGNAL_MODE_VALUES.index(defaults.signal_mode), len(SIGNAL_MODE_VALUES) - 1, _noop_trackbar)
    cv2.createTrackbar("DarkMax", window_name, int(defaults.dark_max), 255, _noop_trackbar)
    cv2.createTrackbar("WhiteMin", window_name, int(defaults.crash_white_min), 255, _noop_trackbar)
    cv2.createTrackbar("LifeTol", window_name, int(defaults.life_tolerance), 80, _noop_trackbar)
    cv2.createTrackbar("SpTap", window_name, int(round(defaults.space_tap_ms)), 300, _noop_trackbar)
    cv2.createTrackbar("SpCD", window_name, int(round(defaults.space_cooldown_seconds * 1000.0)), 4000, _noop_trackbar)
    cv2.createTrackbar("CInt", window_name, int(round(defaults.combo_interval_seconds * 1000.0)), 4000, _noop_trackbar)
    cv2.createTrackbar("CAnim", window_name, int(round(defaults.combo_animation_seconds * 1000.0)), 2000, _noop_trackbar)
    cv2.createTrackbar("CTap", window_name, int(round(defaults.combo_tap_ms)), 300, _noop_trackbar)
    cv2.createTrackbar("CGap", window_name, int(round(defaults.combo_step_gap_ms)), 500, _noop_trackbar)


def read_tuning_ui(window_name: str, fallback: RuntimeTuning) -> RuntimeTuning:
    try:
        reaction_delay = cv2.getTrackbarPos("Delay", window_name) / 1000.0
        hold_seconds = cv2.getTrackbarPos("Hold", window_name) / 1000.0
        cooldown_seconds = cv2.getTrackbarPos("TurnCD", window_name) / 1000.0
        mode_idx = cv2.getTrackbarPos("Mode", window_name)
        mode_idx = max(0, min(mode_idx, len(SIGNAL_MODE_VALUES) - 1))
        signal_mode = SIGNAL_MODE_VALUES[mode_idx]
        dark_max = cv2.getTrackbarPos("DarkMax", window_name)
        crash_white_min = cv2.getTrackbarPos("WhiteMin", window_name)
        life_tolerance = cv2.getTrackbarPos("LifeTol", window_name)
        space_tap_ms = max(1.0, float(cv2.getTrackbarPos("SpTap", window_name)))
        space_cooldown_seconds = cv2.getTrackbarPos("SpCD", window_name) / 1000.0
        combo_interval_seconds = cv2.getTrackbarPos("CInt", window_name) / 1000.0
        combo_animation_seconds = cv2.getTrackbarPos("CAnim", window_name) / 1000.0
        combo_tap_ms = max(1.0, float(cv2.getTrackbarPos("CTap", window_name)))
        combo_step_gap_ms = max(0.0, float(cv2.getTrackbarPos("CGap", window_name)))
        return RuntimeTuning(
            reaction_delay=reaction_delay,
            hold_seconds=hold_seconds,
            cooldown_seconds=cooldown_seconds,
            signal_mode=signal_mode,
            dark_max=dark_max,
            crash_white_min=crash_white_min,
            life_tolerance=life_tolerance,
            space_tap_ms=space_tap_ms,
            space_cooldown_seconds=space_cooldown_seconds,
            combo_interval_seconds=combo_interval_seconds,
            combo_animation_seconds=combo_animation_seconds,
            combo_tap_ms=combo_tap_ms,
            combo_step_gap_ms=combo_step_gap_ms,
        )
    except Exception:
        return fallback


def draw_hud(
    frame: np.ndarray,
    mouse_rel: tuple[int, int],
    inside: bool,
    color_hex: str,
    bbox_start: Optional[tuple[int, int]],
    bbox_end: Optional[tuple[int, int]],
    game_rect: tuple[int, int, int, int],
    right_point: tuple[int, int],
    left_point: tuple[int, int],
    crash_point: tuple[int, int],
    life_points: list[tuple[int, int]],
    life_hexes: list[str],
    lives_remaining: int,
    score_ocr: str,
    score_rect: tuple[int, int, int, int],
    close_point: tuple[int, int],
    quit_point: tuple[int, int],
    quit_hint_point: tuple[int, int],
    quit_dialog: bool,
    play_menu_point: tuple[int, int],
    play_menu_hex: str,
    play_menu_hit: bool,
    resume_trigger_point: tuple[int, int],
    resume_trigger_hex: str,
    resume_trigger_hit: bool,
    resume_wait_point: tuple[int, int],
    resume_wait_hex: str,
    resume_wait_hit: bool,
    resume_active: bool,
    mine_room_point: tuple[int, int],
    mine_room_hex: str,
    mine_room_hit: bool,
    mine_seq_active: bool,
    room_nav_active: bool,
    disconnect_point: tuple[int, int],
    disconnect_hex: str,
    disconnect_hit: bool,
    disconnect_ready_point: tuple[int, int],
    disconnect_ready_hex: str,
    disconnect_login_point: tuple[int, int],
    disconnect_confirm_point: tuple[int, int],
    disconnect_confirm_hex: str,
    disconnect_name_rect: tuple[int, int, int, int],
    disconnect_pick_rect: tuple[int, int, int, int],
    disconnect_active: bool,
    disconnect_step: int,
    combo_idle_point: tuple[int, int],
    combo_idle_hex: str,
    combo_idle_hit: bool,
    combo_idle_pending: bool,
    right_hex: str,
    left_hex: str,
    crash_hex: str,
    quit_hex: str,
    quit_hint_hex: str,
    right_hit: bool,
    left_hit: bool,
    crash_hit: bool,
    signal_mode: str,
    bot_active: bool,
    pending: Optional[PendingAction],
    tuning: RuntimeTuning,
) -> np.ndarray:
    out = frame.copy()
    h, w = out.shape[:2]
    mx, my = mouse_rel

    if inside:
        cv2.drawMarker(out, (mx, my), (0, 255, 0), cv2.MARKER_CROSS, 18, 2)

    if bbox_start and bbox_end:
        x1, y1 = bbox_start
        x2, y2 = bbox_end
        cv2.rectangle(out, (x1, y1), (x2, y2), (0, 220, 255), 2)

    gx1, gy1, gx2, gy2 = game_rect
    cv2.rectangle(out, (gx1, gy1), (gx2, gy2), (255, 190, 80), 2)
    cv2.putText(out, "game area", (gx1 + 6, max(18, gy1 - 10)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 210, 120), 1, cv2.LINE_AA)

    rp_color = (0, 255, 255) if right_hit else (60, 60, 60)
    lp_color = (0, 255, 255) if left_hit else (60, 60, 60)
    cv2.circle(out, right_point, 7, rp_color, 2)
    cv2.circle(out, left_point, 7, lp_color, 2)
    cp_color = (255, 255, 255) if crash_hit else (100, 100, 100)
    cv2.circle(out, crash_point, 7, cp_color, 2)
    cv2.putText(out, "R check", (right_point[0] + 10, right_point[1] - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (235, 235, 235), 1, cv2.LINE_AA)
    cv2.putText(out, "L check", (left_point[0] + 10, left_point[1] - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (235, 235, 235), 1, cv2.LINE_AA)
    cv2.putText(out, "Crash check", (crash_point[0] + 10, crash_point[1] - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (235, 235, 235), 1, cv2.LINE_AA)

    for i, pt in enumerate(life_points):
        cv2.circle(out, pt, 6, (160, 160, 160), 2)
        cv2.putText(out, f"L{i+1}", (pt[0] + 8, pt[1] - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (230, 230, 230), 1, cv2.LINE_AA)

    sx1, sy1, sx2, sy2 = score_rect
    cv2.rectangle(out, (sx1, sy1), (sx2, sy2), (140, 220, 180), 1)
    cv2.putText(out, "score OCR", (sx1 + 4, max(18, sy1 - 8)), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (160, 240, 200), 1, cv2.LINE_AA)

    cv2.circle(out, close_point, 6, (80, 180, 255), 2)
    cv2.circle(out, quit_point, 6, (80, 255, 180), 2)
    cv2.circle(out, quit_hint_point, 6, (80, 255, 180), 2)
    cv2.circle(out, play_menu_point, 6, (255, 210, 120), 2)
    cv2.circle(out, resume_trigger_point, 6, (255, 200, 120), 2)
    cv2.circle(out, resume_wait_point, 6, (255, 200, 120), 2)
    mine_color = (160, 220, 120) if mine_room_hit else (80, 80, 80)
    cv2.circle(out, mine_room_point, 7, mine_color, 2)
    dc_color = (0, 140, 255) if disconnect_hit else (80, 80, 80)
    cv2.circle(out, disconnect_point, 7, dc_color, 2)
    cv2.circle(out, disconnect_ready_point, 6, (255, 255, 255), 2)
    cv2.circle(out, disconnect_login_point, 6, (255, 255, 255), 2)
    cv2.circle(out, disconnect_confirm_point, 6, (255, 255, 255), 2)
    nx1, ny1, nx2, ny2 = disconnect_name_rect
    px1, py1, px2, py2 = disconnect_pick_rect
    cv2.rectangle(out, (nx1, ny1), (nx2, ny2), (210, 210, 210), 1)
    cv2.rectangle(out, (px1, py1), (px2, py2), (210, 210, 210), 1)
    idle_color = (120, 255, 120) if combo_idle_hit else (80, 80, 80)
    cv2.circle(out, combo_idle_point, 7, idle_color, 2)
    cv2.putText(out, "close", (close_point[0] + 8, close_point[1] - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (230, 230, 230), 1, cv2.LINE_AA)
    cv2.putText(out, "quit chk A", (quit_point[0] + 8, quit_point[1] - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (230, 230, 230), 1, cv2.LINE_AA)
    cv2.putText(out, "quit chk B", (quit_hint_point[0] + 8, quit_hint_point[1] - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (230, 230, 230), 1, cv2.LINE_AA)
    cv2.putText(out, "play", (play_menu_point[0] + 8, play_menu_point[1] - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (230, 230, 230), 1, cv2.LINE_AA)
    cv2.putText(out, "resume trig", (resume_trigger_point[0] + 8, resume_trigger_point[1] - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (230, 230, 230), 1, cv2.LINE_AA)
    cv2.putText(out, "resume wait", (resume_wait_point[0] + 8, resume_wait_point[1] - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (230, 230, 230), 1, cv2.LINE_AA)
    cv2.putText(out, "mine room", (mine_room_point[0] + 10, mine_room_point[1] - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (235, 235, 235), 1, cv2.LINE_AA)
    cv2.putText(out, "disconnect", (disconnect_point[0] + 10, disconnect_point[1] - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (235, 235, 235), 1, cv2.LINE_AA)
    cv2.putText(out, "disc ready", (disconnect_ready_point[0] + 8, disconnect_ready_point[1] - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (230, 230, 230), 1, cv2.LINE_AA)
    cv2.putText(out, "disc login", (disconnect_login_point[0] + 8, disconnect_login_point[1] - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (230, 230, 230), 1, cv2.LINE_AA)
    cv2.putText(out, "disc confirm", (disconnect_confirm_point[0] + 8, disconnect_confirm_point[1] - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (230, 230, 230), 1, cv2.LINE_AA)
    cv2.putText(out, "disc name", (nx1 + 4, max(18, ny1 - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (230, 230, 230), 1, cv2.LINE_AA)
    cv2.putText(out, "disc pick", (px1 + 4, max(18, py1 - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (230, 230, 230), 1, cv2.LINE_AA)
    cv2.putText(out, "combo idle", (combo_idle_point[0] + 10, combo_idle_point[1] - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (235, 235, 235), 1, cv2.LINE_AA)

    action = "idle"
    if pending is not None:
        action = f"queued {pending.name}" if not pending.key_down else f"holding {pending.name}"

    life_text = " ".join([f"L{i+1}:{life_hexes[i]}" for i in range(len(life_hexes))])
    lines = [
        f"window: {w}x{h}",
        f"mouse: ({mx}, {my}) {'inside' if inside else 'outside'}",
        f"pixel: {color_hex if inside else 'n/a'}",
        f"bot: {'ACTIVE' if bot_active else 'STOPPED'} | action: {action} | mode: {signal_mode}",
        f"tune: delay={tuning.reaction_delay:.2f}s hold={tuning.hold_seconds:.2f}s turn_cd={tuning.cooldown_seconds:.2f}s dark<={tuning.dark_max} white>={tuning.crash_white_min} lifeTol={tuning.life_tolerance}",
        f"combo: int={tuning.combo_interval_seconds:.2f}s anim={tuning.combo_animation_seconds:.2f}s tap={tuning.combo_tap_ms:.0f}ms gap={tuning.combo_step_gap_ms:.0f}ms",
        f"lives: {lives_remaining}/3 | {life_text}",
        f"score OCR: {score_ocr}",
        f"right@{right_point}: {right_hex} {'TRIGGER' if right_hit else ''}",
        f"left@{left_point}: {left_hex} {'TRIGGER' if left_hit else ''}",
        f"crash@{crash_point}: {crash_hex} {'CRASH' if crash_hit else ''}",
        f"quit UI: {quit_dialog} | quit@{quit_point}:{quit_hex} | hint@{quit_hint_point}:{quit_hint_hex}",
        f"play@{play_menu_point}:{play_menu_hex} {'PLAY MENU' if play_menu_hit else ''} | resumeTrig@{resume_trigger_point}:{resume_trigger_hex} | wait@{resume_wait_point}:{resume_wait_hex}",
        f"resume sequence: {'ACTIVE' if resume_active else 'idle'} {'(waiting color)' if resume_active and not resume_wait_hit else ''}",
        f"mine room: {mine_room_hit} @ {mine_room_point}:{mine_room_hex} | mine flow={'ACTIVE' if mine_seq_active else 'idle'} | room recover={'ACTIVE' if room_nav_active else 'idle'}",
        f"disconnect: {'ACTIVE' if disconnect_active else 'idle'} step={disconnect_step if disconnect_active else '-'} | sig@{disconnect_point}:{disconnect_hex} {'HIT' if disconnect_hit else ''}",
        f"disc ready@{disconnect_ready_point}:{disconnect_ready_hex} | login@{disconnect_login_point} | confirm@{disconnect_confirm_point}:{disconnect_confirm_hex}",
        f"combo idle@{combo_idle_point}: {combo_idle_hex} {'IDLE' if combo_idle_hit else ''} {'PENDING' if combo_idle_pending else ''}",
        "keys: F1 start bot | F2 stop bot | q/esc quit | c screenshot | b/e bbox",
    ]

    panel_h = min(h, 20 + 30 * len(lines))
    panel = out.copy()
    cv2.rectangle(panel, (0, 0), (w, panel_h), (0, 0, 0), -1)
    cv2.addWeighted(panel, 0.58, out, 0.42, 0, out)

    y = 28
    for line in lines:
        cv2.putText(out, line, (12, y), cv2.FONT_HERSHEY_SIMPLEX, 0.64, (255, 255, 255), 2, cv2.LINE_AA)
        y += 29

    return out


def main() -> int:
    enable_dpi_awareness()

    parser = argparse.ArgumentParser(description="Capture a Chrome Club Penguin window and show relative mouse coordinates.")
    parser.add_argument("--title", default="Club Penguin", help="Substring to match in Chrome window title.")
    parser.add_argument("--width", type=int, default=1920, help="Target client width.")
    parser.add_argument("--height", type=int, default=1080, help="Target client height.")
    parser.add_argument("--warmup-seconds", type=float, default=0.3, help="Delay after focusing window.")
    parser.add_argument("--output-dir", default="captures", help="Directory for screenshots.")
    parser.add_argument("--tuning-ui", action="store_true", default=True, help="Show live dashboard UI for runtime tuning and stats.")
    parser.add_argument("--no-tuning-ui", action="store_false", dest="tuning_ui", help="Disable dashboard UI.")
    parser.add_argument("--debug-view-on-start", action="store_true", default=False, help="Open debug capture window on launch.")
    parser.add_argument("--debug-fps", type=float, default=24.0, help="Max FPS for debug capture rendering.")
    parser.add_argument("--game-rect", type=parse_rect, default=(280, 175, 1630, 1020), help="Game region in window coords: x1,y1,x2,y2.")
    parser.add_argument("--right-point", type=parse_point, default=(670, 542), help="Check point that triggers RIGHT: x,y.")
    parser.add_argument("--left-point", type=parse_point, default=(1262, 556), help="Check point that triggers LEFT: x,y.")
    parser.add_argument("--crash-point", type=parse_point, default=(954, 436), help="Crash check point; white pixel means press SPACE: x,y.")
    parser.add_argument("--life1-point", type=parse_point, default=(515, 262), help="Life pixel 1 point: x,y.")
    parser.add_argument("--life2-point", type=parse_point, default=(433, 261), help="Life pixel 2 point: x,y.")
    parser.add_argument("--life3-point", type=parse_point, default=(358, 267), help="Life pixel 3 point: x,y.")
    parser.add_argument("--life-gray", type=parse_hex_rgb, default=parse_hex_rgb("#999999"), help="Expected life color (hex, e.g. #999999).")
    parser.add_argument("--life-tolerance", type=int, default=24, help="Per-channel tolerance for life gray color.")
    parser.add_argument("--score-rect", type=parse_rect, default=(1317, 251, 1570, 332), help="Score OCR region: x1,y1,x2,y2.")
    parser.add_argument("--coins-rect", type=parse_rect, default=(916, 386, 1210, 432), help="Coins OCR region at game-over: x1,y1,x2,y2.")
    parser.add_argument("--ocr-interval", type=float, default=0.25, help="Seconds between OCR updates.")
    parser.add_argument("--live-score-ocr", action="store_true", default=False, help="Enable live score OCR during gameplay (costs FPS).")
    parser.add_argument("--no-live-score-ocr", action="store_false", dest="live_score_ocr", help="Disable live score OCR during gameplay.")
    parser.add_argument("--stats-log", default="game_stats.csv", help="CSV file path for per-run game stats.")
    parser.add_argument("--close-point", type=parse_point, default=(1596, 215), help="Top-right gray close button point: x,y.")
    parser.add_argument("--quit-point", type=parse_point, default=(1230, 295), help="Quit button marker point: x,y.")
    parser.add_argument("--quit-hint-point", type=parse_point, default=(1111, 425), help="Quit dialog secondary marker point: x,y.")
    parser.add_argument("--quit-color", type=parse_hex_rgb, default=parse_hex_rgb("#006999"), help="Expected quit button color.")
    parser.add_argument("--quit-hint-color", type=parse_hex_rgb, default=parse_hex_rgb("#0280CD"), help="Expected quit hint color.")
    parser.add_argument("--quit-tolerance", type=int, default=24, help="Per-channel tolerance for quit dialog colors.")
    parser.add_argument("--play-menu-point", type=parse_point, default=(1380, 852), help="Play menu detection/click point: x,y.")
    parser.add_argument("--play-menu-color", type=parse_hex_rgb, default=parse_hex_rgb("#563718"), help="Play menu color at play point.")
    parser.add_argument("--play-menu-tolerance", type=int, default=24, help="Tolerance for play menu color detection.")
    parser.add_argument("--resume-trigger-point", type=parse_point, default=(952, 514), help="Resume sequence trigger color point: x,y.")
    parser.add_argument("--resume-trigger-color", type=parse_hex_rgb, default=parse_hex_rgb("#0280CD"), help="Resume trigger color.")
    parser.add_argument("--resume-trigger-tolerance", type=int, default=24, help="Tolerance for resume trigger color.")
    parser.add_argument("--resume-wait-point", type=parse_point, default=(811, 436), help="Resume sequence wait color point: x,y.")
    parser.add_argument("--resume-wait-color", type=parse_hex_rgb, default=parse_hex_rgb("#0280CD"), help="Resume wait color.")
    parser.add_argument("--resume-wait-tolerance", type=int, default=24, help="Tolerance for resume wait color.")
    parser.add_argument("--resume-click1", type=parse_point, default=(1230, 292), help="Resume sequence click 1.")
    parser.add_argument("--resume-click2", type=parse_point, default=(1430, 461), help="Resume sequence click 2.")
    parser.add_argument("--resume-click3", type=parse_point, default=(864, 569), help="Resume sequence click 3.")
    parser.add_argument("--resume-click4", type=parse_point, default=(1394, 855), help="Resume sequence click 4.")
    parser.add_argument("--resume-step-gap-seconds", type=float, default=1.0, help="Gap between resume-sequence clicks.")
    parser.add_argument("--resume-step2-wait-seconds", type=float, default=4.0, help="Wait after resume click 2 before click 3.")
    parser.add_argument("--mine-room-point", type=parse_point, default=(815, 224), help="Mine-room detection point: x,y.")
    parser.add_argument("--mine-room-color", type=parse_hex_rgb, default=parse_hex_rgb("#AF9A49"), help="Mine-room color at detection point.")
    parser.add_argument("--mine-room-tolerance", type=int, default=24, help="Tolerance for mine-room color detection.")
    parser.add_argument("--mine-room-entry-click", type=parse_point, default=(1450, 461), help="Mine-room click to walk toward game.")
    parser.add_argument("--mine-room-walk-seconds", type=float, default=4.0, help="Wait after mine-room entry click.")
    parser.add_argument("--mine-room-yes-click", type=parse_point, default=(864, 569), help="Mine-room confirmation/yes click.")
    parser.add_argument("--unknown-room-timeout-seconds", type=float, default=0.0, help="If not in gameplay and not in mine/play menu, run room recovery path after this delay.")
    parser.add_argument("--unknown-click1", type=parse_point, default=(361, 955), help="Unknown-room recovery click 1.")
    parser.add_argument("--unknown-click2", type=parse_point, default=(1357, 601), help="Unknown-room recovery click 2.")
    parser.add_argument("--unknown-click3", type=parse_point, default=(992, 236), help="Unknown-room recovery click 3 (returns to mine room).")
    parser.add_argument("--unknown-click-gap-seconds", type=float, default=3.0, help="Gap between unknown-room recovery clicks.")
    parser.add_argument("--disconnect-recovery", action="store_true", default=True, help="Enable automatic disconnect-recovery flow.")
    parser.add_argument("--no-disconnect-recovery", action="store_false", dest="disconnect_recovery", help="Disable automatic disconnect-recovery flow.")
    parser.add_argument("--disconnect-point", type=parse_point, default=(949, 473), help="Disconnect signal point (orange): x,y.")
    parser.add_argument("--disconnect-color", type=parse_hex_rgb, default=parse_hex_rgb("#FF6600"), help="Disconnect signal color.")
    parser.add_argument("--disconnect-tolerance", type=int, default=24, help="Tolerance for disconnect signal color.")
    parser.add_argument("--disconnect-open-point", type=parse_point, default=(93, 61), help="Disconnect recovery first click (refresh/open) point.")
    parser.add_argument("--disconnect-open-wait-seconds", type=float, default=5.0, help="Wait after first disconnect click before follow-up clicks.")
    parser.add_argument("--disconnect-ready-point", type=parse_point, default=(1177, 938), help="Disconnect recovery click after refresh.")
    parser.add_argument("--disconnect-name-rect", type=parse_rect, default=(786, 716, 1132, 790), help="Find any white pixel in this area and click it.")
    parser.add_argument("--disconnect-name-fallback-point", type=parse_point, default=(958, 730), help="Disconnect recovery click after ready click.")
    parser.add_argument("--disconnect-login-point", type=parse_point, default=(1101, 593), help="Disconnect recovery login click point.")
    parser.add_argument("--disconnect-enter-point", type=parse_point, default=(1113, 608), help="Disconnect recovery click after login.")
    parser.add_argument("--disconnect-confirm-point", type=parse_point, default=(1021, 747), help="Disconnect recovery final click before wait.")
    parser.add_argument("--disconnect-pick-rect", type=parse_rect, default=(310, 910, 420, 997), help="Wait for any white pixel in this area, then click it.")
    parser.add_argument("--disconnect-next-point", type=parse_point, default=(1344, 606), help="Disconnect recovery click point before room entry.")
    parser.add_argument("--disconnect-post-next-wait-seconds", type=float, default=5.0, help="Wait after disconnect confirm click before room click.")
    parser.add_argument("--disconnect-room-point", type=parse_point, default=(981, 576), help="Disconnect recovery room click point.")
    parser.add_argument("--disconnect-start-point", type=parse_point, default=(1467, 458), help="Disconnect recovery start-game click point.")
    parser.add_argument("--disconnect-white-min", type=int, default=245, help="White threshold for disconnect-recovery waits/scans.")
    parser.add_argument("--disconnect-wait-timeout-seconds", type=float, default=25.0, help="Timeout for disconnect white waits before fallback clicks.")
    parser.add_argument("--ocr-after-play-only", action="store_true", default=True, help="Run OCR only after play button click is performed.")
    parser.add_argument("--no-ocr-after-play-only", action="store_false", dest="ocr_after_play_only", help="Allow OCR without play-menu gating.")
    parser.add_argument("--auto-close-quit", action="store_true", default=True, help="Enable automatic close+resume click sequence.")
    parser.add_argument("--no-auto-close-quit", action="store_false", dest="auto_close_quit", help="Disable automatic close+resume click sequence.")
    parser.add_argument("--ui-click-cooldown", type=float, default=1.0, help="Cooldown between automated UI clicks.")
    parser.add_argument("--reaction-delay", type=float, default=0.5, help="Delay after detection before key press.")
    parser.add_argument("--hold-seconds", type=float, default=1.584, help="How long to hold LEFT/RIGHT key.")
    parser.add_argument("--cooldown-seconds", type=float, default=0.15, help="Delay after releasing a key before new detection.")
    parser.add_argument("--combo-enabled", action="store_true", default=True, help="Enable alternating gameplay combos during runs.")
    parser.add_argument("--no-combo-enabled", action="store_false", dest="combo_enabled", help="Disable automatic combo alternation.")
    parser.add_argument("--combo-interval-seconds", type=float, default=1.269, help="Time between combo starts (timer mode).")
    parser.add_argument("--combo-animation-seconds", type=float, default=0.5, help="Animation lock after each combo tap.")
    parser.add_argument("--combo-tap-ms", type=float, default=2.0, help="How long combo keys are held down.")
    parser.add_argument("--combo-step-gap-ms", type=float, default=7.0, help="Gap between taps inside a combo sequence.")
    parser.add_argument("--combo-use-idle-trigger", action="store_true", default=True, help="Start combos when idle wheel color is seen.")
    parser.add_argument("--no-combo-use-idle-trigger", action="store_false", dest="combo_use_idle_trigger", help="Use timer-only combo scheduling.")
    parser.add_argument("--combo-idle-point", type=parse_point, default=(1040, 953), help="Idle-wheel check point for combo timing: x,y.")
    parser.add_argument("--combo-idle-color", type=parse_hex_rgb, default=parse_hex_rgb("#848000"), help="Idle-wheel color used to trigger combos.")
    parser.add_argument("--combo-idle-tolerance", type=int, default=26, help="Tolerance for combo idle color detection.")
    parser.add_argument("--combo-idle-buffer-ms", type=float, default=10.0, help="Delay after idle trigger before combo is allowed.")
    parser.add_argument("--signal-mode", choices=("auto", "yellow", "dark"), default="dark", help="Turn signal detection mode.")
    parser.add_argument("--dark-max", type=int, default=8, help="Dark/black trigger threshold (max channel <= value).")
    parser.add_argument("--space-tap-ms", type=float, default=70.0, help="How long to hold SPACE for crash recovery.")
    parser.add_argument("--space-cooldown-seconds", type=float, default=1.0, help="Minimum delay between automatic SPACE presses.")
    parser.add_argument("--crash-white-min", type=int, default=245, help="Crash white threshold (min channel >= value).")
    parser.add_argument("--yellow-hue-min", type=int, default=15, help="Yellow HSV hue lower bound (OpenCV 0-179).")
    parser.add_argument("--yellow-hue-max", type=int, default=45, help="Yellow HSV hue upper bound (OpenCV 0-179).")
    parser.add_argument("--yellow-sat-min", type=int, default=110, help="Yellow HSV saturation threshold.")
    parser.add_argument("--yellow-val-min", type=int, default=90, help="Yellow HSV value threshold.")
    args = parser.parse_args()

    hwnd = find_chrome_window(args.title)
    if hwnd is None:
        print(f"No Chrome window found with title containing: '{args.title}'", file=sys.stderr)
        titles = list_chrome_titles()
        if titles:
            print("Visible Chrome window titles:", file=sys.stderr)
            for t in titles:
                print(f"- {t}", file=sys.stderr)
        return 1

    focus_window(hwnd)
    time.sleep(args.warmup_seconds)

    resize_window_client(hwnd, args.width, args.height)
    focus_window(hwnd)
    time.sleep(0.1)
    send_ctrl_zero()

    final_client = get_client_rect_on_screen(hwnd)
    print(f"Client size after resize: {final_client.width}x{final_client.height}")
    print("Bot controls: F1 start steering | F2 stop steering")
    print(
        f"Signals: mode={args.signal_mode}, right={args.right_point}, left={args.left_point}, "
        f"crash={args.crash_point}"
    )
    print(
        f"Lives: {args.life1_point}, {args.life2_point}, {args.life3_point} expect ~#{args.life_gray[0]:02X}{args.life_gray[1]:02X}{args.life_gray[2]:02X}"
    )
    print(
        f"Score OCR rect: {args.score_rect} | Coins OCR rect: {args.coins_rect} | close={args.close_point} | quit check={args.quit_point}/{args.quit_hint_point}"
    )
    if args.tuning_ui:
        print("Tuning UI enabled: dashboard window with controls + analytics.")
    print(
        f"Play menu point={args.play_menu_point} trigger={args.resume_trigger_point} "
        f"wait={args.resume_wait_point}"
    )
    print(
        f"Disconnect recovery: signal={args.disconnect_point} color=#{args.disconnect_color[0]:02X}{args.disconnect_color[1]:02X}{args.disconnect_color[2]:02X} "
        f"ready={args.disconnect_ready_point}"
    )
    print(
        f"Mine room detect: point={args.mine_room_point} color=#{args.mine_room_color[0]:02X}{args.mine_room_color[1]:02X}{args.mine_room_color[2]:02X} "
        f"entry={args.mine_room_entry_click} yes={args.mine_room_yes_click}"
    )
    print(
        f"Unknown room recovery: timeout={args.unknown_room_timeout_seconds:.1f}s "
        f"path={args.unknown_click1}->{args.unknown_click2}->{args.unknown_click3}"
    )
    print(
        f"Combo idle trigger: {'ON' if args.combo_use_idle_trigger else 'OFF'} "
        f"point={args.combo_idle_point} color=#{args.combo_idle_color[0]:02X}{args.combo_idle_color[1]:02X}{args.combo_idle_color[2]:02X} "
        f"buffer={args.combo_idle_buffer_ms:.0f}ms"
    )
    print(f"Game stats CSV: {args.stats_log}")

    os.makedirs(args.output_dir, exist_ok=True)
    stats_summary = load_stats_summary(args.stats_log)

    bbox_start: Optional[tuple[int, int]] = None
    bbox_end: Optional[tuple[int, int]] = None
    pending_action: Optional[PendingAction] = None
    bot_active = False
    cooldown_until = 0.0
    action_block_until = 0.0
    next_space_at = 0.0
    next_ui_click_at = 0.0
    resume_step = -1
    resume_next_at = 0.0
    resume_wait_deadline = 0.0
    mine_seq_step = -1
    mine_seq_next_at = 0.0
    room_nav_step = -1
    room_nav_next_at = 0.0
    last_known_room_state_at = time.monotonic()
    disconnect_step = -1
    disconnect_next_at = 0.0
    disconnect_wait_started_at = 0.0
    combo_index = 0
    next_combo_at = 0.0
    combo_busy_until = 0.0
    combo_tap_queue: list[tuple[float, int, str]] = []
    queued_turn: Optional[str] = None
    queued_turn_at = 0.0
    queued_turn_wait_idle = False
    last_turn_signal: Optional[str] = None
    prev_gameplay_active = False
    turn_signals_armed = False
    last_score_at = 0.0
    score_text = "n/a"
    ocr_ready = False
    ocr_active = not args.ocr_after_play_only
    prev_right_hit = False
    prev_left_hit = False
    prev_combo_idle_hit = False
    combo_idle_pending = False
    combo_idle_ready_at = 0.0
    prev_crash_hit = False
    prev_life_present: Optional[list[bool]] = None
    run_id = int(stats_summary["max_run_id"])
    run_active = False
    run_started_wall = ""
    run_started_monotonic = 0.0
    run_score_max: Optional[int] = None
    run_score_last_value: Optional[int] = None
    run_score_last_update_at = 0.0
    run_turns_left = 0
    run_turns_right = 0
    run_crashes_total = 0
    run_crashes_white = 0
    run_crashes_life = 0
    run_combo_a = 0
    run_combo_b = 0
    logged_runs = int(stats_summary["logged_runs"])
    high_score: Optional[int] = _parse_int(stats_summary["high_score"])
    last_logged_score: Optional[int] = _parse_int(stats_summary["last_score"])
    last_logged_coins: Optional[int] = _parse_int(stats_summary["last_coins"])
    coins_sum = int(stats_summary["coins_sum"])
    coins_count = int(stats_summary["coins_count"])
    crashes_sum = int(stats_summary.get("crashes_sum", 0))
    crashes_count = int(stats_summary.get("crashes_count", 0))
    coins_history: list[int] = list(stats_summary["coins_history"]) if isinstance(stats_summary["coins_history"], list) else []
    score_history: list[int] = list(stats_summary["score_history"]) if isinstance(stats_summary.get("score_history"), list) else []
    crash_history: list[int] = list(stats_summary["crash_history"]) if isinstance(stats_summary.get("crash_history"), list) else []
    last_run_crashes_total = int(stats_summary["last_crashes_total"])
    last_run_turns_left = int(stats_summary["last_turns_left"])
    last_run_turns_right = int(stats_summary["last_turns_right"])
    last_run_combo_a = int(stats_summary["last_combo_a"])
    last_run_combo_b = int(stats_summary["last_combo_b"])
    session_coins_total = 0
    session_logged_runs = 0

    f1_was_down = False
    f2_was_down = False

    life_points = [args.life1_point, args.life2_point, args.life3_point]
    current_tuning = RuntimeTuning(
        reaction_delay=args.reaction_delay,
        hold_seconds=args.hold_seconds,
        cooldown_seconds=args.cooldown_seconds,
        signal_mode=args.signal_mode,
        dark_max=args.dark_max,
        crash_white_min=args.crash_white_min,
        life_tolerance=args.life_tolerance,
        space_tap_ms=args.space_tap_ms,
        space_cooldown_seconds=args.space_cooldown_seconds,
        combo_interval_seconds=args.combo_interval_seconds,
        combo_animation_seconds=args.combo_animation_seconds,
        combo_tap_ms=args.combo_tap_ms,
        combo_step_gap_ms=args.combo_step_gap_ms,
    )

    if pytesseract is None:
        print("OCR disabled: pytesseract module not installed (pip install pytesseract).")
    else:
        candidates = [
            os.environ.get("TESSERACT_CMD", ""),
            r"C:\Program Files\Tesseract-OCR\tesseract.exe",
            r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        ]
        for cmd in candidates:
            if cmd and os.path.isfile(cmd):
                pytesseract.pytesseract.tesseract_cmd = cmd
                break
        try:
            _ = pytesseract.get_tesseract_version()
            ocr_ready = True
        except Exception:
            print("OCR disabled: Tesseract engine not found. Install Tesseract OCR and add it to PATH.")

    x1, y1, x2, y2 = args.game_rect
    if not (0 <= x1 < x2 <= final_client.width and 0 <= y1 < y2 <= final_client.height):
        print(f"Warning: game_rect {args.game_rect} is outside client bounds {final_client.width}x{final_client.height}.")
    for label, pt in (
        ("right_point", args.right_point),
        ("left_point", args.left_point),
        ("crash_point", args.crash_point),
        ("life1_point", args.life1_point),
        ("life2_point", args.life2_point),
        ("life3_point", args.life3_point),
        ("close_point", args.close_point),
        ("quit_point", args.quit_point),
        ("quit_hint_point", args.quit_hint_point),
        ("play_menu_point", args.play_menu_point),
        ("resume_trigger_point", args.resume_trigger_point),
        ("resume_wait_point", args.resume_wait_point),
        ("resume_click1", args.resume_click1),
        ("resume_click2", args.resume_click2),
        ("resume_click3", args.resume_click3),
        ("resume_click4", args.resume_click4),
        ("mine_room_point", args.mine_room_point),
        ("mine_room_entry_click", args.mine_room_entry_click),
        ("mine_room_yes_click", args.mine_room_yes_click),
        ("unknown_click1", args.unknown_click1),
        ("unknown_click2", args.unknown_click2),
        ("unknown_click3", args.unknown_click3),
        ("disconnect_point", args.disconnect_point),
        ("disconnect_ready_point", args.disconnect_ready_point),
        ("disconnect_open_point", args.disconnect_open_point),
        ("disconnect_name_fallback_point", args.disconnect_name_fallback_point),
        ("disconnect_login_point", args.disconnect_login_point),
        ("disconnect_enter_point", args.disconnect_enter_point),
        ("disconnect_confirm_point", args.disconnect_confirm_point),
        ("disconnect_next_point", args.disconnect_next_point),
        ("disconnect_room_point", args.disconnect_room_point),
        ("disconnect_start_point", args.disconnect_start_point),
        ("combo_idle_point", args.combo_idle_point),
    ):
        px, py = pt
        if not (0 <= px < final_client.width and 0 <= py < final_client.height):
            print(f"Warning: {label} {pt} is outside client bounds {final_client.width}x{final_client.height}.")
    for label, pt in (
        ("right_point", args.right_point),
        ("left_point", args.left_point),
        ("crash_point", args.crash_point),
        ("life1_point", args.life1_point),
        ("life2_point", args.life2_point),
        ("life3_point", args.life3_point),
        ("close_point", args.close_point),
        ("quit_point", args.quit_point),
        ("quit_hint_point", args.quit_hint_point),
        ("play_menu_point", args.play_menu_point),
        ("resume_trigger_point", args.resume_trigger_point),
        ("resume_wait_point", args.resume_wait_point),
        ("resume_click1", args.resume_click1),
        ("resume_click2", args.resume_click2),
        ("resume_click3", args.resume_click3),
        ("resume_click4", args.resume_click4),
        ("mine_room_point", args.mine_room_point),
        ("disconnect_point", args.disconnect_point),
        ("disconnect_ready_point", args.disconnect_ready_point),
        ("disconnect_login_point", args.disconnect_login_point),
        ("combo_idle_point", args.combo_idle_point),
    ):
        if not point_in_rect(pt, args.game_rect):
            print(f"Warning: {label} {pt} is outside game_rect {args.game_rect}.")
    sx1, sy1, sx2, sy2 = args.score_rect
    if not (0 <= sx1 < sx2 <= final_client.width and 0 <= sy1 < sy2 <= final_client.height):
        print(f"Warning: score_rect {args.score_rect} is outside client bounds {final_client.width}x{final_client.height}.")
    cx1, cy1, cx2, cy2 = args.coins_rect
    if not (0 <= cx1 < cx2 <= final_client.width and 0 <= cy1 < cy2 <= final_client.height):
        print(f"Warning: coins_rect {args.coins_rect} is outside client bounds {final_client.width}x{final_client.height}.")
    for label, rc in (
        ("disconnect_name_rect", args.disconnect_name_rect),
        ("disconnect_pick_rect", args.disconnect_pick_rect),
    ):
        rx1, ry1, rx2, ry2 = rc
        if not (0 <= rx1 < rx2 <= final_client.width and 0 <= ry1 < ry2 <= final_client.height):
            print(f"Warning: {label} {rc} is outside client bounds {final_client.width}x{final_client.height}.")

    def finalize_run(reason: str, frame: np.ndarray, now_mono: float) -> None:
        nonlocal run_active
        nonlocal run_started_wall
        nonlocal run_started_monotonic
        nonlocal run_score_max
        nonlocal run_score_last_value
        nonlocal run_score_last_update_at
        nonlocal run_turns_left
        nonlocal run_turns_right
        nonlocal run_crashes_total
        nonlocal run_crashes_white
        nonlocal run_crashes_life
        nonlocal run_combo_a
        nonlocal run_combo_b
        nonlocal score_text
        nonlocal logged_runs
        nonlocal high_score
        nonlocal last_logged_score
        nonlocal last_logged_coins
        nonlocal coins_sum
        nonlocal coins_count
        nonlocal crashes_sum
        nonlocal crashes_count
        nonlocal coins_history
        nonlocal score_history
        nonlocal crash_history
        nonlocal last_run_crashes_total
        nonlocal last_run_turns_left
        nonlocal last_run_turns_right
        nonlocal last_run_combo_a
        nonlocal last_run_combo_b
        nonlocal session_coins_total
        nonlocal session_logged_runs

        if not run_active:
            return

        score_final = run_score_max
        if score_final is None and ocr_ready:
            score_final = parse_numeric_ocr(frame, args.score_rect, max_digits=6)
        coins_final = parse_numeric_ocr(frame, args.coins_rect) if (ocr_ready and reason == "game_over") else None
        if score_final is None:
            digits = re.sub(r"\D+", "", score_text or "")
            if digits:
                try:
                    score_final = int(digits)
                except ValueError:
                    score_final = None

        duration_s = max(0.0, now_mono - run_started_monotonic) if run_started_monotonic > 0 else 0.0
        row = {
            "timestamp": dt.datetime.now().isoformat(timespec="seconds"),
            "run_id": run_id,
            "end_reason": reason,
            "duration_s": f"{duration_s:.3f}",
            "score": score_final if score_final is not None else "",
            "coins": coins_final if coins_final is not None else "",
            "crashes_total": run_crashes_total,
            "crashes_white": run_crashes_white,
            "crashes_life": run_crashes_life,
            "turns_total": run_turns_left + run_turns_right,
            "turns_left": run_turns_left,
            "turns_right": run_turns_right,
            "combo_a": run_combo_a,
            "combo_b": run_combo_b,
        }

        try:
            append_game_stats_csv(args.stats_log, row)
            print(
                f"Run {run_id} logged ({reason}): score={row['score'] or 'n/a'} "
                f"coins={row['coins'] or 'n/a'} crashes={run_crashes_total} "
                f"turns={run_turns_left + run_turns_right}"
            )
        except Exception as exc:
            print(f"Failed to append stats log {args.stats_log}: {exc}")

        logged_runs += 1
        session_logged_runs += 1
        crashes_sum += run_crashes_total
        crashes_count += 1
        if score_final is not None:
            last_logged_score = score_final
            high_score = score_final if high_score is None else max(high_score, score_final)
            score_history.append(score_final)
            if len(score_history) > 120:
                score_history = score_history[-120:]
        if coins_final is not None:
            last_logged_coins = coins_final
            coins_sum += coins_final
            coins_count += 1
            session_coins_total += coins_final
            coins_history.append(coins_final)
            if len(coins_history) > 120:
                coins_history = coins_history[-120:]
        crash_history.append(run_crashes_total)
        if len(crash_history) > 120:
            crash_history = crash_history[-120:]
        last_run_crashes_total = run_crashes_total
        last_run_turns_left = run_turns_left
        last_run_turns_right = run_turns_right
        last_run_combo_a = run_combo_a
        last_run_combo_b = run_combo_b

        run_active = False
        run_started_wall = ""
        run_started_monotonic = 0.0
        run_score_max = None
        run_score_last_value = None
        run_score_last_update_at = 0.0
        run_turns_left = 0
        run_turns_right = 0
        run_crashes_total = 0
        run_crashes_white = 0
        run_crashes_life = 0
        run_combo_a = 0
        run_combo_b = 0

    window_name = "Club Penguin Capture"
    tuning_window = "Bot Tuning"
    dashboard: Optional[DashboardUI] = None
    legacy_tuning_ui = False
    if args.tuning_ui:
        try:
            dashboard = DashboardUI(current_tuning)
        except Exception as exc:
            print(f"Dashboard unavailable ({exc}); falling back to legacy sliders.")
            legacy_tuning_ui = True
            init_tuning_ui(tuning_window, current_tuning)
    debug_view_enabled = bool(args.debug_view_on_start or (not args.tuning_ui) or legacy_tuning_ui)
    debug_window_open = False
    debug_frame_interval = 1.0 / max(1.0, float(args.debug_fps))
    last_overlay: Optional[np.ndarray] = None
    next_debug_frame_at = 0.0

    def set_debug_view(enabled: bool) -> None:
        nonlocal debug_view_enabled
        nonlocal debug_window_open
        nonlocal last_overlay
        nonlocal next_debug_frame_at
        debug_view_enabled = bool(enabled)
        if debug_view_enabled and not debug_window_open:
            cv2.namedWindow(window_name, cv2.WINDOW_NORMAL)
            cv2.resizeWindow(window_name, min(args.width, 1400), min(args.height, 900))
            debug_window_open = True
            last_overlay = None
            next_debug_frame_at = 0.0
        elif (not debug_view_enabled) and debug_window_open:
            try:
                cv2.destroyWindow(window_name)
            except Exception:
                pass
            debug_window_open = False

    set_debug_view(debug_view_enabled)
    original_stdout = sys.stdout
    stdout_tee: Optional[StdoutTee] = None
    if dashboard is not None:
        stdout_tee = StdoutTee(
            original_stdout,
            lambda line: dashboard.append_event(line) if dashboard is not None else None,
        )
        sys.stdout = stdout_tee
        dashboard.append_event("Dashboard initialized.")

    with mss.mss() as sct:
        try:
            while True:
                if not win32gui.IsWindow(hwnd):
                    print("Target window was closed.")
                    break

                rect = get_client_rect_on_screen(hwnd)
                if rect.width <= 0 or rect.height <= 0:
                    time.sleep(0.05)
                    continue

                shot = sct.grab({"left": rect.left, "top": rect.top, "width": rect.width, "height": rect.height})
                frame = np.asarray(shot, dtype=np.uint8)[:, :, :3]
                now = time.monotonic()
                dashboard_actions: dict[str, object] = {"start": False, "stop": False, "toggle_debug": None}
                if args.tuning_ui:
                    if dashboard is not None:
                        if dashboard.pump():
                            current_tuning = dashboard.get_runtime_tuning(current_tuning)
                            dashboard_actions = dashboard.consume_actions()
                        else:
                            dashboard = None
                            print("Dashboard window closed.")
                    elif legacy_tuning_ui:
                        current_tuning = read_tuning_ui(tuning_window, current_tuning)
                toggle_debug = dashboard_actions.get("toggle_debug")
                if isinstance(toggle_debug, bool):
                    set_debug_view(toggle_debug)

                signal_mode = current_tuning.signal_mode
                dark_max = current_tuning.dark_max
                crash_white_min = current_tuning.crash_white_min
                life_tolerance = current_tuning.life_tolerance
                reaction_delay = current_tuning.reaction_delay
                hold_seconds = current_tuning.hold_seconds
                turn_cooldown_seconds = current_tuning.cooldown_seconds
                space_tap_ms = current_tuning.space_tap_ms
                space_cooldown_seconds = current_tuning.space_cooldown_seconds
                combo_interval_seconds = current_tuning.combo_interval_seconds
                combo_animation_seconds = current_tuning.combo_animation_seconds
                combo_tap_ms = current_tuning.combo_tap_ms
                combo_step_gap_s = current_tuning.combo_step_gap_ms / 1000.0

                right_bgr = sample_bgr(frame, args.right_point)
                left_bgr = sample_bgr(frame, args.left_point)
                crash_bgr = sample_bgr(frame, args.crash_point)
                life_bgrs = [sample_bgr(frame, p) for p in life_points]
                quit_bgr = sample_bgr(frame, args.quit_point)
                quit_hint_bgr = sample_bgr(frame, args.quit_hint_point)
                play_menu_bgr = sample_bgr(frame, args.play_menu_point)
                resume_trigger_bgr = sample_bgr(frame, args.resume_trigger_point)
                resume_wait_bgr = sample_bgr(frame, args.resume_wait_point)
                mine_room_bgr = sample_bgr(frame, args.mine_room_point)
                disconnect_bgr = sample_bgr(frame, args.disconnect_point)
                disconnect_ready_bgr = sample_bgr(frame, args.disconnect_ready_point)
                disconnect_confirm_bgr = sample_bgr(frame, args.disconnect_confirm_point)
                combo_idle_bgr = sample_bgr(frame, args.combo_idle_point)
                disconnect_name_white_point = find_white_in_rect(frame, args.disconnect_name_rect, args.disconnect_white_min)
                disconnect_pick_white_point = find_white_in_rect(frame, args.disconnect_pick_rect, args.disconnect_white_min)

                play_menu_hit = point_in_rect(args.play_menu_point, args.game_rect) and is_color_close(
                    play_menu_bgr, args.play_menu_color, args.play_menu_tolerance
                )
                resume_trigger_hit = point_in_rect(args.resume_trigger_point, args.game_rect) and is_color_close(
                    resume_trigger_bgr, args.resume_trigger_color, args.resume_trigger_tolerance
                )
                resume_wait_hit = point_in_rect(args.resume_wait_point, args.game_rect) and is_color_close(
                    resume_wait_bgr, args.resume_wait_color, args.resume_wait_tolerance
                )
                mine_room_hit = point_in_rect(args.mine_room_point, args.game_rect) and is_color_close(
                    mine_room_bgr, args.mine_room_color, args.mine_room_tolerance
                )
                disconnect_hit = is_color_close(disconnect_bgr, args.disconnect_color, args.disconnect_tolerance)
                disconnect_ready_hit = is_white_pixel(disconnect_ready_bgr, args.disconnect_white_min)
                disconnect_confirm_hit = is_white_pixel(disconnect_confirm_bgr, args.disconnect_white_min)
                combo_idle_hit = point_in_rect(args.combo_idle_point, args.game_rect) and is_color_close(
                    combo_idle_bgr, args.combo_idle_color, args.combo_idle_tolerance
                )
                pre_gameplay_active = (
                    bot_active
                    and ocr_active
                    and resume_step == -1
                    and disconnect_step == -1
                    and mine_seq_step == -1
                    and room_nav_step == -1
                    and not play_menu_hit
                )
                if (
                    pre_gameplay_active
                    or play_menu_hit
                    or mine_room_hit
                    or resume_trigger_hit
                    or resume_step != -1
                    or disconnect_step != -1
                    or mine_seq_step != -1
                    or room_nav_step != -1
                ):
                    last_known_room_state_at = now

                if args.live_score_ocr and ocr_ready and ocr_active and now - last_score_at >= max(0.05, args.ocr_interval):
                    try:
                        parsed = parse_score_ocr(frame, args.score_rect, max_digits=6)
                        if parsed is not None:
                            try:
                                score_num = int(parsed)
                            except ValueError:
                                score_num = None
                            if score_num is not None:
                                if run_active:
                                    run_age = max(0.0, now - run_started_monotonic) if run_started_monotonic > 0 else 0.0
                                    accept_score = False
                                    if run_score_last_value is None:
                                        # First score sample in a run: reject implausibly huge spikes near start.
                                        max_reasonable_first = int(3000.0 + (7000.0 * run_age))
                                        accept_score = score_num <= max_reasonable_first
                                    else:
                                        elapsed = max(0.05, now - run_score_last_update_at)
                                        max_jump = int(max(800.0, 4800.0 * elapsed))
                                        accept_score = score_num >= run_score_last_value and (score_num - run_score_last_value) <= max_jump
                                    if accept_score:
                                        run_score_last_value = score_num
                                        run_score_last_update_at = now
                                        if run_score_max is None:
                                            run_score_max = score_num
                                        else:
                                            run_score_max = max(run_score_max, score_num)
                                        score_text = str(run_score_max if run_score_max is not None else score_num)
                                else:
                                    score_text = str(score_num)
                    except Exception:
                        # Keep bot running if OCR fails transiently.
                        pass
                    last_score_at = now

                right_yellow = point_in_rect(args.right_point, args.game_rect) and is_yellow_pixel(
                    right_bgr,
                    args.yellow_hue_min,
                    args.yellow_hue_max,
                    args.yellow_sat_min,
                    args.yellow_val_min,
                )
                left_yellow = point_in_rect(args.left_point, args.game_rect) and is_yellow_pixel(
                    left_bgr,
                    args.yellow_hue_min,
                    args.yellow_hue_max,
                    args.yellow_sat_min,
                    args.yellow_val_min,
                )
                right_dark = point_in_rect(args.right_point, args.game_rect) and is_dark_pixel(right_bgr, dark_max)
                left_dark = point_in_rect(args.left_point, args.game_rect) and is_dark_pixel(left_bgr, dark_max)

                if signal_mode == "yellow":
                    right_hit = right_yellow
                    left_hit = left_yellow
                elif signal_mode == "dark":
                    right_hit = right_dark
                    left_hit = left_dark
                else:
                    right_hit = right_yellow or right_dark
                    left_hit = left_yellow or left_dark

                crash_hit = point_in_rect(args.crash_point, args.game_rect) and is_white_pixel(crash_bgr, crash_white_min)
                crash_rising = crash_hit and not prev_crash_hit

                life_present = [
                    point_in_rect(pt, args.game_rect) and is_color_close(color, args.life_gray, life_tolerance)
                    for pt, color in zip(life_points, life_bgrs)
                ]
                lives_remaining = sum(1 for ok in life_present if ok)
                life_loss_event = False
                if prev_life_present is not None:
                    for prev_ok, curr_ok in zip(prev_life_present, life_present):
                        if prev_ok and not curr_ok:
                            life_loss_event = True
                            break
                if prev_life_present is None:
                    prev_life_present = life_present.copy()

                quit_dialog = (
                    point_in_rect(args.quit_point, args.game_rect)
                    and point_in_rect(args.quit_hint_point, args.game_rect)
                    and is_color_close(quit_bgr, args.quit_color, args.quit_tolerance)
                    and is_color_close(quit_hint_bgr, args.quit_hint_color, args.quit_tolerance)
                )

                right_rising = right_hit and not prev_right_hit
                left_rising = left_hit and not prev_left_hit
                exclusive_turn_signal: Optional[str] = None
                if right_hit and not left_hit:
                    exclusive_turn_signal = "RIGHT"
                elif left_hit and not right_hit:
                    exclusive_turn_signal = "LEFT"
                combo_idle_rising = combo_idle_hit and not prev_combo_idle_hit
                if combo_idle_rising:
                    combo_idle_ready_at = now + (max(0.0, args.combo_idle_buffer_ms) / 1000.0)
                elif not combo_idle_hit:
                    combo_idle_ready_at = 0.0
                combo_idle_pending = combo_idle_hit and now >= combo_idle_ready_at

                start_requested = bool(dashboard_actions.get("start"))
                stop_requested = bool(dashboard_actions.get("stop"))

                f1_is_down = is_key_down(win32con.VK_F1)
                if f1_is_down and not f1_was_down:
                    start_requested = True
                f1_was_down = f1_is_down

                f2_is_down = is_key_down(win32con.VK_F2)
                if f2_is_down and not f2_was_down:
                    stop_requested = True
                f2_was_down = f2_is_down

                if stop_requested and bot_active:
                    bot_active = False
                    finalize_run("manual_stop", frame, now)
                    if pending_action and pending_action.key_down:
                        release_keys(pending_action.keys)
                    pending_action = None
                    cooldown_until = 0.0
                    action_block_until = 0.0
                    resume_step = -1
                    disconnect_step = -1
                    disconnect_next_at = 0.0
                    disconnect_wait_started_at = 0.0
                    mine_seq_step = -1
                    mine_seq_next_at = 0.0
                    room_nav_step = -1
                    room_nav_next_at = 0.0
                    queued_turn = None
                    queued_turn_at = 0.0
                    last_turn_signal = None
                    turn_signals_armed = False
                    combo_idle_pending = False
                    combo_idle_ready_at = 0.0
                    combo_tap_queue.clear()
                    combo_busy_until = 0.0
                    print("Bot STOPPED.")
                elif start_requested and not bot_active:
                    bot_active = True
                    print("Bot ACTIVE.")

                if (
                    bot_active
                    and args.disconnect_recovery
                    and disconnect_step == -1
                    and disconnect_hit
                    and now >= next_ui_click_at
                ):
                    finalize_run("disconnect", frame, now)
                    if pending_action and pending_action.key_down:
                        release_keys(pending_action.keys)
                    pending_action = None
                    combo_tap_queue.clear()
                    combo_busy_until = 0.0
                    queued_turn = None
                    queued_turn_at = 0.0
                    last_turn_signal = None
                    turn_signals_armed = False
                    combo_idle_pending = False
                    combo_idle_ready_at = 0.0
                    cooldown_until = 0.0
                    action_block_until = 0.0
                    resume_step = -1
                    mine_seq_step = -1
                    mine_seq_next_at = 0.0
                    room_nav_step = -1
                    room_nav_next_at = 0.0
                    ocr_active = False
                    focus_window(hwnd)
                    click_client_point(rect, args.disconnect_open_point)
                    disconnect_step = 1
                    disconnect_next_at = now + args.disconnect_open_wait_seconds
                    disconnect_wait_started_at = disconnect_next_at
                    next_ui_click_at = now + args.ui_click_cooldown
                    print(
                        f"Disconnect detected at {args.disconnect_point} ({bgr_to_hex(disconnect_bgr)}); "
                        f"clicked {args.disconnect_open_point} and started recovery flow."
                    )

                if bot_active and disconnect_step != -1:
                    if disconnect_step == 1 and now >= disconnect_next_at:
                        focus_window(hwnd)
                        click_client_point(rect, args.disconnect_ready_point)
                        disconnect_step = 2
                        disconnect_next_at = now + args.ui_click_cooldown
                        print(f"Disconnect step 1: clicked {args.disconnect_ready_point}")
                    elif disconnect_step == 2 and now >= disconnect_next_at:
                        focus_window(hwnd)
                        click_client_point(rect, args.disconnect_name_fallback_point)
                        disconnect_step = 3
                        disconnect_next_at = now + args.ui_click_cooldown
                        print(f"Disconnect step 2: clicked {args.disconnect_name_fallback_point}")
                    elif disconnect_step == 3 and now >= disconnect_next_at:
                        focus_window(hwnd)
                        click_client_point(rect, args.disconnect_login_point)
                        disconnect_step = 4
                        disconnect_next_at = now + args.ui_click_cooldown
                        print(f"Disconnect step 3: clicked {args.disconnect_login_point}")
                    elif disconnect_step == 4 and now >= disconnect_next_at:
                        focus_window(hwnd)
                        click_client_point(rect, args.disconnect_enter_point)
                        disconnect_step = 5
                        print(f"Disconnect step 4: clicked {args.disconnect_enter_point}")
                        disconnect_next_at = now + args.ui_click_cooldown
                    elif disconnect_step == 5 and now >= disconnect_next_at:
                        focus_window(hwnd)
                        click_client_point(rect, args.disconnect_confirm_point)
                        disconnect_step = 6
                        disconnect_next_at = now + args.disconnect_post_next_wait_seconds
                        print(
                            f"Disconnect step 5: clicked {args.disconnect_confirm_point}; "
                            f"waiting {args.disconnect_post_next_wait_seconds:.1f}s"
                        )
                    elif disconnect_step == 6 and now >= disconnect_next_at:
                        focus_window(hwnd)
                        click_client_point(rect, args.disconnect_room_point)
                        disconnect_step = 7
                        disconnect_next_at = now + args.ui_click_cooldown
                        print(f"Disconnect step 6: clicked {args.disconnect_room_point}")
                    elif disconnect_step == 7 and now >= disconnect_next_at:
                        focus_window(hwnd)
                        click_client_point(rect, args.disconnect_start_point)
                        disconnect_step = -1
                        disconnect_next_at = 0.0
                        disconnect_wait_started_at = 0.0
                        next_ui_click_at = now + args.ui_click_cooldown
                        ocr_active = False
                        print(f"Disconnect flow complete: clicked {args.disconnect_start_point}")

                if bot_active and disconnect_step == -1 and resume_step == -1 and mine_seq_step != -1:
                    if mine_seq_step == 0 and now >= mine_seq_next_at:
                        focus_window(hwnd)
                        click_client_point(rect, args.mine_room_yes_click)
                        mine_seq_step = -1
                        mine_seq_next_at = 0.0
                        next_ui_click_at = now + args.ui_click_cooldown
                        ocr_active = False
                        last_known_room_state_at = now
                        print(f"Mine-room flow: clicked yes at {args.mine_room_yes_click}")

                if bot_active and disconnect_step == -1 and resume_step == -1 and room_nav_step != -1:
                    if room_nav_step == 0 and now >= room_nav_next_at:
                        focus_window(hwnd)
                        click_client_point(rect, args.unknown_click2)
                        room_nav_step = 1
                        room_nav_next_at = now + args.unknown_click_gap_seconds
                        print(f"Unknown-room recovery step 2: clicked {args.unknown_click2}")
                    elif room_nav_step == 1 and now >= room_nav_next_at:
                        focus_window(hwnd)
                        click_client_point(rect, args.unknown_click3)
                        room_nav_step = -1
                        room_nav_next_at = 0.0
                        next_ui_click_at = now + max(args.ui_click_cooldown, args.unknown_click_gap_seconds)
                        ocr_active = False
                        last_known_room_state_at = now
                        print(f"Unknown-room recovery step 3: clicked {args.unknown_click3}")

                if (
                    bot_active
                    and disconnect_step == -1
                    and resume_step == -1
                    and mine_seq_step == -1
                    and room_nav_step == -1
                    and now >= next_ui_click_at
                ):
                    if mine_room_hit and not pre_gameplay_active and not play_menu_hit:
                        if pending_action and pending_action.key_down:
                            release_keys(pending_action.keys)
                        pending_action = None
                        combo_tap_queue.clear()
                        combo_busy_until = 0.0
                        queued_turn = None
                        queued_turn_at = 0.0
                        last_turn_signal = None
                        turn_signals_armed = False
                        combo_idle_pending = False
                        combo_idle_ready_at = 0.0
                        cooldown_until = 0.0
                        action_block_until = 0.0
                        focus_window(hwnd)
                        click_client_point(rect, args.mine_room_entry_click)
                        mine_seq_step = 0
                        mine_seq_next_at = now + args.mine_room_walk_seconds
                        ocr_active = False
                        last_known_room_state_at = now
                        next_ui_click_at = now + args.ui_click_cooldown
                        print(
                            f"Mine room detected at {args.mine_room_point} ({bgr_to_hex(mine_room_bgr)}); "
                            f"clicked {args.mine_room_entry_click} and waiting {args.mine_room_walk_seconds:.1f}s"
                        )
                    elif (
                        not pre_gameplay_active
                        and not play_menu_hit
                        and not mine_room_hit
                        and (now - last_known_room_state_at) >= max(0.0, args.unknown_room_timeout_seconds)
                    ):
                        if pending_action and pending_action.key_down:
                            release_keys(pending_action.keys)
                        pending_action = None
                        combo_tap_queue.clear()
                        combo_busy_until = 0.0
                        queued_turn = None
                        queued_turn_at = 0.0
                        last_turn_signal = None
                        turn_signals_armed = False
                        combo_idle_pending = False
                        combo_idle_ready_at = 0.0
                        cooldown_until = 0.0
                        action_block_until = 0.0
                        focus_window(hwnd)
                        click_client_point(rect, args.unknown_click1)
                        room_nav_step = 0
                        room_nav_next_at = now + args.unknown_click_gap_seconds
                        ocr_active = False
                        last_known_room_state_at = now
                        next_ui_click_at = now + args.ui_click_cooldown
                        print(
                            f"Unknown-room recovery step 1: clicked {args.unknown_click1}; "
                            f"waiting {args.unknown_click_gap_seconds:.1f}s"
                        )

                if (
                    bot_active
                    and disconnect_step == -1
                    and mine_seq_step == -1
                    and room_nav_step == -1
                    and play_menu_hit
                    and resume_step == -1
                    and not ocr_active
                    and now >= next_ui_click_at
                ):
                    focus_window(hwnd)
                    click_client_point(rect, args.play_menu_point)
                    next_ui_click_at = now + args.ui_click_cooldown
                    ocr_active = True
                    cooldown_until = 0.0
                    action_block_until = 0.0
                    combo_tap_queue.clear()
                    combo_busy_until = 0.0
                    queued_turn = None
                    queued_turn_at = 0.0
                    last_turn_signal = None
                    turn_signals_armed = False
                    combo_idle_pending = False
                    combo_idle_ready_at = 0.0
                    next_combo_at = now + combo_animation_seconds
                    print(f"Play menu detected at {args.play_menu_point}; clicked Play and enabled OCR.")

                if (
                    bot_active
                    and disconnect_step == -1
                    and mine_seq_step == -1
                    and room_nav_step == -1
                    and args.auto_close_quit
                    and resume_step == -1
                    and resume_trigger_hit
                    and now >= next_ui_click_at
                ):
                    finalize_run("game_over", frame, now)
                    if pending_action and pending_action.key_down:
                        release_keys(pending_action.keys)
                    pending_action = None
                    combo_tap_queue.clear()
                    combo_busy_until = 0.0
                    queued_turn = None
                    queued_turn_at = 0.0
                    last_turn_signal = None
                    turn_signals_armed = False
                    combo_idle_pending = False
                    combo_idle_ready_at = 0.0
                    cooldown_until = 0.0
                    action_block_until = 0.0
                    focus_window(hwnd)
                    # Click top-right gray close only when trigger blue is visible.
                    click_client_point(rect, args.close_point)
                    resume_step = 0
                    resume_next_at = now + args.resume_step_gap_seconds
                    ocr_active = False
                    next_ui_click_at = now + args.resume_step_gap_seconds
                    print(
                        f"Resume trigger at {args.resume_trigger_point} ({bgr_to_hex(resume_trigger_bgr)}); "
                        f"clicked close {args.close_point}, starting resume sequence."
                    )

                if bot_active and disconnect_step == -1 and mine_seq_step == -1 and room_nav_step == -1 and args.auto_close_quit and resume_step == 0 and now >= resume_next_at:
                    focus_window(hwnd)
                    click_client_point(rect, args.resume_click1)
                    resume_step = 1
                    resume_next_at = now + args.resume_step_gap_seconds
                    print(f"Resume step 1 click at {args.resume_click1}")
                elif bot_active and disconnect_step == -1 and mine_seq_step == -1 and room_nav_step == -1 and args.auto_close_quit and resume_step == 1 and now >= resume_next_at:
                    focus_window(hwnd)
                    click_client_point(rect, args.resume_click2)
                    resume_step = 2
                    resume_wait_deadline = now + args.resume_step2_wait_seconds
                    print(f"Resume step 2 click at {args.resume_click2}; waiting {args.resume_step2_wait_seconds:.1f}s before step 3")
                elif bot_active and disconnect_step == -1 and mine_seq_step == -1 and room_nav_step == -1 and args.auto_close_quit and resume_step == 2:
                    if now >= resume_wait_deadline:
                        focus_window(hwnd)
                        click_client_point(rect, args.resume_click3)
                        resume_step = 3
                        resume_next_at = now + args.resume_step_gap_seconds
                        print(f"Resume step 3 click at {args.resume_click3}")
                elif bot_active and disconnect_step == -1 and mine_seq_step == -1 and room_nav_step == -1 and args.auto_close_quit and resume_step == 3 and now >= resume_next_at:
                    focus_window(hwnd)
                    click_client_point(rect, args.resume_click4)
                    resume_step = -1
                    next_ui_click_at = now + args.ui_click_cooldown
                    ocr_active = True
                    cooldown_until = 0.0
                    action_block_until = 0.0
                    combo_tap_queue.clear()
                    combo_busy_until = 0.0
                    queued_turn = None
                    queued_turn_at = 0.0
                    last_turn_signal = None
                    turn_signals_armed = False
                    combo_idle_pending = False
                    combo_idle_ready_at = 0.0
                    next_combo_at = now + combo_animation_seconds
                    print(f"Resume step 4 click at {args.resume_click4}; resume sequence completed.")

                gameplay_active = (
                    bot_active
                    and ocr_active
                    and resume_step == -1
                    and disconnect_step == -1
                    and mine_seq_step == -1
                    and room_nav_step == -1
                    and not play_menu_hit
                )
                if gameplay_active and not prev_gameplay_active:
                    if not run_active:
                        run_id += 1
                        run_active = True
                        run_started_wall = dt.datetime.now().isoformat(timespec="seconds")
                        run_started_monotonic = now
                        run_score_max = None
                        run_score_last_value = None
                        run_score_last_update_at = now
                        run_turns_left = 0
                        run_turns_right = 0
                        run_crashes_total = 0
                        run_crashes_white = 0
                        run_crashes_life = 0
                        run_combo_a = 0
                        run_combo_b = 0
                        print(f"Run {run_id} started at {run_started_wall}")
                    next_combo_at = now + combo_animation_seconds
                    combo_index = 0
                    queued_turn = None
                    queued_turn_at = 0.0
                    last_turn_signal = None
                    turn_signals_armed = True
                    prev_combo_idle_hit = False
                    combo_idle_pending = False
                    combo_idle_ready_at = 0.0
                    combo_tap_queue.clear()
                    combo_busy_until = 0.0
                    cooldown_until = 0.0
                    action_block_until = 0.0
                if (not gameplay_active) and prev_gameplay_active:
                    queued_turn = None
                    queued_turn_at = 0.0
                    last_turn_signal = None
                    turn_signals_armed = False
                    prev_combo_idle_hit = False
                    combo_idle_pending = False
                    combo_idle_ready_at = 0.0
                    combo_tap_queue.clear()
                    combo_busy_until = 0.0
                    if pending_action:
                        if pending_action.key_down:
                            release_keys(pending_action.keys)
                        pending_action = None
                prev_gameplay_active = gameplay_active

                crash_event = crash_rising or life_loss_event
                if gameplay_active and crash_event and now >= next_space_at:
                    if run_active:
                        run_crashes_total += 1
                        if crash_rising:
                            run_crashes_white += 1
                        if life_loss_event:
                            run_crashes_life += 1
                    if pending_action and pending_action.key_down:
                        release_keys(pending_action.keys)
                    pending_action = None
                    queued_turn = None
                    queued_turn_at = 0.0
                    last_turn_signal = None
                    turn_signals_armed = False
                    combo_idle_pending = False
                    combo_idle_ready_at = 0.0
                    combo_tap_queue.clear()
                    combo_busy_until = 0.0
                    cooldown_until = max(cooldown_until, now + space_cooldown_seconds)
                    action_block_until = max(action_block_until, now + space_cooldown_seconds)
                    focus_window(hwnd)
                    tap_key(win32con.VK_SPACE, space_tap_ms / 1000.0)
                    next_space_at = now + space_cooldown_seconds
                    print(
                        "Crash detected: "
                        f"white={crash_hit} @ {args.crash_point} {bgr_to_hex(crash_bgr)} | "
                        f"life_loss={life_loss_event} | lives={lives_remaining}; pressed SPACE"
                    )

                if gameplay_active and pending_action is None and not right_hit and not left_hit:
                    turn_signals_armed = True

                # Latch a turn as soon as its signal edge appears, even if an animation is still ending.
                if gameplay_active and pending_action is None and turn_signals_armed and queued_turn is None:
                    if right_rising and not left_hit:
                        combo_in_progress = bool(combo_tap_queue) or (combo_busy_until > now)
                        if combo_tap_queue:
                            combo_tap_queue.clear()
                            print("Turn priority: canceled pending combo taps.")
                        if pending_action is None and (combo_busy_until > now or action_block_until > now):
                            combo_busy_until = 0.0
                            action_block_until = now
                            print("Turn priority: canceled combo animation lock.")
                        queued_turn = "RIGHT"
                        if combo_in_progress:
                            queued_turn_at = max(now, action_block_until, cooldown_until)
                            queued_turn_wait_idle = True
                        else:
                            queued_turn_at = max(now + reaction_delay, action_block_until, cooldown_until)
                            queued_turn_wait_idle = False
                        turn_signals_armed = False
                        print(
                            f"Detected RIGHT signal at {args.right_point} ({bgr_to_hex(right_bgr)}); "
                            f"queued {'for next idle' if queued_turn_wait_idle else f'in {max(0.0, queued_turn_at - now):.2f}s'}"
                        )
                    elif left_rising and not right_hit:
                        combo_in_progress = bool(combo_tap_queue) or (combo_busy_until > now)
                        if combo_tap_queue:
                            combo_tap_queue.clear()
                            print("Turn priority: canceled pending combo taps.")
                        if pending_action is None and (combo_busy_until > now or action_block_until > now):
                            combo_busy_until = 0.0
                            action_block_until = now
                            print("Turn priority: canceled combo animation lock.")
                        queued_turn = "LEFT"
                        if combo_in_progress:
                            queued_turn_at = max(now, action_block_until, cooldown_until)
                            queued_turn_wait_idle = True
                        else:
                            queued_turn_at = max(now + reaction_delay, action_block_until, cooldown_until)
                            queued_turn_wait_idle = False
                        turn_signals_armed = False
                        print(
                            f"Detected LEFT signal at {args.left_point} ({bgr_to_hex(left_bgr)}); "
                            f"queued {'for next idle' if queued_turn_wait_idle else f'in {max(0.0, queued_turn_at - now):.2f}s'}"
                        )

                if pending_action is not None:
                    if not pending_action.key_down and now >= pending_action.start_at:
                        focus_window(hwnd)
                        press_keys(pending_action.keys)
                        pending_action.key_down = True
                        print(f"Holding {pending_action.name} for {pending_action.release_at - pending_action.start_at:.2f}s")
                    elif pending_action.key_down and now >= pending_action.release_at:
                        release_keys(pending_action.keys)
                        print(f"Released {pending_action.name}")
                        cooldown_until = now + turn_cooldown_seconds
                        action_block_until = max(action_block_until, pending_action.block_until)
                        pending_action = None

                # Execute queued combo taps (tap only, no holding).
                if gameplay_active and pending_action is None and combo_tap_queue and now >= combo_tap_queue[0][0]:
                    _, tap_vk, tap_name = combo_tap_queue.pop(0)
                    focus_window(hwnd)
                    tap_key(tap_vk, combo_tap_ms / 1000.0)
                    if not combo_tap_queue:
                        action_block_until = max(action_block_until, combo_busy_until)
                    print(f"Combo tap: {tap_name}")

                if gameplay_active and pending_action is None and now >= action_block_until:
                    turn_idle_ready = (not queued_turn_wait_idle) or combo_idle_hit
                    if queued_turn is not None and turn_idle_ready and now >= max(queued_turn_at, cooldown_until):
                        direction = queued_turn
                        turn_key = win32con.VK_RIGHT if direction == "RIGHT" else win32con.VK_LEFT
                        focus_window(hwnd)
                        tap_key(win32con.VK_DOWN, combo_tap_ms / 1000.0)
                        turn_start = time.monotonic()
                        pending_action = PendingAction(
                            name=f"turn_{direction.lower()}",
                            keys=(turn_key,),
                            start_at=turn_start,
                            release_at=turn_start + hold_seconds,
                            block_until=turn_start + hold_seconds,
                        )
                        action_block_until = pending_action.block_until
                        queued_turn = None
                        queued_turn_at = 0.0
                        queued_turn_wait_idle = False
                        last_turn_signal = None
                        turn_signals_armed = False
                        combo_tap_queue.clear()
                        combo_busy_until = 0.0
                        if run_active:
                            if direction == "LEFT":
                                run_turns_left += 1
                            else:
                                run_turns_right += 1
                        print(f"Starting turn_{direction.lower()} for {hold_seconds:.2f}s")
                    elif (
                        args.combo_enabled
                        and not combo_tap_queue
                        and queued_turn is None
                        and now >= cooldown_until
                    ):
                        combo_triggered = False
                        if args.combo_use_idle_trigger:
                            combo_triggered = combo_idle_hit and now >= combo_idle_ready_at
                        else:
                            combo_triggered = now >= max(next_combo_at, cooldown_until)

                        if not combo_triggered:
                            pass
                        else:
                            if combo_index % 2 == 0:
                                combo_name = "combo_down_space"
                                combo_steps = [
                                    (win32con.VK_DOWN, "down"),
                                    (win32con.VK_SPACE, "space"),
                                ]
                            else:
                                combo_name = "combo_space_left"
                                combo_steps = [
                                    (win32con.VK_SPACE, "space"),
                                    (win32con.VK_LEFT, "left"),
                                ]
                            combo_tap_queue = []
                            t0 = now
                            for idx, (vk, lbl) in enumerate(combo_steps):
                                combo_tap_queue.append((t0 + idx * combo_step_gap_s, vk, f"{combo_name}:{lbl}"))
                            combo_duration = (max(0, len(combo_steps) - 1) * combo_step_gap_s) + (combo_tap_ms / 1000.0)
                            combo_busy_until = now + combo_duration + combo_animation_seconds
                            action_block_until = combo_busy_until
                            if not args.combo_use_idle_trigger:
                                next_combo_at = max(now + combo_interval_seconds, combo_busy_until)
                            if run_active:
                                if combo_name == "combo_down_space":
                                    run_combo_a += 1
                                else:
                                    run_combo_b += 1
                            combo_index = (combo_index + 1) % 2

                if dashboard is not None:
                    if run_active:
                        stat_run_id: object = run_id
                        stat_duration = max(0.0, now - run_started_monotonic)
                        stat_crashes = run_crashes_total
                        stat_turns_left = run_turns_left
                        stat_turns_right = run_turns_right
                        stat_combo_a = run_combo_a
                        stat_combo_b = run_combo_b
                    else:
                        stat_run_id = "-"
                        stat_duration = 0.0
                        stat_crashes = last_run_crashes_total
                        stat_turns_left = last_run_turns_left
                        stat_turns_right = last_run_turns_right
                        stat_combo_a = last_run_combo_a
                        stat_combo_b = last_run_combo_b
                    avg_coins: Optional[float] = (float(coins_sum) / float(coins_count)) if coins_count > 0 else None
                    avg_crashes: Optional[float] = (float(crashes_sum) / float(crashes_count)) if crashes_count > 0 else None
                    dashboard.update_stats(
                        {
                            "bot_active": bot_active,
                            "run_active": run_active,
                            "debug_view": debug_view_enabled,
                            "run_id": stat_run_id,
                            "run_duration_s": stat_duration,
                            "run_crashes": stat_crashes,
                            "run_turns_left": stat_turns_left,
                            "run_turns_right": stat_turns_right,
                            "run_combo_a": stat_combo_a,
                            "run_combo_b": stat_combo_b,
                            "logged_runs": logged_runs,
                            "session_runs": session_logged_runs,
                            "high_score": high_score,
                            "avg_coins": avg_coins,
                            "avg_crashes": avg_crashes,
                            "session_coins_total": session_coins_total,
                            "total_coins": coins_sum,
                            "last_score": last_logged_score,
                            "last_coins": last_logged_coins,
                            "coins_history": coins_history,
                            "score_history": score_history,
                            "crash_history": crash_history,
                        }
                    )

                gx, gy = win32gui.GetCursorPos()
                rx = gx - rect.left
                ry = gy - rect.top
                inside = 0 <= rx < rect.width and 0 <= ry < rect.height

                color_hex = "n/a"
                if inside:
                    b, g, r = frame[ry, rx]
                    color_hex = f"#{int(r):02X}{int(g):02X}{int(b):02X}"

                if debug_view_enabled:
                    if last_overlay is None or now >= next_debug_frame_at:
                        last_overlay = draw_hud(
                            frame,
                            (rx, ry),
                            inside,
                            color_hex,
                            bbox_start,
                            bbox_end,
                            args.game_rect,
                            args.right_point,
                            args.left_point,
                            args.crash_point,
                            life_points,
                            [bgr_to_hex(c) for c in life_bgrs],
                            lives_remaining,
                            score_text,
                            args.score_rect,
                            args.close_point,
                            args.quit_point,
                            args.quit_hint_point,
                            quit_dialog,
                            args.play_menu_point,
                            bgr_to_hex(play_menu_bgr),
                            play_menu_hit,
                            args.resume_trigger_point,
                            bgr_to_hex(resume_trigger_bgr),
                            resume_trigger_hit,
                            args.resume_wait_point,
                            bgr_to_hex(resume_wait_bgr),
                            resume_wait_hit,
                            resume_step != -1,
                            args.mine_room_point,
                            bgr_to_hex(mine_room_bgr),
                            mine_room_hit,
                            mine_seq_step != -1,
                            room_nav_step != -1,
                            args.disconnect_point,
                            bgr_to_hex(disconnect_bgr),
                            disconnect_hit,
                            args.disconnect_ready_point,
                            bgr_to_hex(disconnect_ready_bgr),
                            args.disconnect_login_point,
                            args.disconnect_confirm_point,
                            bgr_to_hex(disconnect_confirm_bgr),
                            args.disconnect_name_rect,
                            args.disconnect_pick_rect,
                            disconnect_step != -1,
                            disconnect_step,
                            args.combo_idle_point,
                            bgr_to_hex(combo_idle_bgr),
                            combo_idle_hit,
                            combo_idle_pending,
                            bgr_to_hex(right_bgr),
                            bgr_to_hex(left_bgr),
                            bgr_to_hex(crash_bgr),
                            bgr_to_hex(quit_bgr),
                            bgr_to_hex(quit_hint_bgr),
                            right_hit,
                            left_hit,
                            crash_hit,
                            signal_mode,
                            bot_active,
                            pending_action,
                            current_tuning,
                        )
                        next_debug_frame_at = now + debug_frame_interval
                    cv2.imshow(window_name, last_overlay)

                    key = cv2.waitKey(1) & 0xFF
                    if key in (27, ord("q")):
                        break
                    if key == ord("c"):
                        ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
                        out_path = os.path.join(args.output_dir, f"capture_{ts}.png")
                        cv2.imwrite(out_path, frame)
                        print(f"Saved: {out_path}")
                    if key == ord("b"):
                        if inside:
                            bbox_start = (rx, ry)
                            print(f"BBox start: {bbox_start}")
                        else:
                            print("Mouse must be inside the target window to mark bbox start.")
                    if key == ord("e"):
                        if inside and bbox_start:
                            bbox_end = (rx, ry)
                            bx1, by1 = bbox_start
                            bx2, by2 = bbox_end
                            left = min(bx1, bx2)
                            top = min(by1, by2)
                            width = abs(bx2 - bx1)
                            height = abs(by2 - by1)
                            print(f"BBox end: {bbox_end}")
                            print(f"BBox rect: x={left}, y={top}, w={width}, h={height}")
                        elif not bbox_start:
                            print("Press 'b' first to mark bbox start.")
                        else:
                            print("Mouse must be inside the target window to mark bbox end.")
                    if key == ord("r"):
                        bbox_start = None
                        bbox_end = None
                        print("BBox reset")
                else:
                    cv2.waitKey(1)

                prev_right_hit = right_hit
                prev_left_hit = left_hit
                prev_combo_idle_hit = combo_idle_hit
                prev_crash_hit = crash_hit
                prev_life_present = life_present.copy()
        finally:
            if stdout_tee is not None:
                sys.stdout = original_stdout
            if pending_action and pending_action.key_down:
                release_keys(pending_action.keys)
            # Ensure no modifier/game keys remain held from automation paths.
            release_keys((win32con.VK_LEFT, win32con.VK_RIGHT, win32con.VK_DOWN, win32con.VK_SPACE))
            if dashboard is not None:
                dashboard.close()
            cv2.destroyAllWindows()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
