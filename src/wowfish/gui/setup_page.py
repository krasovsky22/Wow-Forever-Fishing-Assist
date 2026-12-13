"""Setup tab: prerequisites, keys, audio device with a live meter, calibration, bite check."""

from __future__ import annotations

from typing import Any

from wowfish.config import BUFF_WAIT_MAX_S, CAST_TIMEOUT_MAX_S, CAST_TIMEOUT_MIN_S
from wowfish.gui import image, theme
from wowfish.gui.presenter import (
    CALIBRATE_WATCH_S,
    CalibrateDone,
    IconGrab,
    Presenter,
    VerifyDone,
    View,
    WorkerFailed,
)

STEPS = (
    ("Stand at the water", "with Fishing on an action bar key (the cast key)."),
    ("Bind Interact With Target", "Options > Keybindings > Targeting, to the interact key."),
    ("Turn on Auto Loot", "Options > Controls."),
    ("Show the icon over the bobber", "type /console SoftTargetIconGameObject 1 once."),
    ("Quiet the game", "set Ambience and Music to 0 so the splash is easy to hear."),
    ("Optional: lure and food", "put a lure macro (/use the lure, then /use 16) and buff "
     "food on keys, and enter them under Lure and food."),
    ("Optional: a quit macro", "put /quit on a key and enter it as the quit key; the bot "
     "presses it when the time limit runs out."),
)  # fmt: skip
BUFF_NAMES = ("lure", "food")
BUFFS_HINT = "Pick icon: have the buff up, click Pick, switch to the game; it is grabbed after 5 s."
CHECKLIST_FOOTER = "Then press Start fishing on the Fish tab."
RECAST_HINT = "Recast after: 1-2 s more than a cast lasts in the game."
VERIFY_HINT = "Click, then fish by hand until a fish bites (records for 60 s)."
CALIBRATE_HINT = (
    f"Click, then cast in the game: it watches for the interact icon for up to "
    f"{CALIBRATE_WATCH_S:g} s."
)
NOTE_WRAP = 460


