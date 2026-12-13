"""Turns engine events into the words the console prints and the GUI shows, and owns the
engine thread and the setup workers (meter, calibration grab, bite recording). No Tk here."""

from __future__ import annotations

import queue
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import numpy as np
from loguru import logger

from wowfish.audio import AudioChunk, AudioUnavailable
from wowfish.config import Config, load_config, save_config
from wowfish.engine import events as ev
from wowfish.engine.state import State
from wowfish.engine.thread import EngineThread
from wowfish.gui import image
from wowfish.input import keys

GAME_TITLE = "World of Warcraft"
BLOCK = 1024
ICON_GRAB_DELAY_S = 5.0  # time to switch to the game before it is grabbed for a buff icon
CALIBRATE_WATCH_S = 30.0  # how long the calibration keeps grabbing frames for the gear icon


def describe(event: ev.Event) -> str:
    """One line per event; the console and the GUI say the same thing."""
    match event:
        case ev.StateChanged(did=did, next=nxt):
            return f"{did}. {nxt}."
        case ev.IconFound(score=score, where=(x, y)):
            return f"Found the bobber at ({x}, {y}), score {score:.2f}"
        case ev.Calibrated(size=size, score=score):
            return f"Measured the interact icon at {size} px (score {score:.2f})"
        case ev.IconLost():
            return "Lost sight of the bobber"
        case ev.BiteHeard(clip=clip, score=score):
            return f"Heard the splash ({score:.2f}, {clip})"
        case ev.KeyPressed(key=key, why="cast"):
            return f"Pressed {key} to cast"
        case ev.KeyPressed(key=key, why="jump"):
            return f"Pressed {key} to jump"
        case ev.KeyPressed(key=key, why="quit"):
            return f"Pressed {key} to quit the game"
        case ev.KeyPressed(key=key, why="lure"):
            return f"Pressed {key} to put on the lure"
        case ev.KeyPressed(key=key, why="food"):
            return f"Pressed {key} to eat"
        case ev.BuffFailed(name=name, key=key, tries=tries, retry_minutes=minutes):
            what = "Well Fed" if name == "food" else "lure"
            return (
                f"The {what} buff did not show after pressing {key} {tries} times (out of "
                f"{'food' if name == 'food' else 'lures'}? wrong key?); fishing on, trying "
                f"again in {minutes:g} min"
            )
        case ev.KeyPressed(key=key):
            return f"Pressed {key} to interact"
        case ev.Caught(by_popup=True):
            return "Caught a fish; the catch popup showed"
        case ev.Caught():
            return "Caught something; the bobber is gone"
        case ev.IconIgnored(xy=(x, y)):
            return (
                f"Ignoring a gold gear at ({x}, {y}): it is on screen before every cast, so it "
                "is part of the UI, not the bobber"
            )
        case ev.Timeout(what="icon", after_s=s):
            return f"No interact icon within {s:g} s; recasting"
        case ev.Timeout(what="bite", after_s=s, detail=detail) if detail:
            return f"No splash within {s:g} s; {detail}; recasting"
        case ev.Timeout(what="bite", after_s=s):
            return f"No splash within {s:g} s; recasting"
        case ev.Timeout(what="cast", after_s=s, detail=detail):
            return f"No catch within {s:g} s of casting; {detail or 'giving up'}; recasting"
        case ev.Listening(best_clip=clip, best_score=score, threshold=threshold):
            which = f" ({clip})" if clip else ""  # no clip: everything so far was silence
            return f"Best match so far {max(score, 0.0):.2f}{which}; threshold {threshold:.2f}"
        case ev.Timeout(after_s=s):
            return f"Bobber still there {s:g} s after Interact; recasting"
        case ev.Paused(reason=reason):
            return f"Paused: {reason}"
        case ev.Resumed():
            return "Resumed"
        case ev.Stats():
            return event.as_line()
        case ev.Error(message=message):
            return f"Error: {message}"
        case ev.Stopped(reason=reason):
            return f"Stopped ({reason})"
    return type(event).__name__


# -- results of the setup workers ---------------------------------------------------------------


@dataclass(frozen=True)
class CalibrateDone:
    calibration: Any  # vision.calibrate.Calibration
    thumbnail_png: bytes


@dataclass(frozen=True)
class VerifyDone:
    report: Any  # audio.verify.BiteReport


