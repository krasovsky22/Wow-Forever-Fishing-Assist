"""User configuration: one TOML file, defaults merged in, unknown keys warned about."""

from __future__ import annotations

import locale
import os
import re
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

import tomli_w
import tomlkit
import tomlkit.exceptions
from tomlkit.items import Comment, Key, Table, Whitespace

from wowfish import paths
from wowfish.assets import default_config_path
from wowfish.input.keys import is_supported_key

_LINE_RE = re.compile(r"\(at line (\d+), column \d+\)")
# run.cast_timeout_s: the hard limit on one cast, from the cast key press to the recast.
CAST_TIMEOUT_MIN_S = 5.0
CAST_TIMEOUT_MAX_S = 120.0
BUFF_WAIT_MAX_S = 60.0  # buffs.*_wait_s: a lure's cast or a meal never takes longer


class ConfigError(Exception):
    def __init__(self, path: Path, message: str, line: int | None = None) -> None:
        self.path = path
        self.message = message
        self.line = line
        super().__init__(str(self))

    def __str__(self) -> str:
        where = f"{self.path} line {self.line}" if self.line is not None else str(self.path)
        return f"Config error in {where}: {self.message}"


@dataclass(frozen=True)
class GameConfig:
    cast_key: str = "1"
    interact_key: str = "f"
    session_minutes: int = 0
    quit_key: str = ""  # an action bar /quit macro, pressed when session_minutes runs out


@dataclass(frozen=True)
class VisionConfig:
    icon_style: str = "auto"  # "auto": find whichever icon the game shows; "gear" | "badge"
    icon_size_px: int = 0
    icon_native_size: int = 0
    icon_threshold: float = 0.75
    match_width: int = 1920
    catch_popup: bool = True  # also count a catch when the "YOUR CATCH" popup shows


@dataclass(frozen=True)
class AudioConfig:
    capture: str = "game"  # "game": the game's own audio stream; "device": the loopback `device`
    device: str = ""
    bite_threshold: float = 0.66
    refractory_s: float = 3.0

    @property
    def selector(self) -> str:
        """What to open: "game", or the loopback device selector ("" = default output monitor)."""
        return "game" if self.capture == "game" else self.device


@dataclass(frozen=True)
class RunConfig:
    icon_timeout_s: float = 4.0
    cast_timeout_s: float = 30.0
    loot_timeout_s: float = 3.0
    pause_min_s: float = 0.5
    pause_max_s: float = 2.0
    key_hold_ms: int = 60


@dataclass(frozen=True)
class BehaviorConfig:
    break_every_min_minutes: float = 0.0
    break_every_max_minutes: float = 0.0  # 0 = never take a break
    break_min_minutes: float = 0.0
    break_max_minutes: float = 0.0
    reaction_min_ms: int = 0
    reaction_max_ms: int = 0
    skip_bite_chance: float = 0.0
    key_hold_jitter_ms: int = 0
    jump_chance: float = 0.0
    jump_key: str = "space"


@dataclass(frozen=True)
class BuffsConfig:
    lure_on: bool = True  # off: never put on, keeping the key and icon for later
    lure_key: str = ""  # an action bar lure macro; "" = off
    lure_minutes: float = 10.0  # how long a lure lasts; it is put on again after this
    lure_wait_s: float = 6.0  # the lure's cast time, waited out before the next cast
    lure_icon_y: float = 0.0  # where its picked buff icon sits (share of window height); 0 = none
    food_on: bool = True  # as lure_on, for the food
    food_key: str = ""  # an action bar key with food on it; "" = off
    food_minutes: float = 15.0  # how long the Well Fed buff lasts
    food_wait_s: float = 17.0  # time to sit and eat; a cast stands the character up
    food_icon_y: float = 0.0  # as lure_icon_y, for the food's buff


@dataclass(frozen=True)
class GuiConfig:
    mini_bar: bool = True  # while fishing, a small bar over the game instead of the main window


