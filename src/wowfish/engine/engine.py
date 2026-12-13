"""The fishing loop. One `step()` per iteration; every collaborator is injectable."""

from __future__ import annotations

import math
import queue
import random
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from loguru import logger

from wowfish.audio import AudioChunk
from wowfish.audio._threaded import ThreadedSource
from wowfish.capture import (
    Box,
    WindowRef,
    find_window,
    get_capturer,
    linux_hyprland,
    linux_x11,
    macos,
)
from wowfish.config import Config
from wowfish.engine import events as ev
from wowfish.engine.behavior import Behavior
from wowfish.engine.state import State
from wowfish.vision.matcher import IconMatch
from wowfish.vision.region import Region
from wowfish.vision.search import IconSearch

UNFOCUSED = "World of Warcraft is not the focused window; click into the game"
THUMB_WIDTH = 480
AUDIO_BLOCK = 1024
AUDIO_MAX_S = 2.0  # never read more than this at once; the device buffer may drop older audio
STATS_EVERY_S = 10.0
LISTEN_EVERY_S = 2.0  # while waiting for the splash, say what is heard this often
SCORES_EVERY_S = 0.1  # ...and send each clip's peak score this often, for the GUI's graph
SLEEP_SLICE_S = 0.1
RESWEEP_AFTER_TIMEOUTS = 2  # icon timeouts in a row before the next cast measures the icon again
JUMP_LANDING_S = (1.0, 1.5)  # Fishing cannot be cast mid-air; wait this long after a jump
QUIT_WAIT_S = 30.0  # away from an inn, /quit counts down 20 s before the game closes
QUIT_TRIES = 3  # quit key presses before giving up on closing the game
BUSY = (State.CASTING, State.WAIT_BITE, State.INTERACT)  # a cast in hand
IGNORE_PAD = 1.5  # an ignored spot is masked this many icon sizes either side of its centre
MIN_IGNORE_HALF_PX = 24
UI_SAME_SPOT_PX = 2  # a UI gear matches on the same pixel each time; a bobber never lands twice
UI_SCAN_MAX = 3  # gear-like matches looked for on screen before each cast
BUFF_TRIES = 3  # with a picked icon: key presses before giving up on a buff until its next time
BUFF_POLL_S = 0.5  # while eating or putting on the lure, look for the buff's icon this often
BUFF_SETTLE_S = 0.5  # after the icon shows, so the cast does not land on the buff's last frame
LATE_INTERACT_S = 1.5  # a bite heard just before a pause is still worth Interact this long after