@dataclass(frozen=True)
class IconGrab:
    name: str  # "lure" | "food"
    frame: np.ndarray  # the whole game window, BGR


@dataclass(frozen=True)
class WorkerFailed:
    what: str
    message: str


@dataclass
class ScoreTrace:
    """One cast's per-clip scores for the Scores graph, from the bobber found to bite/timeout."""

    t0: float = 0.0  # engine time the bobber was found; the graph's x is t - t0
    points: list[tuple[float, dict[str, float]]] = field(default_factory=list)  # (t, peaks)
    threshold: float | None = None  # what the running detector compares against
    bite: tuple[float, str, float] | None = None  # (t, clip, score) when the bot heard it
    timed_out: bool = False
    version: int = 0  # bumped on every change, so the graph redraws only when needed


@dataclass
class View:
    state: str
    did: str
    next: str
    stats: str
    thumbnail_png: bytes | None
    running: bool
    level_dbfs: float
    last_scores: dict[str, float]
    new_lines: list[str] = field(default_factory=list)
    log_events: list[object] = field(default_factory=list)
    trace: ScoreTrace = field(default_factory=ScoreTrace)
    listening: bool = False  # the meter or the bite recording is reading audio
    verify_status: str = ""  # what the bite recording is doing; empty when idle
    calibrate_status: str = ""  # what the calibration is doing; empty when idle
    icon_status: str = ""  # the countdown before a grab for a buff icon; empty when idle
    stats_values: ev.Stats | None = None  # the numbers behind `stats`, for the stat tiles


class _Meter:
    def __init__(self, source: Any, detector: Any) -> None:
        self.source = source
        self.detector = detector
        self.level_dbfs = -120.0
        self.scores: dict[str, float] = {}
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="wowfish-meter", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.thread.join(2.0)

    def _run(self) -> None:
        frames = 0
        with self.source:
            while not self._stop.is_set():
                samples = self.source.read(BLOCK)
                frames += len(samples)
                self.detector.feed(AudioChunk(samples, self.source.sample_rate, frames / 22050))
                self.level_dbfs = self.detector.level_dbfs
                self.scores = {s.name: s.score for s in self.detector.last_scores}
                if getattr(self.source, "exhausted", False):
                    break