@dataclass(frozen=True)
class UpdatesConfig:
    check: bool = True  # look for a newer release when the window opens
    skipped_version: str = ""  # a release the user chose to skip; newer ones are offered again


@dataclass(frozen=True)
class Config:
    game: GameConfig
    vision: VisionConfig
    audio: AudioConfig
    run: RunConfig = field(default_factory=RunConfig)
    behavior: BehaviorConfig = field(default_factory=BehaviorConfig)
    buffs: BuffsConfig = field(default_factory=BuffsConfig)
    gui: GuiConfig = field(default_factory=GuiConfig)
    updates: UpdatesConfig = field(default_factory=UpdatesConfig)


_SECTIONS: dict[str, type] = {
    "game": GameConfig,
    "vision": VisionConfig,
    "audio": AudioConfig,
    "run": RunConfig,
    "behavior": BehaviorConfig,
    "buffs": BuffsConfig,
    "gui": GuiConfig,
    "updates": UpdatesConfig,
}


def ensure_config_file(path: Path | None = None) -> bool:
    path = path or paths.config_file()
    if path.exists():
        return False
    path.write_text(default_config_path().read_text(encoding="utf-8"), encoding="utf-8")
    return True


def reset_config_file(path: Path | None = None) -> Path | None:
    """Put every setting back to its default: the old file is kept beside it as
    config.toml.bak (replacing an older backup), and a fresh default_config is written.
    Returns the backup's path, or None when there was no file to back up."""
    path = path or paths.config_file()
    backup = None
    if path.exists():
        backup = path.with_name(path.name + ".bak")
        os.replace(path, backup)
    ensure_config_file(path)
    return backup


def add_missing_settings(path: Path | None = None) -> list[str]:
    """Add the settings a newer release introduced to an existing config file, each with its
    comment from default_config, and return what was added ("game.quit_key", "[behavior]").

    Only adds: values, comments and unknown keys already in the file stay as they are. Does not
    create a missing file, and leaves alone a file that does not parse (load_config reports it).
    """
    path = path or paths.config_file()
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    if text and not text.endswith("\n"):
        text += "\n"  # or the first added comment would land on the last line
    try:
        doc = tomlkit.parse(text)
        before = tomllib.loads(text)
    except (tomlkit.exceptions.ParseError, tomllib.TOMLDecodeError):
        return []
    template = tomlkit.parse(default_config_path().read_text(encoding="utf-8"))

    added: list[str] = []
    for section, template_table in template.items():
        if section not in doc:
            doc.append(section, template_table)
            added.append(f"[{section}]")
            continue
        table = doc[section]
        if not isinstance(table, Table):  # e.g. an inline table; load_config judges it
            continue
        missing = [
            (key, comments)
            for key, comments in _keys_with_comments(template_table)
            if key.key not in table
        ]
        if not missing:
            continue
        body = table.value.body
        blank_line_after = bool(body) and isinstance(body[-1][1], Whitespace)
        for key, comments in missing:
            for comment in comments:
                table.append(None, comment)
            table.append(key, template_table[key.key])
            added.append(f"{section}.{key.key}")
        if blank_line_after:  # appending lands after the section's blank line; put one back
            table.append(None, tomlkit.ws("\n"))

    if not added:
        return []
    merged = tomlkit.dumps(doc)
    after = tomllib.loads(merged)
    for section, values in before.items():  # never change what was there
        kept = after.get(section)
        if isinstance(values, dict) and isinstance(kept, dict):
            kept = {k: v for k, v in kept.items() if k in values}
        if kept != values:
            return []
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(merged, encoding="utf-8")
    os.replace(tmp, path)
    return added


def _keys_with_comments(table: Table) -> list[tuple[Key, list[Comment]]]:
    """Each key of a default_config table with the comment lines directly above it."""
    found: list[tuple[Key, list[Comment]]] = []
    comments: list[Comment] = []
    for key, item in table.value.body:
        if isinstance(item, Comment):
            comments.append(item)
        elif key is not None:
            found.append((key, comments))
            comments = []
        else:
            comments = []
    return found


