"""In-memory RapidOCR engine and 6-column Fisch inventory card parser."""

from __future__ import annotations

import html as html_mod
import json
import re
import sys
import urllib.request
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np
from rapidfuzz import fuzz, process
from rapidocr_onnxruntime import RapidOCR

from layout import get_app_dir


GAME_GUIDE_VALUE_LIST_URL = "https://www.game.guide/fisch-value-list"


# UI noise strings to ignore (lowercase)
UI_NOISE = {
    "sell item",
    "sell",
    "search",
    "search...",
    "boats",
    "bobbers",
    "rod skins",
    "halos",
    "lantern",
    "lanterns",
    "glider",
    "gliders",
    "booth",
    "booths",
    "companion skins",
    "companion",
    "skins",
    "max level",
    "equip",
    "unequip",
    "favorite",
    "inventory",
    "close",
}

# Short lowercase words that should remain separated by a space when wrapping lines
LOWERCASE_KEEP_SPACE_WORDS = {
    "a",
    "an",
    "and",
    "at",
    "by",
    "de",
    "for",
    "from",
    "in",
    "la",
    "of",
    "on",
    "or",
    "per",
    "the",
    "to",
    "vs",
    "with",
}

# Quantity badge regex: strictly requires explicit x / × prefix immediately before 1-3 digits
BADGE_RE = re.compile(r"^[x×]\s*(\d{1,3})$", re.IGNORECASE)
BADGE_SEARCH_RE = re.compile(r"(?:^|[\s])([x×]\s*(\d{1,3}))(?=$|[\s])", re.IGNORECASE)
# Detects an explicit x/× badge token whose digits may be unreadable or garbled (e.g. 'x?', 'xB', 'x1?')
EXPLICIT_BADGE_PREFIX_RE = re.compile(r"(?:^|[\s])[x×]\s*\S+", re.IGNORECASE)
MIN_BADGE_CONFIDENCE = 0.75


@dataclass
class OCRBox:
    """Normalized OCR detection in grid-image pixel coordinates."""

    text: str
    score: float
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) * 0.5

    @property
    def cy(self) -> float:
        return (self.y0 + self.y1) * 0.5

    @property
    def height(self) -> float:
        return max(1.0, self.y1 - self.y0)


@dataclass
class ParsedCard:
    """One parsed item card from a single grid capture."""

    name: str
    quantity: Optional[int]
    has_badge: bool
    col: int
    badge_confidence: float = 0.0
    badge_uncertain: bool = False
    badge_zone_visible: bool = True


def parse_quantity_badge(text: str) -> Optional[int]:
    """Parse an 'xN' / '×N' quantity badge string into an integer, or None if not a badge."""
    cleaned = text.strip()
    m = BADGE_RE.match(cleaned)
    if not m:
        m_search = BADGE_SEARCH_RE.search(cleaned)
        if not m_search:
            return None
        val = int(m_search.group(2))
    else:
        val = int(m.group(1))
    if val <= 0 or val > 9999:
        return None
    return val


def merge_wrapped_lines(lines: List[str]) -> str:
    """Merge 1- or 2-line (or multi-line) wrapped card item names cleanly.

    Handles:
    - Hyphenated wraps: 'Crimsonwin-' + 'g' -> 'Crimsonwing'
    - Non-hyphenated mid-word wraps: 'Archaeologic' + 'al Boat' -> 'Archaeological Boat'
    - Standard multi-word wraps: 'Angelic' + 'Mews' -> 'Angelic Mews'
    """
    cleaned_lines = [ln.strip() for ln in lines if ln and ln.strip()]
    if not cleaned_lines:
        return ""

    result = cleaned_lines[0]
    for nxt in cleaned_lines[1:]:
        if result.endswith("-"):
            # Hyphenated word wrap: strip trailing hyphen and join without space
            # unless the hyphen was clearly a spaced dash like " - "
            if len(result) >= 2 and result[-2] == " ":
                result = result + nxt
            else:
                result = result[:-1] + nxt
        else:
            first_word = nxt.split()[0] if nxt.split() else ""
            # If the next line starts with a lowercase letter and isn't a standalone
            # short preposition/article (like 'of', 'the'), it's a mid-word wrap.
            if (
                nxt[0].islower()
                and first_word.lower() not in LOWERCASE_KEEP_SPACE_WORDS
                and not result.endswith(("'", '"', "/"))
            ):
                result = result + nxt
            else:
                result = result + " " + nxt

    return clean_item_name(result)


# Known hyphenated Fisch item tokens to preserve when normalizing hyphens
KNOWN_HYPHENATED_RE = re.compile(
    r"\b(?:Jack-[oO]-(?:Lantern|Bobber)|Drac-u-Cutie|KR-ROAR|Sci-Fi|T-Rex|X-Ray)\b",
    re.IGNORECASE,
)

# Legitimate 1-2 character words that should NOT be stripped as leading OCR noise
VALID_SHORT_LEADING_WORDS = {
    "a",
    "ai",
    "an",
    "dj",
    "dr",
    "el",
    "go",
    "in",
    "kr",
    "la",
    "mr",
    "ms",
    "my",
    "no",
    "of",
    "og",
    "on",
    "ss",
    "st",
    "tv",
    "up",
}