class SetupPage:
    def __init__(self, parent: Any, presenter: Presenter) -> None:
        import tkinter as tk

        import ttkbootstrap as tb

        self.p = presenter
        self.frame = tb.Frame(parent, padding=(4, 14, 4, 4))
        cols = tb.Frame(self.frame)
        cols.pack(fill="both", expand=True)
        cols.columnconfigure(0, weight=4, uniform="col")
        cols.columnconfigure(1, weight=5, uniform="col")
        left, right = tb.Frame(cols), tb.Frame(cols)
        left.grid(row=0, column=0, sticky="nsew")
        right.grid(row=0, column=1, sticky="nsew", padx=(14, 0))

        def note(parent: Any, text: str = "") -> Any:
            return tb.Label(
                parent, text=text, style="CardMuted.TLabel", wraplength=NOTE_WRAP, justify="left"
            )

        # -- before you start ---------------------------------------------------------------
        steps, body = theme.card(left, "Before you start", "In the game, once.")
        steps.pack(fill="x")
        body.columnconfigure(1, weight=1)
        for i, (title, detail) in enumerate(STEPS):
            tb.Label(body, text=str(i + 1), style="Badge.TLabel", width=2).grid(
                row=i, column=0, sticky="nw", pady=2
            )
            tb.Label(
                body, text=f"{title}: {detail}", style="Card.TLabel", wraplength=340,
                justify="left",
            ).grid(row=i, column=1, sticky="w", pady=2)  # fmt: skip
        note(body, CHECKLIST_FOOTER).grid(row=len(STEPS), column=0, columnspan=2, sticky="w",
                                          pady=(8, 0))  # fmt: skip
        for w in body.grid_slaves(row=len(STEPS)):
            w.configure(wraplength=360)

        # -- keys and timing ------------------------------------------------------------------
        keys_card, body = theme.card(
            left, "Keys and timing", "Key names: a letter, digit, F1-F12, or space."
        )
        keys_card.pack(fill="x", pady=(14, 0))
        self.cast = self._field(body, 0, 0, "Cast", presenter.cfg.game.cast_key)
        self.interact = self._field(body, 0, 1, "Interact", presenter.cfg.game.interact_key)
        self.quit = self._field(body, 0, 2, "Quit (optional)", presenter.cfg.game.quit_key)
        self.minutes = self._field(
            body, 2, 0, "Stop after (min, 0 = never)", str(presenter.cfg.game.session_minutes),
            spin=(0, 1440, 15),
        )  # fmt: skip
        self.recast = self._field(
            body, 2, 1, "Recast after (s)", f"{presenter.cfg.run.cast_timeout_s:g}",
            spin=(CAST_TIMEOUT_MIN_S, CAST_TIMEOUT_MAX_S, 1),
        )  # fmt: skip
        for w in (self.cast, self.interact, self.quit, self.minutes, self.recast):
            w.bind("<Return>", lambda _e: self._save_all())
        tb.Button(body, text="Save", command=self._save_all, bootstyle="primary", width=8).grid(
            row=3, column=2, sticky="e"
        )
        self.mini_bar = tk.BooleanVar(value=presenter.cfg.gui.mini_bar)
        tb.Checkbutton(
            body,
            text="Show a mini bar over the game while fishing",
            variable=self.mini_bar,
            command=self._save_mini_bar,
            style="Card.TCheckbutton",
        ).grid(row=4, column=0, columnspan=3, sticky="w", pady=(10, 0))
        self.check_updates = tk.BooleanVar(value=presenter.cfg.updates.check)
        tb.Checkbutton(
            body,
            text="Check for updates when the window opens",
            variable=self.check_updates,
            command=self._save_check_updates,
            style="Card.TCheckbutton",
        ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(6, 0))
        self.keys_note = self.limit_note = self.recast_note = note(body, RECAST_HINT)
        self.keys_note.configure(wraplength=360)
        self.keys_note.grid(row=6, column=0, columnspan=3, sticky="w", pady=(8, 0))

        reset_row = tb.Frame(left)
        reset_row.pack(fill="x", pady=(14, 0))
        self.reset_button = tb.Button(
            reset_row, text="Reset settings", command=self._reset_settings, bootstyle="secondary"
        )
        self.reset_button.pack(side="right")
        tb.Button(
            reset_row, text="Create desktop shortcut", command=self._create_shortcut,
            bootstyle="secondary",
        ).pack(side="left")  # fmt: skip

        # -- audio ----------------------------------------------------------------------------
        audio, body = theme.card(right, "Audio", "What the bot listens to for the splash.")
        audio.pack(fill="x")
        body.columnconfigure(0, weight=1)
        self.devices = presenter.audio_devices()
        self.device = tb.Combobox(body, values=[d.name for d in self.devices], state="readonly")
        self._pick_device()
        self.device.grid(row=0, column=0, sticky="ew")
        tb.Button(
            body, text="Use and listen", command=self._save_device, bootstyle="secondary"
        ).grid(row=0, column=1, padx=(10, 0))
        meter_row = tb.Frame(body, style="CardBody.TFrame")
        meter_row.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        tb.Label(meter_row, text="Level", style="Card.TLabel").pack(side="left")
        self.meter = tb.Progressbar(meter_row, maximum=100, value=0, bootstyle="info", length=200)
        self.meter.pack(side="left", padx=10)
        self.level_text = tb.Label(meter_row, text="", style="CardMuted.TLabel")
        self.level_text.pack(side="left")
        self._meter_error = ""

        tb.Separator(body).grid(row=2, column=0, columnspan=2, sticky="ew", pady=12)
        bite_row = tb.Frame(body, style="CardBody.TFrame")
        bite_row.grid(row=3, column=0, columnspan=2, sticky="ew")
        tb.Label(bite_row, text="Bite threshold", style="Card.TLabel").pack(side="left")
        self.bite = tb.Entry(bite_row, width=6)
        self.bite.insert(0, f"{presenter.cfg.audio.bite_threshold:.2f}")
        self.bite.pack(side="left", padx=8)
        self.bite.bind("<Return>", lambda _e: self._save_bite())
        tb.Button(bite_row, text="Save", command=self._save_bite, bootstyle="primary").pack(
            side="left"
        )
        self.bite_note = note(body, "A splash must score at least this to count.")
        self.bite_note.grid(row=4, column=0, columnspan=2, sticky="w", pady=(6, 0))
        verify_row = tb.Frame(body, style="CardBody.TFrame")
        verify_row.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        self.verify_button = tb.Button(
            verify_row, text="Check the bite (60 s)", command=self._verify, bootstyle="info"
        )
        self.verify_button.pack(side="left")
        self._meter_was_on = False
        self.verify_note = tb.Label(
            verify_row, text=VERIFY_HINT, style="CardMuted.TLabel", wraplength=300,
            justify="left",
        )  # fmt: skip
        self.verify_note.pack(side="left", padx=(10, 0))

        # -- lure and food --------------------------------------------------------------------
        buffs_card, body = theme.card(
            right, "Lure and food (optional)",
            "Used again each time they run out. With a picked icon the bot checks the buff bar "
            "before every cast and waits until the buff shows; without one it goes by the "
            "minutes.",
        )  # fmt: skip
        buffs_card.pack(fill="x", pady=(14, 0))
        for col, text in enumerate(("Use", "Key", "Lasts (min)", "Wait (s)", "Buff icon")):
            tb.Label(body, text=text, style="CardMuted.TLabel").grid(
                row=0, column=col, sticky="w", padx=(0 if col == 0 else 8, 0)
            )
        self.buff_rows: dict[str, dict[str, Any]] = {}
        for row, name in enumerate(BUFF_NAMES, start=1):
            self.buff_rows[name] = self._buff_row(body, row, name)
        save_row = tb.Frame(body, style="CardBody.TFrame")
        save_row.grid(row=3, column=0, columnspan=5, sticky="ew", pady=(8, 0))
        tb.Button(save_row, text="Save", command=self._save_buffs, bootstyle="primary",
                  width=8).pack(side="right")  # fmt: skip
        self.buffs_note = tb.Label(
            save_row, text=BUFFS_HINT, style="CardMuted.TLabel", wraplength=380, justify="left"
        )
        self.buffs_note.pack(side="left")

        # -- calibration ----------------------------------------------------------------------
        cal, body = theme.card(right, "Gear icon", "What the bot looks for over the bobber.")
        cal.pack(fill="both", expand=True, pady=(14, 0))
        buttons = tb.Frame(body, style="CardBody.TFrame")
        buttons.pack(fill="x")
        self.cal_button = tb.Button(
            buttons, text="Calibrate", command=self._calibrate, bootstyle="info"
        )
        self.cal_button.pack(side="left")
        self.save_cal = tb.Button(
            buttons, text="Save calibration", command=self._save_cal, bootstyle="primary",
            state="disabled",
        )  # fmt: skip
        self.save_cal.pack(side="left", padx=(10, 0))
        size = presenter.cfg.vision.icon_size_px
        current = f"Saved: {size} px. " if size > 0 else "Not calibrated yet. "
        self.cal_note = note(body, current + CALIBRATE_HINT)
        self.cal_note.pack(anchor="w", pady=(8, 0))
        self.cal_image = tb.Label(body, style="Card.TLabel")
        self.cal_image.pack(anchor="w", pady=(8, 0))
        self._photo = None

    def _pick_device(self) -> None:
        """Select the configured audio device in the list, else the system default."""
        current = self.p.cfg.audio.device
        pick = next(
            (i for i, d in enumerate(self.devices) if current and current in (d.id, d.name)), None
        )
        if pick is None:
            default = self.p.default_device()
            pick = self.devices.index(default) if default in self.devices else None
        if pick is not None:
            self.device.current(pick)

    def load_values(self) -> None:
        """Show the presenter's settings in every field (after a reset)."""
        cfg = self.p.cfg
        for entry, value in (
            (self.cast, cfg.game.cast_key),
            (self.interact, cfg.game.interact_key),
            (self.quit, cfg.game.quit_key),
            (self.bite, f"{cfg.audio.bite_threshold:.2f}"),
        ):
            entry.delete(0, "end")
            entry.insert(0, value)
        self.minutes.set(cfg.game.session_minutes)
        self.recast.set(f"{cfg.run.cast_timeout_s:g}")
        for name, w in self.buff_rows.items():
            w["on"].set(getattr(cfg.buffs, f"{name}_on"))
            w["key"].delete(0, "end")
            w["key"].insert(0, getattr(cfg.buffs, f"{name}_key"))
            w["minutes"].set(f"{getattr(cfg.buffs, f'{name}_minutes'):g}")
            w["wait"].set(f"{getattr(cfg.buffs, f'{name}_wait_s'):g}")
            self._show_icon(name)
        self.buffs_note.configure(text=BUFFS_HINT)
        self.mini_bar.set(cfg.gui.mini_bar)
        self.check_updates.set(cfg.updates.check)
        self._pick_device()
        self.keys_note.configure(text=RECAST_HINT)
        size = cfg.vision.icon_size_px
        current = f"Saved: {size} px. " if size > 0 else "Not calibrated yet. "
        self.cal_note.configure(text=current + CALIBRATE_HINT)
        self.cal_image.configure(image="")
        self._photo = None
        self.save_cal.configure(state="disabled")

    @staticmethod
    def _field(
        parent: Any, row: int, column: int, label: str, value: str,
        spin: tuple[float, float, float] | None = None,
    ) -> Any:  # fmt: skip
        """A muted label over an entry (or a spinbox), in a grid cell of a card."""
        import ttkbootstrap as tb

        pad = (0 if column == 0 else 12, 0)
        tb.Label(parent, text=label, style="CardMuted.TLabel").grid(
            row=row, column=column, sticky="w", padx=pad, pady=(8 if row else 0, 2)
        )
        if spin is None:
            entry = tb.Entry(parent, width=10)
            entry.insert(0, value)
        else:
            lo, hi, step = spin
            entry = tb.Spinbox(parent, from_=lo, to=hi, increment=step, width=8)
            entry.set(value)
        entry.grid(row=row + 1, column=column, sticky="w", padx=pad)
        return entry

    # -- actions ----------------------------------------------------------------------------

    def _save_keys(self) -> None:
        try:
            self.p.save_keys(self.cast.get(), self.interact.get(), self.quit.get())
            self.keys_note.configure(text="Saved.")
        except ValueError as e:
            self.keys_note.configure(text=str(e))

    def _save_mini_bar(self) -> None:
        on = bool(self.mini_bar.get())
        self.p.save_mini_bar(on)
        bar = "a mini bar over the game" if on else "the main window"
        self.keys_note.configure(text=f"Saved: from the next Start, fishing shows {bar}.")

    def _save_check_updates(self) -> None:
        on = bool(self.check_updates.get())
        self.p.save_updates(check=on)
        when = "each time the window opens" if on else "only when you click Check for updates"
        self.keys_note.configure(text=f"Saved: the app looks for a new version {when}.")

    def _save_all(self) -> None:
        """Save the keys, then the time limit and recast time; one note says how it went."""
        try:
            self.p.save_keys(self.cast.get(), self.interact.get(), self.quit.get())
        except ValueError as e:
            self.keys_note.configure(text=f"keys: {e}")
            return
        self._save_session()

    def _buff_row(self, parent: Any, row: int, name: str) -> dict[str, Any]:
        """One row of the Lure and food card: key, minutes, wait, the icon and its buttons."""
        import tkinter as tk

        import ttkbootstrap as tb

        b = self.p.cfg.buffs
        on = tk.BooleanVar(value=getattr(b, f"{name}_on"))
        tb.Checkbutton(
            parent, text=name.capitalize(), variable=on, style="Card.TCheckbutton",
            command=lambda: self._toggle_buff(name),
        ).grid(row=row, column=0, sticky="w", pady=(6, 0))  # fmt: skip
        key = tb.Entry(parent, width=6)
        key.insert(0, getattr(b, f"{name}_key"))
        minutes = tb.Spinbox(parent, from_=1, to=120, increment=1, width=5)
        minutes.set(f"{getattr(b, f'{name}_minutes'):g}")
        wait = tb.Spinbox(parent, from_=0, to=BUFF_WAIT_MAX_S, increment=1, width=5)
        wait.set(f"{getattr(b, f'{name}_wait_s'):g}")
        for col, w in enumerate((key, minutes, wait), start=1):
            w.grid(row=row, column=col, sticky="w", padx=(8, 0), pady=(6, 0))
            w.bind("<Return>", lambda _e: self._save_buffs())
        icon_cell = tb.Frame(parent, style="CardBody.TFrame")
        icon_cell.grid(row=row, column=4, sticky="w", padx=(8, 0), pady=(6, 0))
        preview = tb.Label(icon_cell, text="none", style="CardMuted.TLabel", width=5)
        preview.pack(side="left")
        pick = tb.Button(icon_cell, text="Pick", bootstyle="info-outline",
                         command=lambda: self._pick_icon(name))  # fmt: skip
        pick.pack(side="left", padx=(6, 0))
        clear = tb.Button(icon_cell, text="Clear", bootstyle="secondary-outline",
                          command=lambda: self._clear_icon(name))  # fmt: skip
        clear.pack(side="left", padx=(6, 0))
        widgets = {"on": on, "key": key, "minutes": minutes, "wait": wait, "preview": preview,
                   "pick": pick, "clear": clear, "photo": None}  # fmt: skip
        self.buff_rows = getattr(self, "buff_rows", {})
        self.buff_rows[name] = widgets
        self._show_icon(name)
        return widgets

    def _show_icon(self, name: str) -> None:
        w = self.buff_rows[name]
        png = self.p.buff_icon_png(name)
        if png is None:
            w["photo"] = None
            w["preview"].configure(image="", text="none")
            w["clear"].configure(state="disabled")
            return
        photo = image.photo_from_png(png)
        while photo.height() > 32:  # keep the row short
            photo = photo.subsample(2)
        w["photo"] = photo
        w["preview"].configure(image=photo, text="")
        w["clear"].configure(state="normal")

    def _toggle_buff(self, name: str) -> None:
        on = bool(self.buff_rows[name]["on"].get())
        self.p.save_buff_on(name, on)
        state = "on" if on else "off: not used, its key and icon are kept"
        self.buffs_note.configure(text=f"{name.capitalize()} {state}; from the next Start.")

    def _save_buffs(self) -> None:
        w = self.buff_rows
        try:
            self.p.save_buffs(
                w["lure"]["key"].get(), w["lure"]["minutes"].get(), w["lure"]["wait"].get(),
                w["food"]["key"].get(), w["food"]["minutes"].get(), w["food"]["wait"].get(),
            )  # fmt: skip
        except ValueError as e:
            self.buffs_note.configure(text=str(e))
            return
        self.buffs_note.configure(text="Saved; used from the next Start.")

    def _pick_icon(self, name: str) -> None:
        for row in self.buff_rows.values():
            row["pick"].configure(state="disabled")
        self.p.grab_for_icon(name)

    def _clear_icon(self, name: str) -> None:
        self.p.clear_buff_icon(name)
        self._show_icon(name)
        self.buffs_note.configure(
            text=f"{name.capitalize()} icon cleared; it goes by the minutes from the next Start."
        )

    def _icon_grabbed(self, name: str, frame: Any) -> None:
        from wowfish.gui.icon_picker import IconPicker

        def keep(box: Any) -> str | None:
            try:
                self.p.save_buff_icon(name, frame, box)
            except ValueError as e:
                return str(e)
            self._show_icon(name)
            self.buffs_note.configure(
                text=f"{name.capitalize()} icon saved; used from the next Start."
            )
            return None

        title = "Pick the Well Fed icon" if name == "food" else "Pick the lure's icon"
        IconPicker(self.frame, frame, title, keep)

    def _save_session(self) -> None:
        """Save both session settings; the note says what was saved or what is wrong."""
        problems = []
        try:
            self.p.save_session_minutes(int(self.minutes.get()))
        except ValueError:
            problems.append("time limit: enter whole minutes, 0 for never")
        try:
            self.p.save_cast_timeout(self.recast.get())
        except ValueError as e:
            problems.append(f"recast: {e}")
        if problems:
            self.limit_note.configure(text="; ".join(problems))
            return
        quit_key = self.p.cfg.game.quit_key
        then = f"; at the time limit the bot presses {quit_key} to quit" if quit_key else ""
        self.limit_note.configure(text=f"Saved; used from the next Start{then}.")

    def _selected_device(self) -> str | None:
        i = self.device.current()
        return self.devices[i].id if 0 <= i < len(self.devices) else None

    def _save_device(self) -> None:
        sel = self._selected_device()
        if sel is not None:
            self.p.save_audio_device(sel)
            self._meter_error = ""
            self.p.start_meter(sel)

    def _verify(self) -> None:
        self._meter_was_on = self.p.meter_running
        self.p.stop_meter()  # the recording shows its own level on the meter
        self.verify_button.configure(state="disabled")
        self.verify_note.configure(text="Starting the recording...")
        self.p.record_and_verify(60.0, self._selected_device())

    def _calibrate(self) -> None:
        self.cal_button.configure(state="disabled")
        self.save_cal.configure(state="disabled")
        self.cal_note.configure(text="Starting...")
        self.p.grab_and_calibrate()

    def _save_bite(self) -> None:
        try:
            saved = self.p.save_bite_threshold(self.bite.get())
        except ValueError as e:
            self.bite_note.configure(text=str(e))
            return
        self.bite_note.configure(text=f"saved {saved:.2f}; used from the next Start")

    def _save_cal(self) -> None:
        self.p.save_calibration()
        self.cal_note.configure(text=self.cal_note.cget("text") + "  (saved)")

    def _create_shortcut(self) -> None:
        """Put a shortcut to the app on the desktop; a dialog says where, or why not."""
        from tkinter import messagebox

        from wowfish.shortcut import ShortcutError

        title = "Create desktop shortcut"
        try:
            path = self.p.create_desktop_shortcut()
        except ShortcutError as e:
            messagebox.showerror(title, f"Could not make the shortcut: {e}", parent=self.frame)
            return
        messagebox.showinfo(title, f"Shortcut created:\n{path}", parent=self.frame)

    def _reset_settings(self) -> None:
        """Ask, then put every setting back to its default; the old file is kept as a .bak."""
        from tkinter import messagebox

        if self.p.running:
            messagebox.showinfo("Reset settings", "Stop fishing first.", parent=self.frame)
            return
        sure = messagebox.askyesno(
            "Reset settings",
            "Put every setting back to its default?\n\nKeys, time limits, the audio device, "
            "the bite threshold and the icon calibration all go back to their defaults. Your "
            "current settings are kept as a backup (config.toml.bak).",
            icon="warning",
            parent=self.frame,
        )
        if not sure:
            return
        try:
            backup = self.p.reset_config()
        except (OSError, RuntimeError) as e:
            messagebox.showerror("Reset settings", f"Could not reset: {e}", parent=self.frame)
            return
        self.load_values()
        kept = f"\n\nYour old settings are in {backup}." if backup else ""
        messagebox.showinfo("Reset settings", "Settings are back to their defaults." + kept,
                            parent=self.frame)  # fmt: skip

    # -- rendering --------------------------------------------------------------------------

    def render(self, view: View) -> None:
        self.reset_button.configure(state="disabled" if view.running else "normal")
        pct = max(0.0, min(100.0, (view.level_dbfs + 60.0) / 60.0 * 100.0))
        self.meter.configure(value=pct)
        if not view.listening:
            self.level_text.configure(
                text=self._meter_error or "not listening (press Use and listen)"
            )
        else:
            level = "silent" if view.level_dbfs <= -60 else f"{view.level_dbfs:5.1f} dBFS"
            best = max(view.last_scores.values(), default=None)
            score = f"   bite score {best:.2f}" if best is not None and best > -1.0 else ""
            self.level_text.configure(text=level + score)
        if view.verify_status:
            self.verify_note.configure(text=view.verify_status)
        if view.icon_status:
            self.buffs_note.configure(text=view.icon_status)
        if view.calibrate_status:
            self.cal_note.configure(text=view.calibrate_status)
        for item, line in zip(view.log_events, view.new_lines, strict=True):
            match item:
                case CalibrateDone(calibration=cal):
                    self._photo = image.photo_from_png(item.thumbnail_png)
                    if self._photo.width() > 360:  # keep the Setup tab on one screen
                        self._photo = self._photo.subsample(2)
                    self.cal_image.configure(image=self._photo)
                    if cal.valid:
                        self.cal_note.configure(
                            text=f"Found it: {cal.icon_size_px} px, score {cal.score:.2f}. "
                            "Save calibration to keep it."
                        )
                        self.save_cal.configure(state="normal")
                    else:
                        self.cal_note.configure(
                            text=f"No interact icon seen in {CALIBRATE_WATCH_S:g} s. "
                            "Is SoftTargetIconGameObject on "
                            "and the bobber close enough to interact with? Try again."
                        )
                    self.cal_button.configure(state="normal")
                case VerifyDone(report=report):
                    self.verify_note.configure(text=line)
                    if report.stands_out:  # suggest, but only Save changes the config
                        self.bite.delete(0, "end")
                        self.bite.insert(0, f"{report.threshold:.2f}")
                        self.bite_note.configure(text="suggested by the bite check; Save to use it")
                    self._verify_finished()
                case WorkerFailed(what="verify the bite"):
                    self.verify_note.configure(text=line)
                    self._verify_finished()
                case IconGrab(name=name, frame=frame):
                    self.buffs_note.configure(text="Pick the icon in the new window.")
                    self._enable_picks()
                    self._icon_grabbed(name, frame)
                case WorkerFailed(what="grab the game"):
                    self.buffs_note.configure(text=line)
                    self._enable_picks()
                case WorkerFailed(what="calibrate"):
                    self.cal_note.configure(text=line)
                    self.cal_button.configure(state="normal")
                case WorkerFailed():
                    self._meter_error = line

    def _enable_picks(self) -> None:
        for row in self.buff_rows.values():
            row["pick"].configure(state="normal")

    def _verify_finished(self) -> None:
        self.verify_button.configure(state="normal")
        if self._meter_was_on:
            self._meter_was_on = False
            self.p.start_meter(self._selected_device())
