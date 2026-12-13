"""Spot a buff (Well Fed, the lure on the pole) by its icon in the game's buff bar.

The player picks the icon once from a grab of the game (Setup tab); the crop is saved as a PNG
in the data folder, with how far down the window it sat. Buffs come and go, so the icon moves
along its row, and the bar may wrap: it is looked for across the full width, in a band a few
icon heights above and below where it was picked. The crop is taken a little inside the
icon's edge, so the frame and the timer text under it, which change, are left out.
"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

from wowfish import paths
from wowfish.capture import Box

THRESHOLD = 0.8  # normalized correlation with the picked icon
BAND_ICONS = 3  # the band spans this many icon heights above and below the picked spot
INSET = 0.1  # each side of a picked box is pulled in by this share of its size
MIN_SIDE_PX = 8  # a pick smaller than this (after the inset) is refused
MIN_STD = 8.0  # a flat crop (one colour) matches anything; refused
NAMES = ("lure", "food")


def icon_path(name: str) -> Path:
    return paths.data_dir() / f"buff_{name}.png"


def crop_icon(frame: np.ndarray, box: Box) -> np.ndarray:
    """The part of `frame` inside `box` (x, y, w, h), pulled in by INSET. Raises ValueError
    with a plain message when the result is too small or too plain to recognize."""
    x, y, w, h = box
    dx, dy = round(w * INSET), round(h * INSET)
    x0, y0 = max(0, x + dx), max(0, y + dy)
    x1, y1 = min(frame.shape[1], x + w - dx), min(frame.shape[0], y + h - dy)
    if x1 - x0 < MIN_SIDE_PX or y1 - y0 < MIN_SIDE_PX:
        raise ValueError("draw the box around the whole icon; that one is too small")
    crop = np.ascontiguousarray(frame[y0:y1, x0:x1])
    if float(crop.std()) < MIN_STD:
        raise ValueError("that box is one flat colour; draw it around the buff's icon")
    return crop


def save_icon(name: str, crop: np.ndarray) -> Path:
    path = icon_path(name)
    ok, buf = cv2.imencode(".png", crop)
    if not ok:
        raise ValueError("cannot encode the icon as PNG")
    path.write_bytes(buf.tobytes())  # not cv2.imwrite: it fails on non-ASCII paths on Windows
    return path


def load_icon(name: str) -> np.ndarray | None:
    path = icon_path(name)
    if not path.exists():
        return None
    img = cv2.imdecode(np.fromfile(str(path), np.uint8), cv2.IMREAD_COLOR)
    return img


def delete_icon(name: str) -> None:
    icon_path(name).unlink(missing_ok=True)


class BuffIcon:
    def __init__(self, template: np.ndarray, y_frac: float) -> None:
        self.template = template
        self.y_frac = y_frac  # the icon's centre, as a share of the window height

    @classmethod
    def load(cls, name: str, y_frac: float) -> BuffIcon | None:
        """The saved icon for `name`, or None when none was picked (y_frac 0) or it is gone."""
        if y_frac <= 0:
            return None
        template = load_icon(name)
        return None if template is None else cls(template, y_frac)

    def band(self, width: int, height: int) -> Box:
        """Where to look, in window pixels: the full width, a few icon heights around the
        picked row."""
        th = self.template.shape[0]
        cy = round(self.y_frac * height)
        y0 = max(0, cy - BAND_ICONS * th)
        y1 = min(height, cy + BAND_ICONS * th)
        return (0, y0, width, max(1, y1 - y0))

    def score(self, crop: np.ndarray) -> float:
        th, tw = self.template.shape[:2]
        if crop.shape[0] < th or crop.shape[1] < tw:
            return -1.0
        res = cv2.matchTemplate(crop, self.template, cv2.TM_CCOEFF_NORMED)
        return float(np.nan_to_num(res, nan=-1.0).max())

    def seen(self, crop: np.ndarray) -> bool:
        return self.score(crop) >= THRESHOLD