# Leading icon-edge OCR garbage patterns (stripped only when followed by >=3 chars of item name)
LEADING_NOISE_PATTERNS = [
    # Leading standalone numbers (e.g. '10 Frostpine Lantern', '8 Fizzfin')
    re.compile(r"^\d{1,3}\s+(?=[A-Za-z]{2})"),
    # Multi-token icon artifacts (e.g. 'CC Inq ', 'CC Inqu ', 'CC no ', 'on C ', 'C n ')
    re.compile(r"^(?:CC\s+Inqu?|CC\s+no|on\s+C|C\s+n)\s+(?=[A-Za-z]{2})", re.IGNORECASE),
    # Known 3-char lowercase icon artifacts before a Capitalized word ('igu ', 'ngu ', 'lat ', 'inq ')
    re.compile(r"^(?:igu|ngu|lat|inq)\s+(?=[A-Z])"),
]


def _strip_leading_ocr_garbage(s: str) -> str:
    """Strip common leading OCR garbage prefixes while preserving valid item names."""
    prev = None
    while prev != s:
        prev = s
        for pat in LEADING_NOISE_PATTERNS:
            m = pat.match(s)
            if m and len(s) - m.end() >= 3:
                s = s[m.end() :].strip()

        # Strip standalone 1-2 char non-word prefix before a Capitalized word (e.g. 'C Lemeownad')
        parts = s.split(" ", 1)
        if len(parts) == 2 and len(parts[1]) >= 3 and parts[1][0].isupper():
            head = parts[0]
            if (
                len(head) <= 2
                and head.isalpha()
                and head.lower() not in VALID_SHORT_LEADING_WORDS
            ):
                s = parts[1].strip()
    return s


def clean_item_name(raw: str) -> str:
    """Normalize punctuation, spacing, and strip OCR icon/border noise from an item name."""
    s = raw.strip()
    if not s:
        return ""

    # 1. Replace dots, middots, and stray internal brackets/quotes between word chars with spaces
    s = re.sub(r"(?<=\w)[.·•\]\[\"]+(?=\w)", " ", s)
    # Strip any remaining stray quotes or brackets
    s = re.sub(r"[\"\[\]]+", " ", s)

    # 2. Protect known hyphenated words, then replace all other hyphens with spaces
    protected: List[str] = []

    def _stash(m: re.Match) -> str:
        protected.append(m.group(0))
        return f"__HYPH{len(protected) - 1}__"

    s = KNOWN_HYPHENATED_RE.sub(_stash, s)
    s = re.sub(r"\s*-\s*", " ", s)
    for idx, tok in enumerate(protected):
        s = s.replace(f"__HYPH{idx}__", tok)

    # 3. Collapse multiple spaces and strip leading/trailing stray punctuation
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"^[\s\-_.,:;|~*`'\"•·\[\](){}]+", "", s)
    s = re.sub(r"[\s\-_.,:;|~*`'\"•·\[\](){}]+$", "", s)

    # 4. Fix stray space before apostrophe
    s = re.sub(r"\s+'", "'", s)

    # 5. Strip common leading OCR garbage prefixes
    s = _strip_leading_ocr_garbage(s)

    # 6. Collapse accidental triple trailing 'l' from vertical card border (e.g. 'Beach Balll' -> 'Beach Ball')
    s = re.sub(r"([A-Za-z])ll(l)\b", r"\1ll", s)

    return re.sub(r"\s+", " ", s).strip()


def is_valid_item_name(name: str) -> bool:
    """Filter out UI noise, badges, pure numbers, and single-letter artifacts."""
    if not name:
        return False
    low = name.lower().strip()
    if low in UI_NOISE:
        return False
    if parse_quantity_badge(name) is not None:
        return False
    # Must contain at least 2 alphabetic characters
    alpha_count = sum(1 for ch in name if ch.isalpha())
    if alpha_count < 2:
        return False
    # Reject strings that look like currency counters (e.g. '5,358,684,925 C$')
    if re.search(r"[\d,]{5,}", name):
        return False
    return True