def load_config(path: Path | None = None) -> tuple[Config, list[str]]:
    path = path or paths.config_file()
    if not path.exists():
        return Config(game=GameConfig(), vision=VisionConfig(), audio=AudioConfig()), []
    try:
        raw = tomllib.loads(_read_text(path))
    except tomllib.TOMLDecodeError as e:
        m = _LINE_RE.search(str(e))
        raise ConfigError(path, str(e), int(m.group(1)) if m else None) from e

    warnings: list[str] = []
    built: dict[str, Any] = {}
    for section, cls in _SECTIONS.items():
        table = raw.pop(section, {})
        if not isinstance(table, dict):
            raise ConfigError(path, f"[{section}] must be a table")
        built[section] = _build_section(path, section, cls, table, warnings)
    for leftover in raw:
        warnings.append(f"unknown section [{leftover}] ignored")
    cfg = Config(**built)
    _validate(path, cfg)
    return cfg, warnings


def _read_text(path: Path) -> str:
    """The config file's text. UTF-8; a file an older release wrote in the locale's code page
    (Windows, non-ASCII values such as a device name) is still read."""
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode(locale.getpreferredencoding(False), errors="replace")
    # As text mode would: a file written on Windows has CRLF endings, and writing them back
    # through text mode would double the CR (\r\r\n), which TOML rejects.
    return text.replace("\r\n", "\n")


def save_config(cfg: Config, path: Path | None = None) -> None:
    """Write `cfg` into the config file, changing only the values that differ from what the
    file says now (a missing line counts as its default). Comments, unknown keys, and lines
    left out stay as they are. A missing or unparsable file starts over from default_config."""
    path = path or paths.config_file()
    doc: tomlkit.TOMLDocument | None = None
    if path.exists():
        try:
            doc = tomlkit.parse(_read_text(path))
        except tomlkit.exceptions.ParseError:
            doc = None
    if doc is None:
        doc = tomlkit.parse(default_config_path().read_text(encoding="utf-8"))
    defaults = asdict(Config(game=GameConfig(), vision=VisionConfig(), audio=AudioConfig()))
    for section, values in asdict(cfg).items():
        table = doc.get(section)
        if not isinstance(table, dict):
            table = None  # created only if a value in it has to be written
        for key, value in values.items():
            current = table[key] if table is not None and key in table else defaults[section][key]
            current = current.unwrap() if hasattr(current, "unwrap") else current
            if value != current:
                if table is None:
                    table = tomlkit.table()
                    doc[section] = table
                table[key] = value
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(tomlkit.dumps(doc), encoding="utf-8")
    os.replace(tmp, path)


def _build_section(
    path: Path, section: str, cls: type, table: dict[str, Any], warnings: list[str]
) -> Any:
    known = {f.name: f for f in fields(cls)}
    kwargs: dict[str, Any] = {}
    for key, value in table.items():
        if key not in known:
            warnings.append(f"unknown key {section}.{key} ignored")
            continue
        expected = _expected_type(known[key].type)
        if expected is float and isinstance(value, int) and not isinstance(value, bool):
            value = float(value)
        if not isinstance(value, expected) or (expected is int and isinstance(value, bool)):
            raise ConfigError(
                path, f"{section}.{key} must be {expected.__name__}, got {type(value).__name__}"
            )
        kwargs[key] = value
    return cls(**kwargs)


def _expected_type(annotation: Any) -> type:
    # Annotations are strings because of `from __future__ import annotations`.
    text = annotation if isinstance(annotation, str) else getattr(annotation, "__name__", "")
    base = text.replace(" | None", "").strip()
    return {"str": str, "int": int, "bool": bool, "float": float}[base]