class FishingEngine:
    def __init__(
        self,
        cfg: Config,
        window: WindowRef,
        *,
        capturer: Any,
        input_device: Any,
        audio_source: Any,
        detector: Any,
        matcher: Any = None,
        matcher_factory: Callable[[int], Any] | None = None,
        calibrate: Callable[..., Any] | None = None,
        on_calibrated: Callable[[Any], None] | None = None,
        find_window: Callable[..., WindowRef | None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
        session_s: float | None = None,
        box_interval_s: float = 0.25,
        lost_after: int = 3,
        catch_popup: Any = None,
        buff_icons: dict[str, Any] | None = None,
    ) -> None:
        self.cfg = cfg
        self.window = window
        self.capturer = capturer
        self.input = input_device
        self.audio = audio_source
        self.detector = detector
        self._matcher_factory = matcher_factory or (lambda size: matcher)
        self._calibrate = calibrate or _real_calibrate
        self._on_calibrated = on_calibrated or (lambda cal: None)
        self._find_window = find_window
        self.threshold = cfg.vision.icon_threshold
        # The saved size (if any) is only a first guess: every run measures the icon on its
        # first cast, since resolution and UI scale change the icon's size on screen.
        self.matcher = matcher if matcher is not None else None
        if self.matcher is None and cfg.vision.icon_size_px > 0:
            self.matcher = self._matcher_factory(cfg.vision.icon_size_px)
        self.search = IconSearch(self.matcher, self.threshold) if self.matcher else None
        self._sweeping = True
        self._icon_timeouts = 0
        self._clock = clock
        self._sleep = sleep
        self._rng = rng or random.Random()
        self.behavior = Behavior(cfg.behavior, cfg.run.key_hold_ms, self._rng)
        self.session_s = cfg.game.session_minutes * 60.0 if session_s is None else session_s
        self.box_interval_s = box_interval_s
        self.lost_after = lost_after
        self.popup = catch_popup if catch_popup is not None else _real_popup(cfg)
        self._popup_before = False  # the popup was already up when Interact was pressed

        self.events: queue.Queue[ev.Event] = queue.Queue()
        self.state = State.IDLE
        self.stats = ev.Stats(0.0)
        self.started: float | None = None
        self._stop = False
        self._resume_state = State.IDLE
        self._t_cast = 0.0  # the cast key press: the hard limit on this cast counts from here
        self._t_look = 0.0  # when the icon search started; shifted by pauses, unlike _t_cast
        self._t_interact = 0.0
        self._paused_at: float | None = None
        self._precast_spots: list[tuple[int, int, int]] = []  # matches before the last cast
        self._ui_gears: list[tuple[int, int, int]] = []  # (x, y, half size): masked for good
        self._pending_bite: tuple[float, Any] | None = None  # (heard at, bite) before a pause
        self._icon_xy: tuple[int, int] | None = None
        self._icon_size = 0
        self._misses = 0
        self._last_box_grab = -math.inf
        self._last_audio: float | None = None
        self._audio_frames = 0
        self._last_stats = 0.0
        self._last_listen = 0.0
        self._last_scores_sent = 0.0
        self._best_heard: tuple[str, float] = ("", -1.0)  # best clip score since the icon was found
        self._buff_due: dict[str, float] = {}  # "lure"/"food": when to press/look again
        # "lure"/"food" -> the buff's picked icon (vision.buff_icon.BuffIcon), or None: by timer
        self._buff_icons = buff_icons if buff_icons is not None else _real_buff_icons(cfg)

    # -- public ------------------------------------------------------------------------------

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        self.capturer.open(self.window)
        try:
            with self.audio:
                while self.state is not State.STOPPED:
                    self.step()
        finally:
            self.capturer.close()
            close_input = getattr(self.input, "close", None)  # e.g. a Wayland virtual keyboard
            if close_input is not None:
                close_input()

    def step(self) -> None:
        if self.state is State.STOPPED:
            return
        now = self._clock()
        if self.started is None:
            self.started = now
            self._last_audio = now
            self.behavior.start(now)
        if self._stop:
            self._finish("user")
            return
        if self._time_up() and not (self.cfg.game.quit_key and self.state in BUSY):
            # with a quit key, the cast in hand finishes first (no new one starts): the quit
            # comes between casts, not mid-cast or while looting
            self._quit_game()
            self._finish("user" if self._stop else "session limit")
            return
        try:
            self._step(now)
        except Exception as e:  # a collaborator broke; say so and stop rather than spin
            self._emit(ev.Error(self._t(), f"{type(e).__name__}: {e}"))
            self._finish("error")

    # -- the loop body -----------------------------------------------------------------------

    def _step(self, now: float) -> None:
        focused = self.input.is_game_focused(self.window)
        if focused is False:
            if self.state is not State.PAUSED:
                self._pause(now)
            self._drain_audio(now)
            self._sleep(SLEEP_SLICE_S)
            return
        if self.state is State.PAUSED and self._resume(now):
            return

        chunks = self._drain_audio(now)
        bites = []
        if self.state is State.WAIT_BITE:
            for chunk in chunks:
                bites.extend(self.detector.feed(chunk))
            self._note_scores()
            self._send_scores(now, flush=bool(bites))  # flush so the graph gets the bite's peak

        if not bites and self._cast_overdue(now):  # a bite heard in this same pass still wins
            self._recast_overdue()
            return

        if self.state is State.IDLE:
            self._cast(now)
        elif self.state is State.CASTING:
            self._acquire(now)
        elif self.state is State.WAIT_BITE:
            self._wait_bite(now, bites)
        elif self.state is State.INTERACT:
            self._after_interact(now)
        self._maybe_stats(now)

    def _pause(self, now: float) -> None:
        self._resume_state = self.state
        self._paused_at = now
        self.state = State.PAUSED
        self._emit(ev.Paused(self._t(), UNFOCUSED))

    def _resume(self, now: float) -> bool:
        """Leave PAUSED for the state it interrupted; True when this pass is used up.

        The game's cast went on while the bot was paused, so its hard limit (from _t_cast) is
        not moved: a cast that ran out meanwhile is recast at once. The bot's own waits (the
        icon search, the loot) are moved by the pause, so they are not cut short by it.
        """
        paused_for = max(0.0, now - (self._paused_at if self._paused_at is not None else now))
        self._paused_at = None
        pending, self._pending_bite = self._pending_bite, None
        self.state = self._resume_state
        self._emit(ev.Resumed(self._t(), self.state))
        if self.state not in BUSY:
            return False
        if self._cast_overdue(now):
            self._recast_overdue(while_paused=True)
            return True
        self._t_look += paused_for
        self._t_interact += paused_for
        if pending is not None and now - pending[0] <= LATE_INTERACT_S:
            self._interact(pending[1])
            return True
        return False

    def _cast_limit(self, state: State) -> float:
        """Seconds from the cast key press after which this cast is given up and recast. A loot
        under way gets loot_timeout_s more, so a bite heard at the last moment still lands."""
        limit = self.cfg.run.cast_timeout_s
        return limit + self.cfg.run.loot_timeout_s if state is State.INTERACT else limit

    def _cast_overdue(self, now: float) -> bool:
        return self.state in BUSY and now - self._t_cast > self._cast_limit(self.state)

    def _recast_overdue(self, *, while_paused: bool = False) -> None:
        limit = self.cfg.run.cast_timeout_s
        what = "bite" if self.state is State.WAIT_BITE else "cast"
        clip, score = self._best_heard
        detail = f"best match {score:.2f} ({clip})" if clip else "nothing matched"
        if while_paused:
            detail = f"the cast ran out while the game was not focused; {detail}"
        self._emit(ev.Timeout(self._t(), what, limit, detail))
        did = "The cast ran out while paused" if while_paused else f"No catch within {limit:g} s"
        self._miss(did)

    def _cast(self, now: float) -> None:
        if self._find_window is not None:
            found = self._find_window("World of Warcraft")
            if found is not None and (found.width, found.height) != (
                self.window.width,
                self.window.height,
            ):
                self._sweeping = True  # the window changed size: measure the icon again
            if found is not None:
                self.window = found
        if self._refresh_buffs():
            return  # the next step stops or pauses before anything else is pressed
        now = self._clock()
        if self.behavior.jump():
            self._press(self.cfg.behavior.jump_key, "jump")
            self._wait(self._rng.uniform(*JUMP_LANDING_S))
            if self._stop or self.input.is_game_focused(self.window) is False:
                return  # the next step stops or pauses before anything else is pressed
            now = self._clock()
        key = self.cfg.game.cast_key
        self._scan_for_ui_gears()
        clear = getattr(self.audio, "clear", None)
        if clear is not None:  # a pause, break, or jump left audio queued; hear this cast live
            clear()
        self._press(key, "cast")
        self.stats = ev.Stats(
            self._t(), self.stats.casts + 1, self.stats.catches, self.stats.misses,
            self.stats.bites_heard, self._elapsed(),
        )  # fmt: skip
        self._t_cast = self._t_look = now
        if self.search is not None:
            self.search.reset()
        limit = self.cfg.run.icon_timeout_s
        self._change(
            State.CASTING,
            f"Pressed {key} to cast",
            f"Looking for the interact icon over the bobber for up to {limit:g} s",
        )

    def _refresh_buffs(self) -> bool:
        """Before a cast, put the lure on and eat when their buff has run out; the lure goes
        first, since using it would stand the character up mid-meal.

        With a picked icon, "run out" is "its icon is not in the buff bar": the key is pressed
        and the bot waits until the icon shows (at most *_wait_s), pressing again up to
        BUFF_TRIES times; if it never shows (out of food, in combat...) fishing goes on and the
        buff is tried again after *_minutes. Without an icon it goes by the clock: pressed on
        the first cast, then every *_minutes, each time waiting out *_wait_s. The buff runs on
        in the game while the bot pauses or rests, so the clock counts those too.

        True when Stop or lost focus cut this short."""
        b = self.cfg.buffs
        pressed = False
        for name, on, key, minutes, wait_s, doing in (
            ("lure", b.lure_on, b.lure_key, b.lure_minutes, b.lure_wait_s, "put on the lure"),
            ("food", b.food_on, b.food_key, b.food_minutes, b.food_wait_s, "eat"),
        ):
            now = self._clock()
            if not on or not key or now < self._buff_due.get(name, -math.inf):
                continue
            icon = self._buff_icons.get(name)
            if icon is not None and self._buff_seen(icon) is not False:
                continue  # up, or the look failed: never eat or use a lure for nothing
            tries = BUFF_TRIES if icon is not None else 1
            for attempt in range(1, tries + 1):
                if self._stop or self.input.is_game_focused(self.window) is False:
                    return True
                self._press(key, name)
                pressed = True
                pressed_at = self._clock()
                try_note = f" (try {attempt} of {tries})" if attempt > 1 else ""
                if icon is None:
                    self._buff_due[name] = pressed_at + minutes * 60.0
                    self._change(
                        State.IDLE,
                        f"Pressed {key} to {doing}",
                        f"Casting in {wait_s:g} s; again in {minutes:g} min",
                    )
                    self._wait(wait_s)
                    break
                self._change(
                    State.IDLE,
                    f"Pressed {key} to {doing}{try_note}",
                    f"Waiting up to {wait_s:g} s for its buff to show",
                )
                if self._wait_for_buff(icon, wait_s):
                    took = self._clock() - pressed_at
                    self._change(State.IDLE, f"The {name} buff is up after {took:.0f} s", "Casting")
                    break
                if self._stop:
                    return True
            else:
                self._buff_due[name] = self._clock() + minutes * 60.0
                self._emit(ev.BuffFailed(self._t(), name, key, tries, minutes))
        return pressed and (self._stop or self.input.is_game_focused(self.window) is False)

    def _buff_seen(self, icon: Any) -> bool | None:
        """Whether the buff's icon is in the buff bar; None when the grab failed."""
        try:
            return bool(
                icon.seen(self.capturer.grab(icon.band(self.window.width, self.window.height)))
            )
        except Exception as e:
            logger.debug(f"buff icon check failed: {e}")
            return None

    def _wait_for_buff(self, icon: Any, wait_s: float) -> bool:
        """Wait up to `wait_s` for the buff's icon to show; True as soon as it does."""
        deadline = self._clock() + wait_s
        while not self._stop:
            self._wait(min(BUFF_POLL_S, max(0.0, deadline - self._clock())))
            if self._stop:
                return False
            if self._buff_seen(icon) is True:
                self._wait(BUFF_SETTLE_S)
                return True
            if self._clock() >= deadline:
                return False
        return False

    def _acquire(self, now: float) -> None:
        frame = self.capturer.grab()
        masked = self._mask_ui_gears(frame)
        if self.search is not None:  # fast path: the saved or last measured size
            _, m = self.search.step(masked)
            if m.accepted(self.threshold):
                self._icon_timeouts = 0
                self._sweeping = False
                self._found(frame, m)
                return
        if self._sweeping or self.search is None:
            cal = self._calibrate(masked, match_width=self.cfg.vision.match_width)
            if cal.valid:
                self._use_calibration(cal)
                self._icon_timeouts = 0
                self._found(frame, IconMatch(cal.score, cal.x, cal.y, cal.icon_size_px, cal.gold))
                return
        if now - self._t_look > self.cfg.run.icon_timeout_s:
            self._emit(ev.Timeout(self._t(), "icon", self.cfg.run.icon_timeout_s))
            self._icon_timeouts += 1
            if self._icon_timeouts >= RESWEEP_AFTER_TIMEOUTS:
                self._sweeping = True
            self._miss("No interact icon over the bobber")

    def _scan_for_ui_gears(self) -> None:
        """Before a cast, note every gear-like match on screen. One that sits on the same pixel
        before two casts in a row is part of the UI (a minimap button, an addon icon): bobbers
        land somewhere new each cast, and an old one vanishes when the next cast starts. Such
        spots are masked out of the icon search for the rest of the session."""
        if self.matcher is None:
            return
        frame = self._mask_ui_gears(self.capturer.grab())
        w = frame.shape[1]
        spots: list[tuple[int, int, int]] = []
        for _ in range(UI_SCAN_MAX):
            m = self.matcher.match(frame, full_width=w)
            if not m.accepted(self.threshold):
                break
            half = max(int(m.size * IGNORE_PAD), MIN_IGNORE_HALF_PX)
            spots.append((m.x, m.y, half))
            frame = _black_out(frame, m.x, m.y, half)
        for x, y, half in spots:
            again = any(
                abs(x - px) <= UI_SAME_SPOT_PX and abs(y - py) <= UI_SAME_SPOT_PX
                for px, py, _ in self._precast_spots
            )
            if again:
                self._ui_gears.append((x, y, half))
                self._emit(ev.IconIgnored(self._t(), (x, y), self.threshold))
        self._precast_spots = [s for s in spots if s not in self._ui_gears]

    def _mask_ui_gears(self, frame: np.ndarray) -> np.ndarray:
        """`frame` with every known UI gear painted black (black is never gold)."""
        for x, y, half in self._ui_gears:
            frame = _black_out(frame, x, y, half)
        return frame

    def _use_calibration(self, cal: Any) -> None:
        self.matcher = self._matcher_factory(cal.icon_size_px)
        self.threshold = cal.suggested_threshold()
        self.search = IconSearch(self.matcher, self.threshold)
        self._sweeping = False
        self._emit(ev.Calibrated(self._t(), int(cal.icon_size_px), float(cal.score)))
        self._on_calibrated(cal)

    def _found(self, frame: np.ndarray, m: Any) -> None:
        self._icon_xy = (m.x, m.y)
        self._icon_size = m.size
        self._misses = 0
        self._last_box_grab = self._clock()  # the full frame just confirmed it; look again later
        thumb, box = _thumbnail(frame, m.x, m.y, m.size)
        self._emit(ev.IconFound(self._t(), thumb, box, float(m.score), int(m.size), (m.x, m.y)))
        self.detector.reset()
        self._best_heard = ("", -1.0)
        self._last_listen = self._last_scores_sent = self._clock()
        self._change(
            State.WAIT_BITE,
            f"Found the bobber at ({m.x}, {m.y})",
            f"Waiting for a splash; will press {self.cfg.game.interact_key} when I hear one",
        )

    def _wait_bite(self, now: float, bites: list[Any]) -> None:
        if bites:
            bite = bites[0]
            self.stats = ev.Stats(
                self._t(), self.stats.casts, self.stats.catches, self.stats.misses,
                self.stats.bites_heard + 1, self._elapsed(),
            )  # fmt: skip
            self._emit(ev.BiteHeard(self._t(), bite.clip, float(bite.score)))
            if self.behavior.skip_bite():
                self._miss("Let this bite go on purpose")
                return
            self._wait(self.behavior.reaction_s())
            if self._stop:
                return
            if self.input.is_game_focused(self.window) is False:
                self._pause(self._clock())  # Interact on resume if focus comes back quickly
                self._pending_bite = (self._clock(), bite)
                return
            self._interact(bite)
            return
        seen = self._track(now)
        if seen is False and self._misses >= self.lost_after:
            self._emit(ev.IconLost(self._t()))
            self._miss("Lost sight of the bobber")
        # no splash for too long: _step's hard limit on the cast (run.cast_timeout_s) recasts

    def _interact(self, bite: Any) -> None:
        key = self.cfg.game.interact_key
        # A popup still up from the last fish must not count this one as caught.
        self._popup_before = self._popup_shows(ignore_before=True)
        self._press(key, "bite")
        self._t_interact = self._clock()
        self._last_box_grab = -math.inf
        self._change(
            State.INTERACT,
            f"Heard the splash ({bite.score:.2f}), pressed {key}",
            "Waiting for the bobber to go away so Auto Loot can finish",
        )

    def _after_interact(self, now: float) -> None:
        seen = self._track(now)
        popup = seen is True and self._popup_shows()
        if seen is False or popup:
            self.stats = ev.Stats(
                self._t(), self.stats.casts, self.stats.catches + 1, self.stats.misses,
                self.stats.bites_heard, self._elapsed(),
            )  # fmt: skip
            self._emit(ev.Caught(self._t(), by_popup=popup))
            self._pause_then_idle(
                "Caught a fish; the catch popup showed" if popup
                else "Caught something; the bobber is gone"
            )  # fmt: skip
            return
        if now - self._t_interact > self.cfg.run.loot_timeout_s:
            self._emit(ev.Timeout(self._t(), "loot", self.cfg.run.loot_timeout_s))
            self._miss("The bobber did not go away after Interact")

    # -- helpers -----------------------------------------------------------------------------

    def _popup_shows(self, *, ignore_before: bool = False) -> bool:
        """True when the game's "YOUR CATCH" popup is on screen (and was not already up when
        Interact was pressed). Never raises: a failed look is just "not seen"."""
        if self.popup is None or (self._popup_before and not ignore_before):
            return False
        try:
            return bool(self.popup.seen(self.capturer.grab()))
        except Exception as e:  # a capture hiccup must not stop the run
            logger.debug(f"catch popup check failed: {e}")
            return False

    def _track(self, now: float) -> bool | None:
        """Grab the box around the icon (at most every box_interval_s) and look for it there.

        True = seen, False = not seen (misses counted), None = not time to look yet.
        """
        if now - self._last_box_grab < self.box_interval_s or self._icon_xy is None:
            return None
        self._last_box_grab = now
        x, y = self._icon_xy
        w, h = self.window.width, self.window.height
        x0, y0, x1, y1 = Region.around(x, y, w, h, 0.10).to_box(w, h)
        box: Box = (x0, y0, x1 - x0, y1 - y0)
        crop = self.capturer.grab(box)
        m = self.matcher.match(crop, full_width=w)
        if m.accepted(self.threshold):
            self._icon_xy = (x0 + m.x, y0 + m.y)
            self._misses = 0
            return True
        self._misses += 1
        return False

    def _time_up(self) -> bool:
        return self.session_s != 0 and self._elapsed() >= self.session_s

    def _quit_game(self) -> None:
        """Press the key of the player's /quit macro, if one is set, and wait for the game
        window to close; press it again while the window stays, QUIT_TRIES times in all."""
        key, find = self.cfg.game.quit_key, self._find_window
        if not key:
            return
        try:
            for _ in range(QUIT_TRIES):
                if self.input.is_game_focused(self.window) is False:
                    self._emit(
                        ev.Error(
                            self._t(), "time is up, but the game is not focused; left it running"
                        )
                    )
                    return
                self._press(key, "quit")
                if find is None:
                    return  # nothing to watch the window with
                self._change(
                    State.IDLE,
                    f"Time is up; pressed {key} to quit the game",
                    f"Waiting up to {QUIT_WAIT_S:g} s for the game to close",
                )
                if self._wait_for_game_to_close(find):
                    self._change(State.IDLE, "The game closed", "Stopping")
                    return
                if self._stop:
                    return
            self._emit(
                ev.Error(
                    self._t(),
                    f"pressed {key} {QUIT_TRIES} times, but the game is still open; "
                    "is the /quit macro on that key?",
                )
            )
        except Exception as e:
            self._emit(ev.Error(self._t(), f"could not quit the game: {type(e).__name__}: {e}"))

    def _wait_for_game_to_close(self, find: Callable[..., WindowRef | None]) -> bool:
        """Look for the game window every second for up to QUIT_WAIT_S; True once it is gone."""
        deadline = self._clock() + QUIT_WAIT_S
        while not self._stop:
            found = find("World of Warcraft")
            if found is None or (found.handle, found.pid) != (self.window.handle, self.window.pid):
                return True  # nothing left, or only another window with the title
            if self._clock() >= deadline:
                return False
            self._wait(1.0)
        return False

    def _press(self, key: str, why: str) -> None:
        self.input.press_key(key, self.behavior.hold_s())
        self._emit(ev.KeyPressed(self._t(), key, why))

    def _miss(self, did: str) -> None:
        self.stats = ev.Stats(
            self._t(), self.stats.casts, self.stats.catches, self.stats.misses + 1,
            self.stats.bites_heard, self._elapsed(),
        )  # fmt: skip
        self._pause_then_idle(did)

    def _pause_then_idle(self, did: str) -> None:
        pause = self._rng.uniform(self.cfg.run.pause_min_s, self.cfg.run.pause_max_s)
        rest = self.behavior.break_s(self._clock())
        if rest > 0 and self.session_s != 0:  # a break never outlasts the session
            rest = min(rest, max(0.0, self.session_s - self._elapsed()))
        if self._time_up():
            nxt = "Time is up; quitting the game" if self.cfg.game.quit_key else "Time is up"
        elif rest > 0:
            nxt = f"Taking a {rest / 60:.1f} min break, then casting again"
        else:
            nxt = f"Casting again in {pause:.1f} s"
        self._change(State.IDLE, did, nxt)
        self._icon_xy = None
        self._wait(rest + pause)

    def _wait(self, seconds: float) -> None:
        """Sleep in short slices so Stop still ends the run promptly."""
        remaining = seconds
        while remaining > 0 and not self._stop:
            step = min(SLEEP_SLICE_S, remaining)
            self._sleep(step)
            remaining -= step

    def _drain_audio(self, now: float) -> list[AudioChunk]:
        rate = self.audio.sample_rate
        last = self._last_audio if self._last_audio is not None else now
        n = int((now - last) * rate)
        n = max(AUDIO_BLOCK, min(n, int(AUDIO_MAX_S * rate)))
        self._last_audio = now
        samples = self.audio.read(n)
        self._audio_frames += len(samples)
        return [AudioChunk(samples, rate, self._audio_frames / rate)]

    def _change(self, state: State, did: str, nxt: str) -> None:
        self.state = state
        self._emit(ev.StateChanged(self._t(), state, did, nxt))
        self._emit_stats()

    def _note_scores(self) -> None:
        best = getattr(self.detector, "best_heard", None)
        if best is not None and best.score > self._best_heard[1]:
            self._best_heard = (best.name, float(best.score))

    def _bite_threshold(self) -> float:
        return float(getattr(self.detector, "threshold", self.cfg.audio.bite_threshold))

    def _send_scores(self, now: float, *, flush: bool) -> None:
        take = getattr(self.detector, "take_peaks", None)
        if take is None or not (flush or now - self._last_scores_sent >= SCORES_EVERY_S):
            return
        self._last_scores_sent = now
        self._emit(ev.Scores(self._t(), take(), self._bite_threshold()))

    def _maybe_stats(self, now: float) -> None:
        if self.state is not State.WAIT_BITE:
            return
        if now - self._last_listen >= LISTEN_EVERY_S:
            self._last_listen = now
            clip, score = self._best_heard
            self._emit(ev.Listening(self._t(), clip, score, self._bite_threshold()))
        if now - self._last_stats >= STATS_EVERY_S:
            self._emit_stats()

    def _emit_stats(self) -> None:
        self._last_stats = self._clock()
        self.stats = ev.Stats(
            self._t(), self.stats.casts, self.stats.catches, self.stats.misses,
            self.stats.bites_heard, self._elapsed(),
        )  # fmt: skip
        self._emit(self.stats)

    def _finish(self, reason: str) -> None:
        if self.state is State.STOPPED:
            return
        self._emit_stats()
        self.state = State.STOPPED
        self._emit(ev.Stopped(self._t(), reason))

    def _emit(self, event: ev.Event) -> None:
        self.events.put(event)

    def _elapsed(self) -> float:
        return 0.0 if self.started is None else self._clock() - self.started

    def _t(self) -> float:
        return self._elapsed()


def _real_buff_icons(cfg: Config) -> dict[str, Any]:
    from wowfish.vision.buff_icon import BuffIcon

    return {
        "lure": BuffIcon.load("lure", cfg.buffs.lure_icon_y),
        "food": BuffIcon.load("food", cfg.buffs.food_icon_y),
    }


def _thumbnail(frame: np.ndarray, x: int, y: int, size: int) -> tuple[np.ndarray, Box]:
    h, w = frame.shape[:2]
    scale = min(1.0, THUMB_WIDTH / w)
    if scale < 1.0:
        thumb = cv2.resize(
            frame, (round(w * scale), round(h * scale)), interpolation=cv2.INTER_AREA
        )
    else:
        thumb = frame.copy()
    side = max(2, round(size * scale))
    bx = max(0, round(x * scale - side / 2))
    by = max(0, round(y * scale - side / 2))
    return thumb, (bx, by, side, side)


def unsupported_platform() -> str:
    """Why the bot cannot run here, or "" when it can (Linux X11/Xwayland/Hyprland, Windows,
    macOS)."""
    import os
    import sys

    if sys.platform == "win32" or macos() or linux_x11() or linux_hyprland():
        return ""
    if sys.platform == "linux" and not os.environ.get("DISPLAY"):
        return (
            "DISPLAY is not set; the bot needs X11, Xwayland, or Hyprland "
            "(log into a session with one)"
        )
    return (
        "the bot is not supported yet on this platform "
        "(Linux X11/Xwayland/Hyprland, Windows, and macOS only)"
    )


def missing_permissions(request: bool = False) -> list[str]:
    """The macOS privacy permissions the bot still lacks, in plain words; empty elsewhere.

    `request` also asks macOS for them, which shows its prompt the first time.
    """
    if not macos():
        return []
    from wowfish.capture._quartz import screen_capture_available
    from wowfish.errors import NotSupported
    from wowfish.input._quartz import accessibility_available

    missing: list[str] = []
    for check in (screen_capture_available, accessibility_available):
        try:
            ok, detail = check(request)
        except NotSupported as e:
            ok, detail = False, str(e)
        if not ok:
            missing.append(detail)
    return missing


def build_engine(
    cfg: Config,
    *,
    session_s: float | None = None,
    title: str = "World of Warcraft",
    record_audio: Path | None = None,
) -> FishingEngine:
    """Wire the real capturer, input device, audio source, detector, and matcher for `cfg`.

    `record_audio` saves everything the engine hears to that WAV when it stops (for debugging
    missed splashes offline). Raises RuntimeError with a one-line hint when a prerequisite is
    missing.
    """
    from wowfish.audio._recording import RecordingSource
    from wowfish.audio.detector import detector_for
    from wowfish.audio.devices import open_capture
    from wowfish.input import get_input_device
    from wowfish.vision.calibrate import calibrate_icon_scale
    from wowfish.vision.matcher import MIN_TEMPLATE_PX, IconMatcher
    from wowfish.vision.template import load_icon_templates, styles_in, template_for_size

    platform_problem = unsupported_platform()
    if platform_problem:
        raise RuntimeError(platform_problem)
    missing = missing_permissions(request=True)
    if missing:
        raise RuntimeError("; ".join(missing))
    window = find_window(title)
    if window is None:
        raise RuntimeError(f"no window titled {title!r}; is the game running?")
    templates = load_icon_templates(cfg.vision.icon_style)
    # The icon style in use: fixed by the config, or (for "auto") the one the saved size came
    # from, then whatever each run's calibration finds.
    style = {"now": _starting_style(cfg)}

    def matcher_factory(size: int) -> IconMatcher:
        t = template_for_size(templates, size, style["now"])
        return IconMatcher(t, cfg.vision.match_width)

    def calibrate(frame: np.ndarray, *, match_width: int = 1920) -> Any:
        """Calibrate the likeliest style first (each style costs seconds on a 4K frame), and
        the others only if it finds nothing."""
        styles = sorted(styles_in(templates), key=lambda st: st != style["now"])
        cal = None
        for st in styles:
            mine = [t for t in templates if t.style == st]
            cal = calibrate_icon_scale(frame, mine, match_width=match_width)
            if cal.valid:
                style["now"] = cal.style
                return cal
        return cal

    size = cfg.vision.icon_size_px
    if size > 0 and matcher_factory(size).template_px(window.width) < MIN_TEMPLATE_PX:
        size = 0  # the saved size is useless for this window; the first cast measures it
    cfg = replace(cfg, vision=replace(cfg.vision, icon_size_px=size))

    def on_calibrated(cal: Any) -> None:
        from wowfish.config import load_config, save_config

        current, _ = load_config()
        vision = replace(
            current.vision,
            icon_size_px=cal.icon_size_px,
            icon_native_size=cal.native_size,
            icon_threshold=cal.suggested_threshold(),
        )
        save_config(replace(current, vision=vision))

    detector = detector_for(cfg.audio)
    audio: Any = ThreadedSource(open_capture(cfg.audio.selector, pid=window.pid, title=title))
    if record_audio is not None:
        audio = RecordingSource(audio, record_audio)
    return FishingEngine(
        cfg,
        window,
        capturer=get_capturer(window),
        input_device=get_input_device(window),
        audio_source=audio,
        detector=detector,
        matcher_factory=matcher_factory,
        calibrate=calibrate,
        on_calibrated=on_calibrated,
        find_window=lambda t=title: find_window(t),
        session_s=session_s,
    )


def _real_calibrate(frame: np.ndarray, *, match_width: int = 1920) -> Any:
    from wowfish.vision.calibrate import calibrate_icon_scale
    from wowfish.vision.template import load_icon_templates

    return calibrate_icon_scale(frame, load_icon_templates("auto"), match_width=match_width)


def _starting_style(cfg: Config) -> str | None:
    """The icon style to match with before this run's first calibration: the configured one,
    else the style of the saved sprite size (None: no saved size; calibrate first)."""
    from wowfish.assets import style_of

    if cfg.vision.icon_style != "auto":
        return cfg.vision.icon_style
    return style_of(cfg.vision.icon_native_size) or "gear"


def _black_out(frame: np.ndarray, x: int, y: int, half: int) -> np.ndarray:
    """A copy of `frame` with the square of `half` px around (x, y) painted black."""
    out = frame.copy()
    h, w = out.shape[:2]
    out[max(0, y - half) : min(h, y + half), max(0, x - half) : min(w, x + half)] = 0
    return out


def _real_popup(cfg: Config) -> Any:
    """The "YOUR CATCH" popup detector, or None when switched off or unavailable."""
    if not cfg.vision.catch_popup:
        return None
    try:
        from wowfish.vision.catch_popup import CatchPopup

        return CatchPopup()
    except Exception as e:  # a missing template only loses this extra check
        logger.warning(f"catch popup check unavailable: {e}")
        return None