def normalize_key(name: str) -> str:
    """Case- and punctuation-insensitive key for deduplicating the same item across scrolls."""
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def detect_card_rows(grid_bgr: np.ndarray, num_cols: int = 6) -> List[Tuple[int, int]]:
    """Detect visible card row vertical intervals (y0, y1) from card borders.

    Includes partially clipped top/bottom rows when at least 75% of normal card height is visible.
    Returns a sorted list of (y0, y1) intervals in grid_bgr coordinates, or [] if not found.
    """
    h, w = grid_bgr.shape[:2]
    if h < 40 or w < 120:
        return []

    hsv = cv2.cvtColor(grid_bgr, cv2.COLOR_BGR2HSV)
    # Card borders are thin neutral white/light-grey horizontal lines (high V, low S).
    # Filtering by low saturation prevents bright colourful icons from merging with borders.
    expected_card = w / float(num_cols)

    bright = ((hsv[:, :, 2] > 120) & (hsv[:, :, 1] < 70)).astype(np.uint8)
    kernel_w = max(15, int(round(expected_card * 0.45)))
    horiz_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (kernel_w, 1))
    horiz_lines = cv2.morphologyEx(bright, cv2.MORPH_OPEN, horiz_kernel)
    row_density = horiz_lines.mean(axis=1)

    # Even a single card in the last row covers ~1/6 (16.7%) of grid width
    border_ys = np.where(row_density > 0.11)[0]
    if len(border_ys) < 1:
        return []

    # Group contiguous border y-indices into single border center lines
    splits = np.where(np.diff(border_ys) > 3)[0] + 1
    lines = [int(round(g.mean())) for g in np.split(border_ys, splits) if len(g) > 0]

    # Pair immediately adjacent horizontal border lines whose spacing matches a card's height.
    # (Adjacent-only pairing prevents a partially clipped top row's bottom border from reaching
    # across the inter-row gap to pair with the next row's bottom border.)
    min_h = expected_card * 0.62
    max_h = expected_card * 1.18
    rows: List[Tuple[int, int]] = []
    used_indices = set()
    i = 0
    while i < len(lines) - 1:
        dy = lines[i + 1] - lines[i]
        if min_h <= dy <= max_h:
            rows.append((lines[i], lines[i + 1]))
            used_indices.add(i)
            used_indices.add(i + 1)
            i += 2
        else:
            i += 1

    # Estimate normal card height from detected full rows (or expected square size)
    if rows:
        heights = sorted(ry1 - ry0 for ry0, ry1 in rows)
        normal_h = float(heights[len(heights) // 2])
    else:
        normal_h = expected_card * 0.92

    min_visible_h = normal_h * 0.75

    # Recover partially clipped TOP row if its bottom border is visible with >= 75% height showing
    if 0 not in used_indices and lines:
        first_y = lines[0]
        if min_visible_h <= first_y <= normal_h * 1.15:
            syn_top = int(round(first_y - normal_h))
            rows.insert(0, (syn_top, first_y))

    # Recover partially clipped BOTTOM row if its top border is visible with >= 75% height showing
    last_idx = len(lines) - 1
    if last_idx >= 0 and last_idx not in used_indices:
        last_y = lines[last_idx]
        visible_below = h - last_y
        if min_visible_h <= visible_below <= normal_h * 1.15:
            syn_bot = int(round(last_y + normal_h))
            rows.append((last_y, syn_bot))

    rows.sort(key=lambda r: r[0])
    return rows


class FischOCREngine:
    """Lightweight CPU RapidOCR engine + 6-column card parser."""

    def __init__(self, num_cols: int = 6) -> None:
        self.num_cols = num_cols
        self._ocr: Optional[RapidOCR] = None

    def ensure_loaded(self) -> None:
        """Lazy-initialize RapidOCR so GUI startup is instant."""
        if self._ocr is None:
            self._ocr = RapidOCR(use_cls=False)

    def parse_grid_frame(self, grid_bgr: np.ndarray) -> List[ParsedCard]:
        """Run in-memory OCR on a captured grid BGR numpy array and return parsed cards."""
        self.ensure_loaded()
        assert self._ocr is not None

        orig_h, orig_w = grid_bgr.shape[:2]
        if orig_h < 30 or orig_w < 100:
            return []

        # Upscale small captures so small 'xN' badges and 2-line names are crisp
        if orig_w < 1300:
            scale = min(2.5, 1400.0 / orig_w)
            proc = cv2.resize(
                grid_bgr,
                (int(round(orig_w * scale)), int(round(orig_h * scale))),
                interpolation=cv2.INTER_CUBIC,
            )
        else:
            proc = grid_bgr

        proc_h, proc_w = proc.shape[:2]

        # Run RapidOCR on the full unmasked upscaled grid so 2-line names sitting on/near
        # the bottom card border are never clipped; Stage-2 Clean Up handles border/icon noise.
        raw_res, _ = self._ocr(proc, use_cls=False)
        if not raw_res:
            return []

        boxes: List[OCRBox] = []
        for quad, text, score in raw_res:
            if not text or not text.strip():
                continue
            if score < 0.35:
                continue
            xs = [p[0] for p in quad]
            ys = [p[1] for p in quad]
            boxes.append(
                OCRBox(
                    text=text.strip(),
                    score=float(score),
                    x0=min(xs),
                    y0=min(ys),
                    x1=max(xs),
                    y1=max(ys),
                )
            )

        if not boxes:
            return []

        detected_rows = detect_card_rows(proc, self.num_cols)
        if detected_rows:
            return self._assign_with_rows(boxes, proc, detected_rows)
        return self._assign_by_clustering(boxes, proc_w, proc_h)

    @staticmethod
    def _threshold_badge_crop(up_bgr: np.ndarray) -> Tuple[np.ndarray, float]:
        """Isolate bright white badge text over dark or colourful icons via luminance/HSV mask.

        Returns (black-text-on-white BGR image, bright_white_pixel_ratio).
        """
        hsv = cv2.cvtColor(up_bgr, cv2.COLOR_BGR2HSV)
        sat = hsv[:, :, 1]
        val = hsv[:, :, 2]

        # White badge text has high luminance (V >= 185) and low saturation (S <= 95)
        white_mask = (val >= 185) & (sat <= 95)
        white_ratio = float(white_mask.mean())

        # Fallback to luminance-only threshold if badge has slight tinting
        if white_ratio < 0.01:
            gray = cv2.cvtColor(up_bgr, cv2.COLOR_BGR2GRAY)
            otsu_thresh, _ = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            lum_thresh = max(175, int(otsu_thresh))
            white_mask = gray >= lum_thresh
            white_ratio = float(white_mask.mean())

        # Render crisp black text on white background (optimal for PP-OCRv4 recognition)
        bin_img = np.full(up_bgr.shape[:2], 255, dtype=np.uint8)
        bin_img[white_mask] = 0
        return cv2.cvtColor(bin_img, cv2.COLOR_GRAY2BGR), white_ratio

    def _run_badge_ocr_on_crop(self, crop_bgr: np.ndarray) -> Tuple[Optional[int], float, bool]:
        """Run RapidOCR (det+rec, then rec-only fallback) on a 4x badge crop.

        Returns (qty_or_none, confidence, saw_explicit_badge_prefix).
        """
        assert self._ocr is not None
        best_qty: Optional[int] = None
        best_conf = 0.0
        saw_explicit_badge = False

        # 1. Full det+rec on the 4x upscaled crop (handles padding/margins cleanly)
        det_res, _ = self._ocr(crop_bgr, use_det=True, use_cls=False, use_rec=True)
        for item in det_res or []:
            if isinstance(item, (list, tuple)) and len(item) >= 3:
                txt, score = str(item[1]).strip(), float(item[2])
                if EXPLICIT_BADGE_PREFIX_RE.search(txt):
                    saw_explicit_badge = True
                qty = parse_quantity_badge(txt)
                if qty is not None and score > best_conf:
                    best_qty = qty
                    best_conf = score

        if best_qty is not None and best_conf >= MIN_BADGE_CONFIDENCE:
            return best_qty, best_conf, True

        # 2. Recognizer-only pass on the crop (catches tight badges where detector skips small text)
        rec_res, _ = self._ocr(crop_bgr, use_det=False, use_cls=False, use_rec=True)
        for item in rec_res or []:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                txt, score = str(item[0]).strip(), float(item[1])
                if EXPLICIT_BADGE_PREFIX_RE.search(txt):
                    saw_explicit_badge = True
                qty = parse_quantity_badge(txt)
                if qty is not None and score > best_conf:
                    best_qty = qty
                    best_conf = score

        return best_qty, best_conf, saw_explicit_badge

    def _read_badge_dedicated(
        self, proc: np.ndarray, cx0: float, ry0: float, cx1: float, ry1: float
    ) -> Tuple[Optional[int], float, bool]:
        """Dedicated top-right (~35%w x 22%h) 4x upscaled badge OCR with threshold + fallback.

        Returns (qty_or_none, confidence, badge_uncertain):
        - Valid badge (>=0.75): (qty, conf, False)
        - Explicit x/× badge present with unreadable or low-confidence digits: (qty_or_none, conf, True)
        - No badge detected at all (even over bright white icons): (None, 0.0, False) -> defaults to x1
        """
        h, w = proc.shape[:2]
        cw = cx1 - cx0
        ch = ry1 - ry0

        # Locate the card's actual right white border (if present) so the top-right ~35%w x 22%h
        # badge crop fits 1-3 digit quantities (e.g. x181) cleanly regardless of outer padding.
        by0 = max(0, int(round(ry0 + ch * 0.02)))
        by1 = min(h, int(round(ry0 + ch * 0.24)))
        search_x0 = max(0, int(round(cx0 + cw * 0.60)))
        search_x1 = min(w, int(round(cx1)))
        card_right = min(w, int(round(cx1 - cw * 0.02)))
        if search_x1 - search_x0 > 8 and by1 > by0:
            band_hsv = cv2.cvtColor(proc[by0:by1, search_x0:search_x1], cv2.COLOR_BGR2HSV)
            # True card border is bright AND low-saturation (ignores bright cyan/yellow/pink icons)
            border_mask = (band_hsv[:, :, 2] > 150) & (band_hsv[:, :, 1] < 55)
            full_vert = np.where(border_mask.mean(axis=0) > 0.75)[0]
            if len(full_vert) > 0:
                card_right = search_x0 + int(full_vert[0]) - 2

        bx1 = max(0, min(w, card_right))
        bx0 = max(0, int(round(bx1 - cw * 0.35)))
        if bx1 - bx0 < 8 or by1 - by0 < 8:
            return None, 0.0, False

        raw_crop = proc[by0:by1, bx0:bx1].copy()
        up_orig = cv2.resize(
            raw_crop,
            (raw_crop.shape[1] * 4, raw_crop.shape[0] * 4),
            interpolation=cv2.INTER_CUBIC,
        )

        # Thresholded version isolates bright white badge text over colourful icons
        up_thresh, white_ratio = self._threshold_badge_crop(up_orig)

        # Fast-path: completely dark/empty corner has no badge -> defaults to x1
        if white_ratio < 0.008:
            return None, 0.0, False

        # Run RapidOCR on thresholded crop first
        qty_t, conf_t, saw_t = self._run_badge_ocr_on_crop(up_thresh)
        if qty_t is not None and conf_t >= MIN_BADGE_CONFIDENCE:
            return qty_t, conf_t, False

        # Fallback: preserve original 4x crop in case thresholding removed characters
        qty_o, conf_o, saw_o = self._run_badge_ocr_on_crop(up_orig)
        if qty_o is not None and conf_o >= MIN_BADGE_CONFIDENCE:
            return qty_o, conf_o, False

        # Distinguish: explicit x/× badge detected with unreadable/low-conf digits -> uncertain (x?)
        # vs. no badge detected at all (e.g., bright white icon behind empty corner) -> default x1
        saw_explicit = saw_t or saw_o
        if conf_t >= conf_o:
            return qty_t, conf_t, saw_explicit
        return qty_o, conf_o, saw_explicit

    def _assign_with_rows(
        self,
        boxes: List[OCRBox],
        proc: np.ndarray,
        rows: List[Tuple[int, int]],
    ) -> List[ParsedCard]:
        """Assign OCR boxes into exact (row, col) card slots using detected card rows."""
        grid_h, grid_w = proc.shape[:2]
        col_w = grid_w / float(self.num_cols)
        slots: Dict[Tuple[int, int], List[OCRBox]] = {}

        for b in boxes:
            col = int(b.cx / col_w)
            col = max(0, min(self.num_cols - 1, col))

            # Find which detected row contains b.cy.
            # Give extra bottom breathing room (+14% of card height) because Line 2 of
            # 2-line wrapped names often sits right on or slightly below the bottom card border.
            row_idx = -1
            for idx, (ry0, ry1) in enumerate(rows):
                ch = ry1 - ry0
                top_pad = ch * 0.06
                bot_pad = ch * 0.14
                # Avoid stealing the top of the next row if rows are tightly spaced
                if idx + 1 < len(rows):
                    next_ry0 = rows[idx + 1][0]
                    bot_limit = min(ry1 + bot_pad, (ry1 + next_ry0) * 0.5)
                else:
                    bot_limit = ry1 + bot_pad
                if (ry0 - top_pad) <= b.cy <= bot_limit:
                    row_idx = idx
                    break
            if row_idx < 0:
                # Box belongs to a partially clipped top/bottom row -> skip to avoid partial names
                continue
            slots.setdefault((row_idx, col), []).append(b)

        parsed: List[ParsedCard] = []
        expected_card = grid_w / float(self.num_cols)
        row_heights = sorted(ry1 - ry0 for ry0, ry1 in rows)
        normal_card_h = float(row_heights[len(row_heights) // 2]) if row_heights else expected_card * 0.92

        for (row_idx, col), cell_boxes in sorted(slots.items()):
            ry0, ry1 = rows[row_idx]
            # Allow rows touching the screenshot boundary as long as >= 75% of normal card height is visible
            visible_h = min(grid_h, ry1) - max(0, ry0)
            if visible_h < normal_card_h * 0.75:
                continue

            cx0 = col * col_w
            cx1 = (col + 1) * col_w
            card = self._parse_single_card(cell_boxes, cx0, ry0, cx1, ry1, col)
            if card is not None:
                # Only run dedicated badge OCR when the top-right badge zone is visible inside the frame
                badge_zone_visible = ry0 >= -(normal_card_h * 0.05)
                card.badge_zone_visible = badge_zone_visible
                if badge_zone_visible:
                    d_qty, d_conf, d_uncertain = self._read_badge_dedicated(proc, cx0, ry0, cx1, ry1)
                    if d_qty is not None and d_conf >= MIN_BADGE_CONFIDENCE:
                        if not card.has_badge or d_conf >= card.badge_confidence:
                            card.quantity = d_qty
                            card.badge_confidence = d_conf
                            card.has_badge = True
                            card.badge_uncertain = False
                    elif not card.has_badge:
                        card.badge_uncertain = card.badge_uncertain or d_uncertain
                parsed.append(card)
        return parsed

    def _assign_by_clustering(
        self,
        boxes: List[OCRBox],
        grid_w: int,
        grid_h: int,
    ) -> List[ParsedCard]:
        """Fallback parser when card borders aren't clearly detected (e.g. few items)."""
        col_w = grid_w / float(self.num_cols)
        card_h = col_w * 0.92  # cards are roughly square

        # Group boxes by column first
        by_col: Dict[int, List[OCRBox]] = {c: [] for c in range(self.num_cols)}
        for b in boxes:
            # Skip boxes very close to the top edge (likely clipped row from scrolling)
            if b.y0 < grid_h * 0.02:
                continue
            col = max(0, min(self.num_cols - 1, int(b.cx / col_w)))
            by_col[col].append(b)

        parsed: List[ParsedCard] = []
        for col, col_boxes in by_col.items():
            if not col_boxes:
                continue
            col_boxes.sort(key=lambda b: b.cy)

            # Cluster vertically into cards: boxes within ~0.95 * card_h belong to same card
            clusters: List[List[OCRBox]] = []
            for b in col_boxes:
                if not clusters:
                    clusters.append([b])
                    continue
                prev = clusters[-1]
                # Check distance from top-most box in cluster
                if (b.cy - prev[0].cy) <= card_h * 0.95:
                    prev.append(b)
                else:
                    clusters.append([b])

            cx0 = col * col_w
            cx1 = (col + 1) * col_w
            for cluster in clusters:
                min_y = min(b.y0 for b in cluster)
                max_y = max(b.y1 for b in cluster)
                # Estimate card top/bottom from cluster bounds
                ry1 = max_y + card_h * 0.05
                ry0 = ry1 - card_h
                card = self._parse_single_card(cluster, cx0, ry0, cx1, ry1, col)
                if card is not None:
                    parsed.append(card)
        return parsed

    def _parse_single_card(
        self,
        cell_boxes: List[OCRBox],
        cx0: float,
        ry0: float,
        cx1: float,
        ry1: float,
        col: int,
    ) -> Optional[ParsedCard]:
        """Extract item name and quantity badge from OCR boxes belonging to one card."""
        card_w = max(1.0, cx1 - cx0)
        card_h = max(1.0, ry1 - ry0)

        qty: Optional[int] = None
        best_badge_conf = 0.0
        has_badge = False
        badge_uncertain = False
        name_boxes: List[OCRBox] = []

        for b in cell_boxes:
            rel_x = (b.cx - cx0) / card_w
            rel_y = (b.cy - ry0) / card_h

            # Only read the xN badge from the top-right ~35% width x 22% height corner (fits x181)
            badge_val = parse_quantity_badge(b.text)
            if rel_y <= 0.24 and rel_x >= 0.62:
                if badge_val is not None:
                    if b.score >= MIN_BADGE_CONFIDENCE and b.score >= best_badge_conf:
                        qty = badge_val
                        best_badge_conf = b.score
                        has_badge = True
                        badge_uncertain = False
                    elif not has_badge:
                        badge_uncertain = True
                    continue
                if EXPLICIT_BADGE_PREFIX_RE.search(b.text):
                    if not has_badge:
                        badge_uncertain = True
                    continue

            # Skip stray badge-like text anywhere else
            if badge_val is not None:
                continue

            # Item name text sits in the lower portion of the card (generous top bound so
            # Line 1 of 2-line wrapped names is always captured with Line 2).
            if rel_y >= 0.44:
                name_boxes.append(b)

        if not name_boxes:
            return None

        # Sort name boxes into visual lines (top-to-bottom, left-to-right within same line)
        name_boxes.sort(key=lambda b: b.cy)
        lines: List[List[OCRBox]] = []
        for b in name_boxes:
            if not lines:
                lines.append([b])
                continue
            prev_line = lines[-1]
            avg_h = sum(x.height for x in prev_line) / len(prev_line)
            if abs(b.cy - prev_line[0].cy) <= avg_h * 0.55:
                prev_line.append(b)
            else:
                lines.append([b])

        line_texts: List[str] = []
        for ln in lines:
            ln.sort(key=lambda b: b.x0)
            line_texts.append(" ".join(b.text for b in ln))

        merged_name = merge_wrapped_lines(line_texts)
        if not is_valid_item_name(merged_name):
            return None

        return ParsedCard(
            name=merged_name,
            quantity=qty,
            has_badge=has_badge,
            col=col,
            badge_confidence=best_badge_conf,
            badge_uncertain=badge_uncertain,
        )


class InventoryAggregator:
    """Deduplicates scanned items across frames using confidence-weighted badge voting."""

    def __init__(self) -> None:
        # key -> display_name
        self._names: Dict[str, str] = {}
        # key -> {qty: sum_of_confidences} for reliable readings (>= MIN_BADGE_CONFIDENCE)
        self._weighted_votes: Dict[str, Dict[int, float]] = {}
        # key -> Counter of reliable readings per qty
        self._vote_counts: Dict[str, Counter[int]] = {}
        # key -> count of frames where an explicit x/× badge was seen but unreadable/low-conf
        self._uncertain_votes: Dict[str, int] = {}
        # key -> count of frames where badge zone was visible and NO badge existed (clean x1)
        self._no_badge_votes: Dict[str, int] = {}

    def clear(self) -> None:
        self._names.clear()
        self._weighted_votes.clear()
        self._vote_counts.clear()
        self._uncertain_votes.clear()
        self._no_badge_votes.clear()

    def _resolve_quantity(self, key: str) -> Tuple[Optional[int], bool]:
        """Resolve quantity via confidence-weighted voting.

        Returns (qty_or_none, is_uncertain):
        - If reliable (>=0.75) badge readings exist: highest total confidence wins
          (ties broken by higher vote count, then smaller quantity).
        - Else if explicit unreadable/low-confidence badge observations exist (and no clean
          no-badge confirmation): returns (None, True) -> formatted as 'x?'.
        - Else (no badge detected): defaults cleanly to (1, False).
        """
        weights = self._weighted_votes.get(key)
        if weights:
            counts = self._vote_counts[key]
            best_qty = min(
                weights.keys(),
                key=lambda q: (-round(weights[q], 6), -counts[q], q),
            )
            return best_qty, False

        if self._uncertain_votes.get(key, 0) > 0 and self._no_badge_votes.get(key, 0) == 0:
            return None, True

        return 1, False

    def add_card(self, card: ParsedCard) -> bool:
        """Record a card observation and update confidence-weighted votes."""
        cleaned = clean_item_name(card.name)
        if not is_valid_item_name(cleaned):
            return False
        key = normalize_key(cleaned)
        if not key:
            return False

        is_new = key not in self._names
        prev_resolved = self._resolve_quantity(key) if not is_new else (None, True)

        if is_new:
            self._names[key] = cleaned
            self._weighted_votes[key] = {}
            self._vote_counts[key] = Counter()
            self._uncertain_votes[key] = 0
            self._no_badge_votes[key] = 0
        else:
            self._names[key] = self._pick_better_name(self._names[key], cleaned)

        # Only accept badge readings with confidence >= MIN_BADGE_CONFIDENCE (0.75)
        if (
            card.has_badge
            and card.quantity is not None
            and card.badge_confidence >= MIN_BADGE_CONFIDENCE
        ):
            q = card.quantity
            self._weighted_votes[key][q] = self._weighted_votes[key].get(q, 0.0) + float(
                card.badge_confidence
            )
            self._vote_counts[key][q] += 1
        elif card.badge_uncertain or (
            card.has_badge and card.badge_confidence < MIN_BADGE_CONFIDENCE
        ):
            self._uncertain_votes[key] += 1
        elif card.badge_zone_visible:
            self._no_badge_votes[key] += 1

        new_resolved = self._resolve_quantity(key)
        return is_new or (new_resolved != prev_resolved)

    @staticmethod
    def _pick_better_name(a: str, b: str) -> str:
        # Prefer name with more uppercase initials (Title Case) and fewer weird symbols
        def score(s: str) -> Tuple[int, int, int]:
            weird = sum(1 for ch in s if not (ch.isalnum() or ch in " '-&()"))
            title_words = sum(1 for w in s.split() if w and w[0].isupper())
            return (-weird, title_words, len(s))

        return b if score(b) > score(a) else a

    def total_items(self) -> int:
        return len(self._names)

    def sorted_entries(self) -> List[Tuple[str, Optional[int]]]:
        entries = [(name, self._resolve_quantity(key)[0]) for key, name in self._names.items()]
        return sorted(entries, key=lambda pair: pair[0].lower())

    def format_game_guide(self) -> str:
        """Format sorted inventory ('Item Name x3', 'Item Name', or 'Item Name x?' if uncertain)."""
        lines: List[str] = []
        for name, qty in self.sorted_entries():
            if qty is None:
                lines.append(f"{name} x?")
            elif qty > 1:
                lines.append(f"{name} x{qty}")
            else:
                lines.append(name)
        return "\n".join(lines)


# --- Stage 2: Cached official Game.Guide item list & instant RapidFuzz cleanup ---

LINE_QTY_RE = re.compile(r"^(.*?)\s+[x×X](\d+|\?)$")


@dataclass
class CleanupResult:
    """Summary returned by cleanup_inventory_text."""

    formatted_text: str
    total_items: int
    matched_count: int
    unmatched_count: int
    fixed_count: int
    merged_duplicates: int


def get_known_items_path() -> Path:
    """Return path to user-synced known_items.json next to the .exe (or script)."""
    return get_app_dir() / "known_items.json"


def get_bundled_known_items_path() -> Optional[Path]:
    """Return path to the bundled fallback known_items.json snapshot."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        p = Path(meipass) / "known_items.json"
        if p.exists():
            return p
    local = Path(__file__).resolve().parent / "known_items.json"
    if local.exists():
        return local
    return None


def load_known_items() -> List[str]:
    """Load official Fisch item names from local known_items.json or bundled snapshot."""
    for candidate in (get_known_items_path(), get_bundled_known_items_path()):
        if candidate is None or not candidate.exists():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("items"), list):
                items = [str(x).strip() for x in data["items"] if str(x).strip()]
                if items:
                    return items
            elif isinstance(data, list):
                items = [str(x).strip() for x in data if str(x).strip()]
                if items:
                    return items
        except Exception:
            continue
    return []


def sync_known_items(timeout: int = 20) -> Tuple[List[str], Path]:
    """Fetch official Fisch item names from Game.Guide and save known_items.json."""
    req = urllib.request.Request(
        GAME_GUIDE_VALUE_LIST_URL,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        page = resp.read().decode("utf-8", errors="replace")

    link_matches = re.findall(r'<a[^>]+href="/[^"]+-value-fisch"[^>]*>([^<]+)</a>', page)
    jsonld_matches = re.findall(
        r'"@type":"ListItem"[^}]*"name":"([^"]+)"[^}]*"url":"https://www\.game\.guide/[^"]+-value-fisch"',
        page,
    )
    raw_names = link_matches + jsonld_matches
    items = sorted(
        {html_mod.unescape(m).strip() for m in raw_names if m and len(m.strip()) >= 2},
        key=str.lower,
    )
    if not items:
        raise RuntimeError("No Fisch items found on Game.Guide page.")

    out_path = get_known_items_path()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"source": GAME_GUIDE_VALUE_LIST_URL, "count": len(items), "items": items}
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return items, out_path


def cleanup_inventory_text(
    raw_text: str,
    known_items: Optional[List[str]] = None,
    threshold: float = 88.0,
) -> CleanupResult:
    """Fast (<0.1s) offline Stage-2 cleanup using normalization + RapidFuzz against known_items."""
    if known_items is None:
        known_items = load_known_items()

    # Precompute lookup tables for fast matching (both normal lowercase & spaceless keys)
    lower_choices: List[str] = [it.lower() for it in known_items]
    key_choices: List[str] = [normalize_key(it) for it in known_items]
    exact_by_lower: Dict[str, str] = {it.lower(): it for it in known_items}
    exact_by_key: Dict[str, str] = {}
    for it in known_items:
        exact_by_key.setdefault(normalize_key(it), it)

    def match_official(cleaned_name: str) -> Optional[str]:
        if not known_items:
            return None

        # 1. Exact check (case-insensitive or spaceless key), including trailing border 'l'/'i' strip
        exact_candidates = [cleaned_name]
        if len(cleaned_name) >= 5 and cleaned_name[-1] in ("l", "i", "I"):
            exact_candidates.append(cleaned_name[:-1])

        for cand in exact_candidates:
            low = cand.lower()
            if low in exact_by_lower:
                return exact_by_lower[low]
            k = normalize_key(cand)
            if k in exact_by_key:
                return exact_by_key[k]

        # 2. RapidFuzz similarity match (>= threshold) on the full cleaned name only
        # (never stack border-trim + fuzzy edits, which can wrongly merge short names like Celestial -> Celestiana)
        best_official: Optional[str] = None
        best_score = 0.0
        low = cleaned_name.lower()
        res1 = process.extractOne(low, lower_choices, scorer=fuzz.ratio)
        if res1 and res1[1] > best_score:
            best_score = float(res1[1])
            best_official = known_items[res1[2]]

        k = normalize_key(cleaned_name)
        if k:
            res2 = process.extractOne(k, key_choices, scorer=fuzz.ratio)
            if res2 and res2[1] > best_score:
                best_score = float(res2[1])
                best_official = known_items[res2[2]]

        if best_official is not None and best_score >= threshold:
            return best_official
        return None

    matched: Dict[str, Optional[int]] = {}  # official_name -> resolved qty (None = uncertain)
    unmatched: Dict[str, Tuple[str, Optional[int]]] = {}  # norm_key -> (display_name, qty)
    input_entries = 0
    fixed_count = 0

    def _merge_qty(existing: Optional[int], incoming: Optional[int]) -> Optional[int]:
        if existing is None:
            return incoming
        if incoming is None:
            return existing
        return max(existing, incoming)

    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        m = LINE_QTY_RE.match(line)
        if m:
            raw_name = m.group(1).strip()
            q_str = m.group(2)
            qty: Optional[int] = None if q_str == "?" else max(1, int(q_str))
        else:
            raw_name = line
            qty = 1

        cleaned = clean_item_name(raw_name)
        if not is_valid_item_name(cleaned):
            continue

        input_entries += 1
        official = match_official(cleaned)
        if official is not None:
            if official != raw_name:
                fixed_count += 1
            if official in matched:
                matched[official] = _merge_qty(matched[official], qty)
            else:
                matched[official] = qty
        else:
            if cleaned != raw_name:
                fixed_count += 1
            k = normalize_key(cleaned)
            if k in unmatched:
                prev_name, prev_qty = unmatched[k]
                unmatched[k] = (
                    InventoryAggregator._pick_better_name(prev_name, cleaned),
                    _merge_qty(prev_qty, qty),
                )
            else:
                unmatched[k] = (cleaned, qty)

    def _fmt_entry(name: str, qty: Optional[int]) -> str:
        if qty is None:
            return f"{name} x?"
        if qty > 1:
            return f"{name} x{qty}"
        return name

    matched_lines = [
        _fmt_entry(name, qty)
        for name, qty in sorted(matched.items(), key=lambda p: p[0].lower())
    ]
    unmatched_lines = [
        _fmt_entry(name, qty)
        for name, qty in sorted(unmatched.values(), key=lambda p: p[0].lower())
    ]

    sections: List[str] = []
    if matched_lines:
        sections.append("\n".join(matched_lines))
    if unmatched_lines:
        header = f"# Unmatched ({len(unmatched_lines)}) - review below:"
        sections.append(header + "\n" + "\n".join(unmatched_lines))

    total_items = len(matched) + len(unmatched)
    merged_dups = max(0, input_entries - total_items)

    return CleanupResult(
        formatted_text="\n\n".join(sections),
        total_items=total_items,
        matched_count=len(matched),
        unmatched_count=len(unmatched),
        fixed_count=fixed_count,
        merged_duplicates=merged_dups,
    )