def _validate(path: Path, cfg: Config) -> None:
    def check(ok: bool, key: str, rule: str) -> None:
        if not ok:
            raise ConfigError(path, f"{key} {rule}")

    check(cfg.game.session_minutes >= 0, "game.session_minutes", "must be 0 (forever) or positive")
    q = cfg.game.quit_key
    check(not q or is_supported_key(q), "game.quit_key", "must be empty or a supported key name")
    v, a = cfg.vision, cfg.audio
    check(0.0 < v.icon_threshold <= 1.0, "vision.icon_threshold", "must be in (0, 1]")
    check(v.match_width >= 320, "vision.match_width", "must be at least 320")
    check(v.icon_size_px >= 0, "vision.icon_size_px", "must be 0 or positive")
    check(v.icon_native_size >= 0, "vision.icon_native_size", "must be 0 or positive")
    check(
        v.icon_style in ("auto", "gear", "badge"),
        "vision.icon_style",
        'must be "auto", "gear" or "badge"',
    )
    check(a.capture in ("game", "device"), "audio.capture", 'must be "game" or "device"')
    check(0.0 < a.bite_threshold <= 1.0, "audio.bite_threshold", "must be in (0, 1]")
    check(a.refractory_s >= 0.0, "audio.refractory_s", "must be 0 or positive")
    r = cfg.run
    check(r.icon_timeout_s > 0, "run.icon_timeout_s", "must be positive")
    check(
        CAST_TIMEOUT_MIN_S <= r.cast_timeout_s <= CAST_TIMEOUT_MAX_S,
        "run.cast_timeout_s",
        f"must be between {CAST_TIMEOUT_MIN_S:g} and {CAST_TIMEOUT_MAX_S:g} seconds",
    )
    check(r.loot_timeout_s > 0, "run.loot_timeout_s", "must be positive")
    check(r.pause_min_s >= 0, "run.pause_min_s", "must be 0 or positive")
    check(r.pause_min_s <= r.pause_max_s, "run.pause_min_s", "must not exceed run.pause_max_s")
    check(10 <= r.key_hold_ms <= 500, "run.key_hold_ms", "must be between 10 and 500")
    b = cfg.behavior
    for lo, hi in (
        ("break_every_min_minutes", "break_every_max_minutes"),
        ("break_min_minutes", "break_max_minutes"),
        ("reaction_min_ms", "reaction_max_ms"),
    ):
        check(getattr(b, lo) >= 0, f"behavior.{lo}", "must be 0 or positive")
        check(getattr(b, lo) <= getattr(b, hi), f"behavior.{lo}", f"must not exceed behavior.{hi}")
    check(0.0 <= b.skip_bite_chance < 1.0, "behavior.skip_bite_chance", "must be in [0, 1)")
    check(0.0 <= b.jump_chance <= 1.0, "behavior.jump_chance", "must be in [0, 1]")
    check(
        b.key_hold_jitter_ms >= 0 and r.key_hold_ms - b.key_hold_jitter_ms >= 10,
        "behavior.key_hold_jitter_ms",
        "must be 0 or positive and leave run.key_hold_ms - jitter at 10 or more",
    )
    check(is_supported_key(b.jump_key), "behavior.jump_key", "must be a supported key name")
    f = cfg.buffs
    for what in ("lure", "food"):
        key = getattr(f, f"{what}_key")
        check(not key or is_supported_key(key), f"buffs.{what}_key",
              "must be empty or a supported key name")  # fmt: skip
        check(getattr(f, f"{what}_minutes") > 0, f"buffs.{what}_minutes", "must be positive")
        check(
            0 <= getattr(f, f"{what}_wait_s") <= BUFF_WAIT_MAX_S,
            f"buffs.{what}_wait_s",
            f"must be between 0 and {BUFF_WAIT_MAX_S:g} seconds",
        )
        check(0 <= getattr(f, f"{what}_icon_y") < 1, f"buffs.{what}_icon_y", "must be in [0, 1)")


def to_toml(cfg: Config) -> str:
    return tomli_w.dumps(asdict(cfg))
