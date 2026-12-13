"""Spot a buff (Well Fed, the lure on the pole) by its icon in the game's buff bar.

The icons are always the same (cheese for Well Fed, a hook with a pink worm for the lure), so
they ship with wowfish, cut a little inside the icon's edge so the frame and the timer text
under it, which change, are left out. They are looked for across the top of the window at a
range of sizes, since UI scale and resolution change how big they are; once found, only that
size and the ones next to it are tried.
"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

from wowfish.capture import Box

THRESHOLD = 0.8  # normalized correlation with the shipped icon (found ~0.98, absent < 0.6)
REF_HEIGHT = 1836  # the game window's height in the shots the icons were cut from
SCALES = tuple(round(0.6 + 0.1 * i, 1) for i in range(9))  # x the height ratio: 0.6 to 1.4
TOP_SHARE = 0.35  # the icons are looked for in this top share of the window
MIN_SIDE_PX = 8  # sizes that would shrink an icon below this are skipped


def icon_path(name: str) -> Path:
    from wowfish.assets import asset_dir

    return asset_dir() / "buffs" / f"{name}.png"


class BuffIcon:
    def __init__(self, template: np.ndarray) -> None:
        self.template = template
        self._height = REF_HEIGHT  # the window height of the last band() call
        self._found: float | None = None  # the size (of SCALES) it was last found at

    @classmethod
    def load(cls, name: str) -> BuffIcon | None:
        """The shipped icon for "lure" or "food", or None if it is missing."""
        path = icon_path(name)
        if not path.exists():
            return None
        img = cv2.imdecode(np.fromfile(str(path), np.uint8), cv2.IMREAD_COLOR)
        return None if img is None else cls(img)

    def band(self, width: int, height: int) -> Box:
        """Where to look, in window pixels: the top of the window, full width."""
        self._height = height
        return (0, 0, width, max(1, round(height * TOP_SHARE)))

    def score(self, crop: np.ndarray) -> float:
        """Best score over the sizes the icon may have at this window height. Once found,
        only that size and its neighbours are tried: UI scale does not change while fishing,
        and the full sweep is slow."""
        if self._found is None:
            scales = SCALES
        else:
            i = SCALES.index(self._found)
            scales = SCALES[max(0, i - 1) : i + 2]
        ratio = self._height / REF_HEIGHT
        th, tw = self.template.shape[:2]
        best, best_s = -1.0, None
        for s in scales:
            size = (round(tw * s * ratio), round(th * s * ratio))
            if min(size) < MIN_SIDE_PX or crop.shape[0] < size[1] or crop.shape[1] < size[0]:
                continue
            tpl = cv2.resize(self.template, size, interpolation=cv2.INTER_AREA)
            res = cv2.matchTemplate(crop, tpl, cv2.TM_CCOEFF_NORMED)
            score = float(np.nan_to_num(res, nan=-1.0).max())
            if score > best:
                best, best_s = score, s
        if best >= THRESHOLD:
            self._found = best_s
        return best

    def seen(self, crop: np.ndarray) -> bool:
        return self.score(crop) >= THRESHOLD