class Presenter:
    def __init__(
        self,
        *,
        build_engine: Callable[..., Any] | None = None,
        list_devices: Callable[[], list[Any]] | None = None,
        open_capture: Callable[..., Any] | None = None,
        find_window: Callable[..., Any] | None = None,
        get_capturer: Callable[..., Any] | None = None,
        focus_window: Callable[[Any], bool] | None = None,
    ) -> None:
        from wowfish.audio.devices import GAME, GAME_CHOICE, LoopbackDevice, list_loopback_devices
        from wowfish.audio.devices import open_capture as real_open
        from wowfish.capture import find_window as real_find
        from wowfish.capture import get_capturer as real_capturer
        from wowfish.engine.engine import build_engine as real_build

        self._build_engine = build_engine or real_build
        self._list_devices = list_devices or list_loopback_devices
        self._open_capture = open_capture or real_open
        self._game = GAME
        self._game_choice = GAME_CHOICE
        self._device_type = LoopbackDevice
        self._find_window = find_window or real_find
        self._get_capturer = get_capturer or real_capturer
        if focus_window is None:
            from wowfish.capture.focus import focus_window
        self._focus_window = focus_window

        self.cfg: Config = load_config()[0]
        self._results: queue.Queue[object] = queue.Queue()
        self._thread: EngineThread | None = None
        self._meter: _Meter | None = None
        self.state = State.IDLE.name
        self.did = "Not started"
        self.next = "Press Start when the game is at the water"
        self.stats_values = ev.Stats(0.0)
        self.stats = self.stats_values.as_line()
        self.thumbnail_png: bytes | None = None
        self._before_pause: tuple[str, str, str] | None = None
        self.last_calibration: CalibrateDone | None = None
        self.trace = ScoreTrace()
        # Written by the setup workers, read by the GUI tick.
        self.verify_status = ""
        self.calibrate_status = ""
        self.icon_status = ""
        self._record_level: float | None = None

    # -- config -----------------------------------------------------------------------------

    def reload(self) -> None:
        self.cfg = load_config()[0]

    def reset_config(self) -> Path | None:
        """Every setting back to its default (the old file is kept as config.toml.bak).
        Refused while fishing: the running bot would save its icon measurement over it."""
        from wowfish.config import reset_config_file

        if self.running:
            raise RuntimeError("stop fishing first")
        backup = reset_config_file()
        self.reload()
        return backup

    def save_keys(self, cast_key: str, interact_key: str, quit_key: str = "") -> None:
        cast, interact = keys.normalize_key(cast_key), keys.normalize_key(interact_key)
        quit_ = keys.normalize_key(quit_key)
        for name in (cast, interact, *([quit_] if quit_ else [])):
            if not keys.is_supported_key(name):
                raise ValueError(f"unsupported key {name!r}: use a letter, digit, F1-F12, or space")
        self.reload()  # a run may have saved its icon measurement since; keep it
        game = replace(self.cfg.game, cast_key=cast, interact_key=interact, quit_key=quit_)
        save_config(replace(self.cfg, game=game))
        self.reload()

    def save_session_minutes(self, minutes: int) -> None:
        if minutes < 0:
            raise ValueError("the time limit must be 0 (forever) or more minutes")
        self.reload()  # a run may have saved its icon measurement since; keep it
        if minutes != self.cfg.game.session_minutes:  # saving rewrites the file; skip if unchanged
            save_config(replace(self.cfg, game=replace(self.cfg.game, session_minutes=minutes)))
            self.reload()

    def save_cast_timeout(self, value: str) -> float:
        """Check and save "Recast after" from the Setup tab (run.cast_timeout_s); the bot uses
        it from the next Start. Raises ValueError with a plain message when it is out of range."""
        from wowfish.config import CAST_TIMEOUT_MAX_S, CAST_TIMEOUT_MIN_S

        try:
            seconds = float(value)
        except ValueError:
            raise ValueError(f"{value.strip() or 'empty'} is not a number") from None
        if not CAST_TIMEOUT_MIN_S <= seconds <= CAST_TIMEOUT_MAX_S:
            raise ValueError(
                f"must be between {CAST_TIMEOUT_MIN_S:g} and {CAST_TIMEOUT_MAX_S:g} seconds"
            )
        self.reload()  # a running bot may have saved a calibration since this was loaded
        if seconds != self.cfg.run.cast_timeout_s:
            save_config(replace(self.cfg, run=replace(self.cfg.run, cast_timeout_s=seconds)))
            self.reload()
        return seconds

    def save_buffs(
        self,
        lure_key: str, lure_minutes: str, lure_wait_s: str,
        food_key: str, food_minutes: str, food_wait_s: str,
    ) -> None:  # fmt: skip
        """Save the lure and food keys, how long each lasts and how long to wait after pressing
        it (Setup tab); an empty key turns that one off. Raises ValueError with a plain message
        when a value is wrong."""
        from wowfish.config import BUFF_WAIT_MAX_S

        new: dict[str, Any] = {}
        for what, key, minutes, wait_s in (
            ("lure", lure_key, lure_minutes, lure_wait_s),
            ("food", food_key, food_minutes, food_wait_s),
        ):
            name = keys.normalize_key(key)
            if name and not keys.is_supported_key(name):
                raise ValueError(f"unsupported key {name!r}: use a letter, digit, F1-F12, or space")
            mins, wait = _number(minutes), _number(wait_s)
            if mins <= 0:
                raise ValueError(f"how long the {what} lasts must be more than 0 minutes")
            if not 0 <= wait <= BUFF_WAIT_MAX_S:
                raise ValueError(f"the {what} wait must be 0-{BUFF_WAIT_MAX_S:g} seconds")
            new[f"{what}_key"], new[f"{what}_minutes"], new[f"{what}_wait_s"] = name, mins, wait
        self.reload()  # a running bot may have saved a calibration since this was loaded
        buffs = replace(self.cfg.buffs, **new)
        if buffs != self.cfg.buffs:
            save_config(replace(self.cfg, buffs=buffs))
            self.reload()

    def save_buff_on(self, name: str, on: bool) -> None:
        """Turn the lure or food on or off (Setup tab), keeping its key and icon; used from the
        next Start."""
        self.reload()
        buffs = replace(self.cfg.buffs, **{f"{name}_on": on})
        if buffs != self.cfg.buffs:
            save_config(replace(self.cfg, buffs=buffs))
            self.reload()

    def save_buff_icon(self, name: str, frame: np.ndarray, box: tuple[int, int, int, int]) -> bytes:
        """Keep the buff icon in `box` (x, y, w, h in `frame`'s pixels) for "lure" or "food":
        from the next Start the bot looks for it before each cast. Returns the saved icon as
        PNG. Raises ValueError with a plain message when the box is no good."""
        from wowfish.vision import buff_icon

        crop = buff_icon.crop_icon(frame, box)
        buff_icon.save_icon(name, crop)
        y_frac = (box[1] + box[3] / 2) / frame.shape[0]
        self._save_icon_y(name, min(max(y_frac, 1e-6), 0.999999))
        return image.bgr_to_png_bytes(crop)

    def clear_buff_icon(self, name: str) -> None:
        """Forget the buff icon for "lure" or "food": the bot goes by the clock again."""
        from wowfish.vision import buff_icon

        buff_icon.delete_icon(name)
        self._save_icon_y(name, 0.0)

    def buff_icon_png(self, name: str) -> bytes | None:
        """The saved icon for "lure" or "food" as PNG, or None when none is in use."""
        from wowfish.vision import buff_icon

        if getattr(self.cfg.buffs, f"{name}_icon_y") <= 0:
            return None
        crop = buff_icon.load_icon(name)
        return None if crop is None else image.bgr_to_png_bytes(crop)

    def _save_icon_y(self, name: str, y_frac: float) -> None:
        self.reload()
        buffs = replace(self.cfg.buffs, **{f"{name}_icon_y": y_frac})
        if buffs != self.cfg.buffs:
            save_config(replace(self.cfg, buffs=buffs))
            self.reload()

    def save_mini_bar(self, on: bool) -> None:
        """Save gui.mini_bar from the Setup tab; used from the next Start."""
        self.reload()  # a running bot may have saved a calibration since this was loaded
        if on != self.cfg.gui.mini_bar:
            save_config(replace(self.cfg, gui=replace(self.cfg.gui, mini_bar=on)))
            self.reload()

    def save_updates(self, check: bool | None = None, skipped_version: str | None = None) -> None:
        """Save updates.check (Setup tab) or updates.skipped_version ("Skip this version")."""
        self.reload()
        u = self.cfg.updates
        new = replace(
            u,
            check=u.check if check is None else check,
            skipped_version=u.skipped_version if skipped_version is None else skipped_version,
        )
        if new != u:
            save_config(replace(self.cfg, updates=new))
            self.reload()

    def create_desktop_shortcut(self) -> Path:
        """Put a shortcut to this app's executable on the desktop (Setup tab). Raises
        ShortcutError with a plain message, e.g. when running from source."""
        from wowfish import paths, shortcut
        from wowfish.update import running_executable

        target = shortcut.gui_target(running_executable())
        if target is None:
            raise shortcut.ShortcutError("only the downloaded app can (running from source)")
        icon = shortcut.saved_icon(paths.data_dir()) if sys.platform.startswith("linux") else None
        return shortcut.create(target, icon=icon)

    def audio_devices(self) -> list[Any]:
        """The game's own audio first (default), then the loopback monitors.

        macOS cannot capture one app, so there it is the input devices, BlackHole first (default).
        """
        try:
            monitors = self._list_devices()
        except AudioUnavailable:
            monitors = []
        if sys.platform == "darwin":
            return list(monitors)
        return [self._game_choice] + [self._device_type(d.id, d.name, False) for d in monitors]

    def default_device(self) -> Any | None:
        found = self.audio_devices()
        return next((d for d in found if d.is_default), found[0] if found else None)

    def save_audio_device(self, selector: str) -> None:
        self.reload()  # a running bot may have saved a calibration since this was loaded
        if selector == self._game:
            audio = replace(self.cfg.audio, capture="game")
        else:
            audio = replace(self.cfg.audio, capture="device", device=selector)
        save_config(replace(self.cfg, audio=audio))
        self.reload()

    def _open_audio(self, selector: str | None) -> Any:
        selector = selector if selector is not None else self.cfg.audio.selector
        window = self._find_window(GAME_TITLE) if selector == self._game else None
        return self._open_capture(selector, pid=window.pid if window else None, title=GAME_TITLE)

    def save_calibration(self) -> None:
        if self.last_calibration is None:
            raise ValueError("calibrate first")
        cal = self.last_calibration.calibration
        vision = replace(
            self.cfg.vision,
            icon_size_px=cal.icon_size_px,
            icon_native_size=cal.native_size,
            icon_threshold=cal.suggested_threshold(),
        )
        save_config(replace(self.cfg, vision=vision))
        self.reload()

    def save_bite_threshold(self, value: str) -> float:
        """Check and save the bite threshold typed on the Setup tab; the bot uses it from the
        next Start. Raises ValueError with a plain message when it is not a number in (0, 1]."""
        try:
            threshold = float(value)
        except ValueError:
            raise ValueError(f"{value.strip() or 'empty'} is not a number") from None
        if not 0.0 < threshold <= 1.0:
            raise ValueError("must be more than 0 and at most 1")
        self.reload()  # a running bot may have saved a calibration since this was loaded
        save_config(replace(self.cfg, audio=replace(self.cfg.audio, bite_threshold=threshold)))
        self.reload()
        return threshold

    def prerequisites(self, request: bool = False) -> list[str]:
        """What blocks Start, in plain words; empty when the bot can run.

        `request` also asks macOS for missing permissions, which shows its prompt: Start passes
        it, the check when the window opens does not.
        """
        from wowfish.audio.devices import MAC_NO_GAME_AUDIO
        from wowfish.engine.engine import missing_permissions, unsupported_platform
        from wowfish.vision.matcher import MIN_TEMPLATE_PX

        reasons: list[str] = []
        problem = unsupported_platform()
        if problem:
            reasons.append(problem)
        reasons += missing_permissions(request)
        if sys.platform == "darwin" and self.cfg.audio.capture == self._game:
            reasons.append(MAC_NO_GAME_AUDIO)
        window = self._find_window("World of Warcraft")
        if window is None and not problem:
            reasons.append("World of Warcraft window not found; is the game running?")
        size = self.cfg.vision.icon_size_px
        if size > 0 and window is not None:
            px = round(size * min(1.0, self.cfg.vision.match_width / window.width))
            if px < MIN_TEMPLATE_PX:
                reasons.append("the calibrated icon is too small for this window; recalibrate")
        if not self.audio_devices():
            mac = sys.platform == "darwin"
            reasons.append(
                "no audio input device; install BlackHole"
                if mac
                else "no loopback audio device found"
            )
        return reasons

    # -- the bot ----------------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, minutes: float | None = None) -> None:
        if self.running:
            return
        self.reload()
        try:
            session_s = None if minutes is None else minutes * 60
            engine = self._build_engine(self.cfg, session_s=session_s)
        except Exception as e:
            self._results.put(WorkerFailed("start", str(e)))
            return
        # Hand the screen to the game before the first step, so the bot starts casting
        # instead of pausing until the player clicks into it.
        self.focus_game(getattr(engine, "window", None))
        self._thread = EngineThread(engine)
        self._thread.start()
        self.state = State.IDLE.name
        self.did = "Started"
        self.next = "Casting"

    def focus_game(self, window: Any = None) -> bool:
        """Bring the game window to the front with keyboard focus; False when it could not
        be done (the player then clicks into the game)."""
        window = window or self._find_window(GAME_TITLE)
        return bool(window is not None and self._focus_window(window))

    def stop(self) -> None:
        if self._thread is not None:
            self._thread.stop()

    def shutdown(self) -> None:
        self.stop_meter()
        if self._thread is not None:
            self._thread.stop(timeout=3.0)
            self._thread = None

    def poll(self) -> View:
        lines: list[str] = []
        items: list[object] = []
        if self._thread is not None:
            q = self._thread.events
            while True:
                try:
                    event = q.get_nowait()
                except queue.Empty:
                    break
                if isinstance(event, ev.Scores):  # the graph's feed: not a log line
                    self._add_scores(event)
                    continue
                items.append(event)
                lines.append(describe(event))
                logger.debug(lines[-1])
                self._apply(event)
            if not self._thread.is_alive() and q.empty():
                self._thread = None
        while True:
            try:
                item = self._results.get_nowait()
            except queue.Empty:
                break
            items.append(item)
            lines.append(self._describe_result(item))
        return View(
            self.state, self.did, self.next, self.stats, self.thumbnail_png, self.running,
            self.level_dbfs, self.last_scores, lines, items, self.trace,
            listening=self.meter_running or self._record_level is not None,
            verify_status=self.verify_status,
            calibrate_status=self.calibrate_status,
            icon_status=self.icon_status,
            stats_values=self.stats_values,
        )  # fmt: skip

    def _add_scores(self, event: ev.Scores) -> None:
        self.trace.points.append((event.t, event.peaks))
        self.trace.threshold = event.threshold
        self.trace.version += 1

    def _apply(self, event: ev.Event) -> None:
        match event:
            case ev.StateChanged(state=state, did=did, next=nxt):
                self.state, self.did, self.next = state.name, did, nxt
            case ev.IconFound(thumbnail=thumb, box=box):
                self.thumbnail_png = image.bgr_to_png_bytes(image.with_box(thumb, box))
                self.trace = ScoreTrace(
                    t0=event.t, threshold=self.trace.threshold, version=self.trace.version + 1
                )
            case ev.BiteHeard(clip=clip, score=score):
                self.trace.bite = (event.t, clip, score)
                self.trace.version += 1
            case ev.Timeout(what="bite" | "cast"):
                self.trace.timed_out = True
                self.trace.version += 1
            case ev.Stats():
                self.stats_values = event
                self.stats = event.as_line()
            case ev.Paused(reason=reason):
                self._before_pause = (self.state, self.did, self.next)
                self.state, self.did, self.next = State.PAUSED.name, f"Paused: {reason}", "Waiting"
            case ev.Resumed(state=state):
                if self._before_pause is not None and self._before_pause[0] == state.name:
                    self.state, self.did, self.next = self._before_pause
                else:
                    self.state, self.did, self.next = state.name, "Resumed", "Carrying on"
                self._before_pause = None
            case ev.Stopped(reason=reason):
                self.state, self.did, self.next = State.STOPPED.name, f"Stopped ({reason})", "Idle"
            case ev.Error(message=message):
                self.did = f"Error: {message}"

    def _describe_result(self, item: object) -> str:
        match item:
            case CalibrateDone(calibration=cal):
                self.last_calibration = item
                ok = "ok" if cal.valid else "no gold icon found; cast first and try again"
                return f"Calibration: {cal.icon_size_px} px, score {cal.score:.2f} ({ok})"
            case VerifyDone(report=r):
                if r.stands_out:
                    lo = min(b.score for b in r.bites)
                    hi = max(b.score for b in r.bites)
                    return (
                        f"Bite check: {len(r.bites)} bite(s) scoring {lo:.2f}-{hi:.2f}, "
                        f"everything else at most {r.floor:.2f}; suggested threshold "
                        f"{r.threshold:.2f}"
                    )
                return (
                    f"Bite check: no bite stood out (everything at most {r.floor:.2f}); try again"
                )
            case IconGrab(name=name):
                return f"Grabbed the game to pick the {name} buff icon"
            case WorkerFailed(what=what, message=message):
                return f"Cannot {what}: {message}"
        return str(item)

    # -- setup workers ----------------------------------------------------------------------

    def grab_and_calibrate(self) -> None:
        threading.Thread(
            target=self._calibrate_worker, name="wowfish-calibrate", daemon=True
        ).start()

    def _calibrate_worker(self) -> None:
        from wowfish.vision.calibrate import calibrate_icon_scale
        from wowfish.vision.template import load_icon_templates

        result: object
        try:
            self.calibrate_status = "Finding the game window..."
            window = self._find_window("World of Warcraft")
            if window is None:
                raise RuntimeError("World of Warcraft window not found; is the game running?")
            cap = self._get_capturer(window)
            cap.open(window)
            templates = load_icon_templates(self.cfg.vision.icon_style)
            deadline = time.monotonic() + CALIBRATE_WATCH_S
            try:
                while True:  # until a frame shows the gear, so there is time to go and cast
                    left = max(0.0, deadline - time.monotonic())
                    self.calibrate_status = (
                        f"Watching the game for the interact icon ({left:.0f} s left). "
                        "Cast now and keep the game on screen."
                    )
                    frame = cap.grab()
                    cal = calibrate_icon_scale(
                        frame, templates, match_width=self.cfg.vision.match_width
                    )
                    if cal.valid or time.monotonic() >= deadline:
                        break
            finally:
                cap.close()
            thumb, scale = image.thumbnail(frame)
            side = max(2, round(cal.icon_size_px * scale))
            box = (round(cal.x * scale - side / 2), round(cal.y * scale - side / 2), side, side)
            png = image.bgr_to_png_bytes(image.with_box(thumb, box) if cal.valid else thumb)
            result = CalibrateDone(cal, png)
        except Exception as e:
            result = WorkerFailed("calibrate", str(e))
        finally:
            self.calibrate_status = ""  # before the result, so the result's words stay up
        self._results.put(result)

    def grab_for_icon(self, name: str, delay_s: float = ICON_GRAB_DELAY_S) -> None:
        """Grab the game window after `delay_s` (time to switch to the game) for picking the
        lure or food buff icon; the frame comes back as IconGrab, or WorkerFailed."""
        threading.Thread(
            target=self._icon_grab_worker, args=(name, delay_s), name="wowfish-icon", daemon=True
        ).start()

    def _icon_grab_worker(self, name: str, delay_s: float) -> None:
        result: object
        try:
            deadline = time.monotonic() + delay_s
            while (left := deadline - time.monotonic()) > 0:
                self.icon_status = (
                    f"Switch to the game with the buff up: grabbing it in {left:.0f} s..."
                )
                time.sleep(min(0.2, left))
            window = self._find_window("World of Warcraft")
            if window is None:
                raise RuntimeError("World of Warcraft window not found; is the game running?")
            cap = self._get_capturer(window)
            cap.open(window)
            try:
                frame = cap.grab()
            finally:
                cap.close()
            result = IconGrab(name, frame)
        except Exception as e:
            result = WorkerFailed("grab the game", str(e))
        finally:
            self.icon_status = ""
        self._results.put(result)

    def record_and_verify(self, seconds: float = 60.0, selector: str | None = None) -> None:
        threading.Thread(
            target=self._verify_worker, args=(seconds, selector), name="wowfish-verify", daemon=True
        ).start()

    def _verify_worker(self, seconds: float, selector: str | None) -> None:
        from wowfish.audio.clips import build_fingerprints
        from wowfish.audio.features import DEFAULT_MEL
        from wowfish.audio.verify import bite_report, score_recording

        result: object
        try:
            self.verify_status = "Opening the game's audio..."
            source = self._open_audio(selector)
            chunks: list[np.ndarray] = []
            frames = 0
            with source:
                total = int(seconds * source.sample_rate)
                while frames < total:
                    samples = source.read(BLOCK)
                    chunks.append(samples)
                    frames += len(samples)
                    if len(samples):
                        rms = float(np.sqrt(np.mean(np.square(samples))))
                        self._record_level = 20.0 * np.log10(rms + 1e-9)
                    left = (total - frames) / source.sample_rate
                    self.verify_status = (
                        f"Recording: {left:.0f} s left. "
                        "Fish by hand in the game until a fish bites."
                    )
                    if getattr(source, "exhausted", False):
                        break
            self._record_level = None
            self.verify_status = "Recorded; looking for the splash..."
            y = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)
            fps = build_fingerprints()
            scores = score_recording(y, source.sample_rate, fps, DEFAULT_MEL)
            report = bite_report(scores, fps, DEFAULT_MEL)
            result = VerifyDone(report)
        except Exception as e:
            result = WorkerFailed("verify the bite", str(e))
        finally:
            self._record_level = None
            self.verify_status = ""  # before the result, so the result's words stay up
        self._results.put(result)

    @property
    def level_dbfs(self) -> float:
        if self._record_level is not None:
            return self._record_level
        return self._meter.level_dbfs if self._meter is not None else -120.0

    @property
    def last_scores(self) -> dict[str, float]:
        return dict(self._meter.scores) if self._meter is not None else {}

    @property
    def meter_running(self) -> bool:
        return self._meter is not None and self._meter.thread.is_alive()

    def start_meter(self, selector: str | None = None) -> None:
        from wowfish.audio.detector import detector_for

        self.stop_meter()
        try:
            source = self._open_audio(selector)
        except Exception as e:
            self._results.put(WorkerFailed("open the audio device", str(e)))
            return
        detector = detector_for(self.cfg.audio)
        self._meter = _Meter(source, detector)
        self._meter.start()

    def stop_meter(self) -> None:
        if self._meter is not None:
            self._meter.stop()
            self._meter = None


def _number(text: str) -> float:
    try:
        return float(text)
    except ValueError:
        raise ValueError(f"{text.strip() or 'empty'} is not a number") from None
