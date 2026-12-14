"""Spot a buff (Well Fed, the lure on the pole) by its icon in the game's buff bar.

The icons are always the same (cheese for Well Fed; a hook with a pink worm, or a glowing pink
orb, for the lures), so they ship with wowfish: `<name>.png` plus any `<name>-*.png` for other
items that give the same buff, cut a little inside the icon's edge so the frame and the timer text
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
# x the height ratio: 0.5 to 2.0 (a 1080p window can still show the icons ~45 px big)
SCALES = tuple(round(0.5 + 0.1 * i, 1) for i in range(16))
TOP_SHARE = 0.35  # the icons are looked for in this top share of the window
MIN_SIDE_PX = 8  # sizes that would shrink an icon below this are skipped
MATCH_SIDE_PX = 20  # icons bigger than twice this are matched on a crop shrunk to about this


def icon_path(name: str) -> Path:
    from wowfish.assets import asset_dir

    return asset_dir() / "buffs" / f"{name}.png"


def icon_paths(name: str) -> list[Path]:
    """The shipped icons for one buff: `<name>.png`, then any `<name>-*.png` variants."""
    main = icon_path(name)
    variants = sorted(main.parent.glob(f"{name}-*.png"))
    return ([main] if main.exists() else []) + variants


class BuffIcon:
    def __init__(self, templates: np.ndarray | list[np.ndarray]) -> None:
        self.templates = [templates] if isinstance(templates, np.ndarray) else list(templates)
        self._height = REF_HEIGHT  # the window height of the last band() call
        self._found: float | None = None  # the size (of SCALES) it was last found at

    @classmethod
    def load(cls, name: str) -> BuffIcon | None:
        """The shipped icons for "lure" or "food", or None if there are none."""
        imgs = [
            cv2.imdecode(np.fromfile(str(p), np.uint8), cv2.IMREAD_COLOR) for p in icon_paths(name)
        ]
        imgs = [i for i in imgs if i is not None]
        return cls(imgs) if imgs else None

    def band(self, width: int, height: int) -> Box:
        """Where to look, in window pixels: the top of the window, full width."""
        self._height = height
        return (0, 0, width, max(1, round(height * TOP_SHARE)))

    def score(self, crop: np.ndarray) -> float:
        """Best score over the icons and the sizes they may have at this window height. Once found,
        only that size and its neighbours are tried: UI scale does not change while fishing,
        and the full sweep is slow."""
        if self._found is None:
            scales = SCALES
        else:
            i = SCALES.index(self._found)
            scales = SCALES[max(0, i - 1) : i + 2]
        ratio = self._height / REF_HEIGHT
        best, best_s = -1.0, None
        shrunk: dict[int, np.ndarray] = {1: crop}  # the crop shrunk k times, for big sizes
        for template in self.templates:
            th, tw = template.shape[:2]
            for s in scales:
                size = (round(tw * s * ratio), round(th * s * ratio))
                if min(size) < MIN_SIDE_PX or crop.shape[0] < size[1] or crop.shape[1] < size[0]:
                    continue
                # Big icons are matched on a shrunk crop: as sure, and many times faster.
                k = max(1, min(size) // MATCH_SIDE_PX)
                if k not in shrunk:
                    shrunk[k] = cv2.resize(
                        crop, (crop.shape[1] // k, crop.shape[0] // k), interpolation=cv2.INTER_AREA
                    )
                tpl = cv2.resize(
                    template, (size[0] // k, size[1] // k), interpolation=cv2.INTER_AREA
                )
                res = cv2.matchTemplate(shrunk[k], tpl, cv2.TM_CCOEFF_NORMED)
                score = float(np.nan_to_num(res, nan=-1.0).max())
                if score > best:
                    best, best_s = score, s
        if best >= THRESHOLD:
            self._found = best_s
        return best

    def seen(self, crop: np.ndarray) -> bool:
        return self.score(crop) >= THRESHOLD
