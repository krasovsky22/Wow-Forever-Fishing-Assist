"""A window for picking a buff's icon out of a grab of the game, in two drags: a rough box
on the whole window (shrunk to fit), then a tight box on that spot, enlarged."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import cv2
import numpy as np

from wowfish.capture import Box
from wowfish.gui import image, theme

FIT = (1200, 680)  # the whole-window view is shrunk to fit in this
ZOOM_FIT = 560  # the close-up is enlarged to about this size
ZOOM_PAD = 0.5  # the close-up shows the rough box plus this share of its size on each side
MIN_DRAG_PX = 4

STEP1 = (
    "1/2: drag a box around the buff's icon (Well Fed for food, the fishing pole's enchant "
    "for the lure). Roughly is fine."
)
STEP2 = "2/2: now drag a tight box around just the icon, without its timer text."


def fit_scale(w: int, h: int, max_w: int, max_h: int) -> float:
    return min(max_w / w, max_h / h)


def view_to_frame(box: Box, scale: float, origin: tuple[int, int] = (0, 0)) -> Box:
    """A box drawn on a view shown at `scale`, whose top-left is `origin` in the frame, in
    frame pixels."""
    x, y, w, h = box
    return (
        origin[0] + round(x / scale), origin[1] + round(y / scale),
        max(1, round(w / scale)), max(1, round(h / scale)),
    )  # fmt: skip


def zoom_region(box: Box, frame_w: int, frame_h: int) -> Box:
    """The part of the frame the close-up shows around a rough box."""
    x, y, w, h = box
    px, py = round(w * ZOOM_PAD), round(h * ZOOM_PAD)
    x0, y0 = max(0, x - px), max(0, y - py)
    x1, y1 = min(frame_w, x + w + px), min(frame_h, y + h + py)
    return (x0, y0, max(1, x1 - x0), max(1, y1 - y0))


class IconPicker:
    def __init__(
        self, parent: Any, frame: np.ndarray, title: str, on_pick: Callable[[Box], str | None]
    ) -> None:
        """`on_pick` gets the box in frame pixels; it returns an error to show (the window
        stays open for another try) or None (the window closes)."""
        import tkinter as tk

        import ttkbootstrap as tb

        self.frame = frame
        self.on_pick = on_pick
        self.win = tb.Toplevel(title=title)
        self.win.transient(parent.winfo_toplevel())
        self.note = tb.Label(self.win, text=STEP1, wraplength=FIT[0], justify="left")
        self.note.pack(anchor="w", padx=12, pady=(12, 6))
        self.canvas = tk.Canvas(self.win, highlightthickness=0, background=theme.BG, cursor="cross")
        self.canvas.pack(padx=12)
        row = tb.Frame(self.win)
        row.pack(fill="x", padx=12, pady=12)
        tb.Button(row, text="Cancel", command=self.win.destroy, bootstyle="secondary").pack(
            side="right"
        )
        self.back = tb.Button(row, text="Back", command=self._whole, bootstyle="secondary")
        self.back.pack(side="right", padx=(0, 8))
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self._start: tuple[int, int] | None = None
        self._rect: int | None = None
        self._photo: Any = None
        self._whole()
        self.win.grab_set()

    # -- the two views ------------------------------------------------------------------------

    def _whole(self) -> None:
        h, w = self.frame.shape[:2]
        self._show((0, 0, w, h), min(1.0, fit_scale(w, h, *FIT)), cv2.INTER_AREA)
        self._stage = 1
        self.note.configure(text=STEP1)
        self.back.configure(state="disabled")

    def _close_up(self, rough: Box) -> None:
        h, w = self.frame.shape[:2]
        region = zoom_region(rough, w, h)
        scale = max(1.0, fit_scale(region[2], region[3], ZOOM_FIT, ZOOM_FIT))
        self._show(region, scale, cv2.INTER_NEAREST)
        self._stage = 2
        self.note.configure(text=STEP2)
        self.back.configure(state="normal")

    def _show(self, region: Box, scale: float, interp: int) -> None:
        x, y, w, h = region
        part = self.frame[y : y + h, x : x + w]
        view = cv2.resize(part, (max(1, round(w * scale)), max(1, round(h * scale))),
                          interpolation=interp)  # fmt: skip
        self._origin, self._scale = (x, y), scale
        self._photo = image.photo_from_png(image.bgr_to_png_bytes(view))
        self.canvas.delete("all")
        self.canvas.configure(width=view.shape[1], height=view.shape[0])
        self.canvas.create_image(0, 0, anchor="nw", image=self._photo)
        self._rect = None

    # -- dragging -----------------------------------------------------------------------------

    def _press(self, e: Any) -> None:
        self._start = (e.x, e.y)
        if self._rect is not None:
            self.canvas.delete(self._rect)
        self._rect = self.canvas.create_rectangle(e.x, e.y, e.x, e.y, outline=theme.GOLD, width=2)

    def _drag(self, e: Any) -> None:
        if self._start is not None and self._rect is not None:
            self.canvas.coords(self._rect, *self._start, e.x, e.y)

    def _release(self, e: Any) -> None:
        if self._start is None:
            return
        (x0, y0), (x1, y1) = self._start, (e.x, e.y)
        self._start = None
        x0, x1 = sorted((max(0, x0), max(0, x1)))
        y0, y1 = sorted((max(0, y0), max(0, y1)))
        if x1 - x0 < MIN_DRAG_PX or y1 - y0 < MIN_DRAG_PX:
            return
        box = view_to_frame((x0, y0, x1 - x0, y1 - y0), self._scale, self._origin)
        if self._stage == 1:
            self._close_up(box)
            return
        problem = self.on_pick(box)
        if problem:
            self.note.configure(text=f"{problem}. {STEP2}")
            return
        self.win.destroy()
