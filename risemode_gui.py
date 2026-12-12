#!/usr/bin/env python3
"""
Settings GUI for the Risemode smart screen panel: pick a background image
(or default to the live desktop wallpaper) and toggle which sensors are
shown, with a live preview of exactly what panel_render.py would send to
the panel.

Apply just writes panel_render.CONFIG_PATH - the running risemode-screen
service picks it up on its very next frame (get_config() is cached by
mtime and reloads automatically), no restart needed.
"""
import os
import subprocess
import tkinter as tk
from tkinter import colorchooser, filedialog, font as tkfont, ttk

from PIL import ImageDraw, ImageTk

import panel_render as pr

PREVIEW_HEIGHT = 900  # initial size; the preview pane resizes with the window
PREVIEW_WIDTH = round(pr.WIDTH * PREVIEW_HEIGHT / pr.HEIGHT)
SNAP_SCREEN_PX = 8  # how close (on screen) a dragged widget's center has to get to
                    # the canvas center before it snaps onto it
GUIDE_COLOR = "#ff4081"  # the center guide lines shown while snapped
BRIGHTNESS_SAVE_MS = 120  # while dragging the brightness slider: how often it saves
THEME_POLL_MS = 2000  # how often to check whether the system switched light/dark
PREVIEW_REFRESH_MS = 250  # low enough for the marquee scroll and the clock
                          # seconds to look live in the preview


def system_ui_font():
    """(family, size in points) of the desktop's interface font, so the app
    looks like the rest of the system: GNOME's `font-name` (e.g. "Inter 10")
    scaled by its `text-scaling-factor`. Anywhere that can't be read (not
    GNOME, no gsettings) it's Tk's own default font, which already follows
    the X resources/Xft settings."""
    def gsetting(key):
        try:
            out = subprocess.check_output(
                ["gsettings", "get", "org.gnome.desktop.interface", key],
                timeout=1, stderr=subprocess.DEVNULL,
            ).decode().strip()
        except (subprocess.SubprocessError, OSError):
            return None
        return out.strip("'\"")

    family = size = None
    name = gsetting("font-name")
    if name:
        head, _, tail = name.rpartition(" ")
        try:
            family, size = head, float(tail)
        except ValueError:
            family = size = None
    if not family:
        default = tkfont.nametofont("TkDefaultFont")
        family, size = default.cget("family"), abs(default.cget("size"))
    try:
        scale = float(gsetting("text-scaling-factor") or 1)
    except ValueError:
        scale = 1
    return family, max(6, round(size * min(max(scale, 0.5), 3)))
FRAME_PADDING = 18   # controls' own outer inset, and the margin Live
                     # preview gets to line its own border up with the
                     # other sections' in horizontal mode (see below)
SECTION_PADDING = 12  # every section LabelFrame's internal border-to-
                      # content padding (Display, Background, Sensors,
                      # Colors, Live preview) - kept as one constant so
                      # they can't drift out of sync with each other
SECTION_GAP = 16  # vertical gap after each section (including the last,
                  # Colors) before whatever comes next

# Matches install.sh's StartupWMClass= so a dock/taskbar can associate the
# running window with the .desktop entry (and its icon) instead of falling
# back to a generic one.
WM_CLASS = "risemode-settings"
ICON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.png")


PALETTES = {
    "light": {
        "bg": "#f2f2f2", "fg": "#2e2e2e", "field": "#ffffff", "button": "#e2e2e2",
        "button_hover": "#d6d6d6", "border": "#b5b5b5", "muted": "#777777",
        "disabled": "#9b9b9b", "trough": "#b9b9b9", "switch_off": "#b0b0b0",
        "switch_disabled": "#d5d5d5", "accent": "#3584e4",
    },
    "dark": {
        "bg": "#2b2b2b", "fg": "#eeeeee", "field": "#383838", "button": "#3d3d3d",
        "button_hover": "#4a4a4a", "border": "#565656", "muted": "#9a9a9a",
        "disabled": "#777777", "trough": "#555555", "switch_off": "#666666",
        "switch_disabled": "#444444", "accent": "#3584e4",
    },
}


def system_prefers_dark():
    """Whether the desktop is in dark mode: GNOME's `color-scheme`, or -
    on releases that predate it - whether the GTK theme's name says "dark".
    Light when neither can be read."""
    def gsetting(key):
        try:
            return subprocess.check_output(
                ["gsettings", "get", "org.gnome.desktop.interface", key],
                timeout=1, stderr=subprocess.DEVNULL,
            ).decode().strip().strip("'\"")
        except (subprocess.SubprocessError, OSError):
            return None

    scheme = gsetting("color-scheme")
    if scheme in ("prefer-dark", "prefer-light"):
        return scheme == "prefer-dark"
    return "dark" in (gsetting("gtk-theme") or "").lower()


class Switch(tk.Canvas):
    """An on/off switch (ttk has no such style built in on Linux) - draws a
    sliding knob on a pill-shaped track, toggled by a click anywhere on it.
    Takes a `variable`/`command` pair like ttk.Checkbutton does, so it drops
    in as a replacement without changing how callers wire it up."""
    ASPECT_RATIO = 40 / 22  # width:height - the original, fixed-size pill's
                            # own proportions, kept when scaling to a
                            # caller-given height instead of a fixed one
    ON_COLOR = "#4caf50"    # matches the Apply button's own "saved" flash
    OFF_COLOR = "#b0b0b0"
    KNOB_COLOR = "#ffffff"

    def __init__(self, master, variable, command=None, height=22):
        # height defaults to the original fixed size, but every call site
        # in this file passes SettingsApp's own measured row-text height
        # instead, so the switch reads as part of the same line as its
        # label rather than a small, disproportionate control beside it.
        self.HEIGHT = height
        self.WIDTH = round(height * self.ASPECT_RATIO)
        # Canvas is a plain Tk widget, not a themed ttk one - it won't pick
        # up the theme's background on its own, so it's looked up explicitly
        # to blend in with the ttk.Frame/LabelFrame it's always placed in.
        bg = ttk.Style().lookup("TFrame", "background") or master.cget("background")
        super().__init__(master, width=self.WIDTH, height=self.HEIGHT,
                          highlightthickness=0, bd=0, bg=bg, cursor="hand2")
        self.variable = variable
        self.command = command
        self.off_color = self.OFF_COLOR
        self.disabled_color = "#d5d5d5"
        self.bind("<Button-1>", self._on_click)
        variable.trace_add("write", lambda *_a: self._redraw())
        self._redraw()

    def _on_click(self, _event=None):
        if str(self["state"]) == "disabled":
            return
        self.variable.set(not self.variable.get())
        if self.command:
            self.command()

    def _redraw(self):
        self.delete("all")
        on = bool(self.variable.get())
        color = self.ON_COLOR if on else self.off_color
        if str(self["state"]) == "disabled":
            color = self.disabled_color
        r = self.HEIGHT / 2
        self.create_oval(0, 0, self.HEIGHT, self.HEIGHT, fill=color, outline=color)
        self.create_oval(self.WIDTH - self.HEIGHT, 0, self.WIDTH, self.HEIGHT,
                          fill=color, outline=color)
        self.create_rectangle(r, 0, self.WIDTH - r, self.HEIGHT, fill=color, outline=color)
        pad = 2
        knob_x = (self.WIDTH - self.HEIGHT) if on else 0
        self.create_oval(knob_x + pad, pad, knob_x + self.HEIGHT - pad, self.HEIGHT - pad,
                          fill=self.KNOB_COLOR, outline="#888888")

    def set_theme(self, bg, off_color, disabled_color):
        """Re-colors for a light/dark switch (bg blends into the row behind it)."""
        self.off_color, self.disabled_color = off_color, disabled_color
        super().configure(bg=bg)
        self._redraw()

    def configure(self, **kwargs):
        # "state" needs a re-draw (disabled renders grayed-out) on top of
        # whatever Canvas itself already does with it - not currently used
        # by any caller, but kept for parity with ttk.Checkbutton's API.
        if "state" in kwargs:
            super().configure(state=kwargs.pop("state"))
            self._redraw()
        if kwargs:
            super().configure(**kwargs)


class SettingsApp:
    def __init__(self, root):
        self.root = root
        root.title("Risemode Smart Screen Settings")
        root.geometry("1300x900")

        # Fonts follow the system's UI font and size. The named Tk fonts are
        # updated too, so anything not given an explicit font (entries,
        # combobox drop-downs, menus, ...) matches as well.
        self._font_family, self._font_size = system_ui_font()
        self._ui_fonts = {}
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont",
                     "TkCaptionFont", "TkSmallCaptionFont", "TkIconFont", "TkTooltipFont"):
            tkfont.nametofont(name).configure(family=self._font_family, size=self._font_size)
        default_font = self._ui_font()
        bold_font = self._ui_font(bold=True)
        style = ttk.Style()
        style.configure(".", font=default_font)
        style.configure("TLabelframe.Label", font=bold_font)
        style.configure("Heading.TLabel", font=bold_font)
        self._dark = system_prefers_dark()
        self._apply_theme()

        # How tall a Switch needs to be to match a row's own label text -
        # measured directly from a throwaway label at the app's actual
        # font/style rather than a hardcoded pixel guess, since Tk's point-
        # to-pixel scaling varies a lot with the display's DPI. A Label's
        # own reqheight is the font's full line box (ascent + descent + a
        # little internal leading) though, not the text's visible size -
        # matching a switch to that made it look oversized, since row text
        # like "CPU usage" only visually fills roughly its cap-height.
        # Cap-height commonly runs ~60% of a sans-serif font's full line
        # height, so that fraction of the measured line height is what
        # actually gets used as the target.
        probe = ttk.Label(root, text="Ag")
        root.update_idletasks()
        self._switch_height = round(probe.winfo_reqheight() * 0.6)
        probe.destroy()

        config = pr.get_config()

        # No bottom padding: each section already ends with its own
        # pady=(0, SECTION_GAP) below it (see Display/Background/Sensors/
        # Colors), so a padded bottom here would stack an extra
        # FRAME_PADDING on top of that just for the last one (Colors) -
        # inflating the gap between it and Live preview beyond what every
        # other inter-section gap actually is, in horizontal mode where
        # they stack.
        controls = ttk.Frame(root, padding=(FRAME_PADDING, FRAME_PADDING, FRAME_PADDING, 0))
        self.controls = controls

        # A LabelFrame, not a plain Frame, so it carries the same bordered,
        # titled look as Display/Background/Sensors/Colors - it was a bare
        # heading + image before, visually lighter-weight than every other
        # section. padding=SECTION_PADDING (not FRAME_PADDING) so its
        # border-to-content inset matches every other section's exactly.
        preview_frame = ttk.LabelFrame(root, text="Live preview", padding=SECTION_PADDING)
        preview_frame.columnconfigure(0, weight=1)
        preview_frame.rowconfigure(0, weight=1)
        self._preview_frame = preview_frame

        # Inner content holder so _on_preview_resize() can measure exactly
        # the space actually available to the image/Apply button - querying
        # preview_frame's own winfo_height() directly would also include
        # its border and title-label reservation, which isn't part of the
        # padding it was given and can't be read back out reliably.
        preview_body = ttk.Frame(preview_frame)
        preview_body.grid(row=0, column=0, sticky="nsew")
        preview_body.columnconfigure(0, weight=1)
        preview_body.rowconfigure(0, weight=1)
        self._preview_body = preview_body

        # --- Display --- (first: orientation affects every other section's
        # layout, including where the preview itself ends up - see
        # _apply_layout_mode())
        display_frame = ttk.LabelFrame(controls, text="Display Settings", padding=SECTION_PADDING)
        display_frame.pack(fill="x", pady=(0, SECTION_GAP))

        self.orientation = tk.StringVar(value=config.get("orientation", "vertical"))
        self._orientation_by_label = {v: k for k, v in pr.ORIENTATION_LABELS.items()}
        orientation_row = ttk.Frame(display_frame)
        orientation_row.pack(fill="x")
        ttk.Label(orientation_row, text="Orientation:", width=11).pack(side="left")
        # Invert sits at the right edge; packed before the combobox so the
        # combobox (fill/expand) takes whatever width is left over.
        self.invert = tk.BooleanVar(value=config.get("invert", False))
        Switch(orientation_row, variable=self.invert,
               height=self._switch_height).pack(side="right")
        ttk.Label(orientation_row, text="Invert").pack(side="right", padx=(6, 6))
        self.orientation_combo = ttk.Combobox(
            orientation_row, values=list(pr.ORIENTATION_LABELS.values()),
            state="readonly", width=22,
        )
        self.orientation_combo.set(pr.ORIENTATION_LABELS[self.orientation.get()])
        self.orientation_combo.pack(side="left", padx=6, fill="x", expand=True)
        self.orientation_combo.bind("<<ComboboxSelected>>", self._on_orientation_selected)

        # Brightness: percent slider with a live readout. It's the panel's
        # backlight, so the preview can't show it - and unlike every other
        # setting it takes effect as you drag (see _on_brightness_change), not
        # on Apply, since that's the only way to see what a value looks like.
        self.brightness = tk.IntVar(value=pr.get_brightness(config))
        self._brightness_ready = False  # ignore the slider's initial set()
        self._brightness_save_job = None
        brightness_row = ttk.Frame(display_frame)
        brightness_row.pack(fill="x", pady=(6, 0))
        ttk.Label(brightness_row, text="Brightness:", width=11).pack(side="left")
        self._brightness_label = ttk.Label(brightness_row, width=5, anchor="e")
        self._brightness_label.pack(side="right")
        # tk.Scale rather than ttk.Scale: the themed slider knob is a thin
        # sliver here, this one has a chunky, clearly visible handle
        self._brightness_scale = tk.Scale(
            brightness_row, from_=pr.MIN_BRIGHTNESS, to=pr.MAX_BRIGHTNESS,
            orient="horizontal", showvalue=False, sliderlength=30, width=24,
            sliderrelief="raised", borderwidth=1, highlightthickness=0,
            bg="#4caf50", activebackground="#66bb6a", troughcolor="#a8a8a8",
            command=self._on_brightness_change,
        )
        self._brightness_scale.pack(side="left", padx=6, fill="x", expand=True)
        self._brightness_scale.set(self.brightness.get())
        self._brightness_ready = True

        # Margins: black border per side, in px. Stored per orientation like
        # the font sizes - the boxes show the current orientation's and swap
        # when it changes (see _sync_margin_vars). Pending until Apply, shown
        # live in the preview. Same -/+ boxes as Appearance's font sizes.
        self.margins = {o: dict(config["margins"][o]) for o in pr.ORIENTATIONS}
        self.margin_vars = {}
        self._loading_margins = False
        margin_grid = ttk.Frame(display_frame)
        margin_grid.pack(fill="x", pady=(6, 0))
        ttk.Label(margin_grid, text="Margins:", width=11).grid(row=0, column=0, sticky="w")
        for r, side in enumerate(pr.MARGIN_SIDES):
            var = tk.StringVar(value=str(self.margins[self.orientation.get()][side]))
            var.trace_add("write", lambda *_a, k=side: self._on_margin_edit(k))
            self.margin_vars[side] = var
            ttk.Label(margin_grid, text=pr.MARGIN_LABELS[side], width=7).grid(
                row=r, column=1, sticky="w", padx=(6, 0), pady=2)
            spin = ttk.Frame(margin_grid)
            spin.grid(row=r, column=2, sticky="w", pady=2)
            minus_btn = self._step_button(spin, "\u2212", lambda k=side: self._step_margin(k, -1))
            entry = ttk.Entry(spin, width=5, textvariable=var, justify="center")
            plus_btn = self._step_button(spin, "+", lambda k=side: self._step_margin(k, +1))
            for w in (minus_btn, entry, plus_btn):
                w.pack(side="left", padx=(0, 3) if w is not plus_btn else 0)
            self.root.update_idletasks()
            entry.pack_configure(
                ipady=max(0, (minus_btn.winfo_reqheight() - entry.winfo_reqheight()) // 2))
            ttk.Label(spin, text="px").pack(side="left", padx=(4, 0))
            # leaving the box with a half-typed/invalid value snaps it back
            entry.bind("<FocusOut>", lambda _e: self._sync_margin_vars())

        # --- Background ---
        wp_frame = ttk.LabelFrame(controls, text="Background", padding=SECTION_PADDING)
        wp_frame.pack(fill="x", pady=(0, SECTION_GAP))

        self.wp_mode = tk.StringVar(value=config["background_mode"])
        self.wp_path = tk.StringVar(value=config["wallpaper"] or "")
        self.game_mode_enabled = tk.BooleanVar(value=config.get("game_mode_enabled", False))
        self.game_api_key = tk.StringVar(value=config.get("steamgriddb_api_key", ""))
        self.game_image_source = tk.StringVar(value=config.get("game_image_source", "steamgriddb"))
        self._game_source_by_label = {v: k for k, v in pr.GAME_IMAGE_SOURCE_LABELS.items()}

        # Source: desktop wallpaper vs. custom image - a combobox rather than
        # radio buttons since it's a single either/or choice, not a set of
        # independent options worth showing all at once.
        self._wp_mode_by_label = {v: k for k, v in pr.BACKGROUND_MODE_LABELS.items()}
        self._wp_mode_row = ttk.Frame(wp_frame)
        self._wp_mode_row.pack(fill="x", pady=3)
        ttk.Label(self._wp_mode_row, text="Source:").pack(side="left")
        self.wp_mode_combo = ttk.Combobox(
            self._wp_mode_row, values=list(pr.BACKGROUND_MODE_LABELS.values()),
            state="readonly", width=26,
        )
        self.wp_mode_combo.set(pr.BACKGROUND_MODE_LABELS[self.wp_mode.get()])
        self.wp_mode_combo.pack(side="left", padx=6, fill="x", expand=True)
        self.wp_mode_combo.bind("<<ComboboxSelected>>", self._on_wp_mode_selected)

        # Only shown/packed at all in "custom" mode - not just disabled -
        # since it's meaningless otherwise.
        self.custom_row = ttk.Frame(wp_frame)
        self.wp_entry = ttk.Entry(self.custom_row, textvariable=self.wp_path, width=28)
        self.wp_entry.pack(side="left", fill="x", expand=True)
        self.wp_browse = ttk.Button(self.custom_row, text="Browse...", command=self._browse)
        self.wp_browse.pack(side="left", padx=(6, 0))

        # Game Mode is independent of the desktop/custom choice above - it
        # overlays a poster on top of whichever of those is picked, only
        # while a game is actually running - so it's a toggle, not a third
        # mutually-exclusive radio/combobox option.
        game_mode_row = ttk.Frame(wp_frame)
        game_mode_row.pack(fill="x", pady=(10, 3))
        ttk.Label(game_mode_row, text=pr.GAME_MODE_LABEL).pack(side="left")
        Switch(
            game_mode_row, variable=self.game_mode_enabled, command=self._sync_wp_state,
            height=self._switch_height,
        ).pack(side="right")

        self.game_source_row = ttk.Frame(wp_frame)
        self.game_source_row.pack(fill="x", padx=(20, 0), pady=(0, 3))
        ttk.Label(self.game_source_row, text="Images:").pack(side="left")
        self.game_source_combo = ttk.Combobox(
            self.game_source_row, values=list(pr.GAME_IMAGE_SOURCE_LABELS.values()),
            state="readonly", width=22,
        )
        self.game_source_combo.set(pr.GAME_IMAGE_SOURCE_LABELS[self.game_image_source.get()])
        self.game_source_combo.pack(side="left", padx=6, fill="x", expand=True)
        self.game_source_combo.bind("<<ComboboxSelected>>", self._on_game_source_selected)

        game_key_row = ttk.Frame(wp_frame)
        game_key_row.pack(fill="x", padx=(20, 0))
        self.game_key_row = game_key_row
        ttk.Label(game_key_row, text="API key:").pack(side="left")
        self.game_key_entry = ttk.Entry(
            game_key_row, textvariable=self.game_api_key, width=22, show="*", font=self._ui_font(-1)
        )
        self.game_key_entry.pack(side="left", padx=6, fill="x", expand=True)
        self.game_key_hint = ttk.Label(
            wp_frame, text="Get a free key at steamgriddb.com/profile/preferences",
            style="Muted.TLabel", padding=(20, 0, 0, 0), font=self._ui_font(-2)
        )
        self.game_key_hint.pack(anchor="w")
        self.game_status_label = ttk.Label(
            wp_frame, text="", style="Muted.TLabel", padding=(20, 4, 0, 0), font=self._ui_font(-2),
        )
        self.game_status_label.pack(anchor="w")

        self._sync_wp_state()

        # --- Colors ---
        colors_frame = ttk.LabelFrame(controls, text="Appearance", padding=SECTION_PADDING)
        colors_frame.pack(fill="x", pady=(0, SECTION_GAP))

        self.color_mode = tk.StringVar(value=config.get("color_mode", "custom"))
        self._color_mode_by_label = {v: k for k, v in pr.COLOR_MODE_LABELS.items()}
        mode_row = ttk.Frame(colors_frame)
        mode_row.pack(fill="x", pady=(0, 10))
        ttk.Label(mode_row, text="Colors:").pack(side="left")
        self.color_mode_combo = ttk.Combobox(
            mode_row, values=list(pr.COLOR_MODE_LABELS.values()),
            state="readonly", width=22,
        )
        self.color_mode_combo.set(pr.COLOR_MODE_LABELS[self.color_mode.get()])
        self.color_mode_combo.pack(side="left", padx=6, fill="x", expand=True)
        self.color_mode_combo.bind("<<ComboboxSelected>>", self._on_color_mode_selected)

        self.colors = {k: list(config["colors"][k]) for k in pr.COLOR_LABELS}
        # Text sizes are per orientation (the two layouts have different base
        # sizes), but the spinboxes only ever show the current orientation's -
        # they swap when the orientation combobox changes (see
        # _sync_font_size_vars). The separator is a line, so no size for it.
        self.font_sizes = {o: dict(config["font_sizes"][o]) for o in pr.ORIENTATIONS}
        self.font_size_vars = {}
        self._loading_font_sizes = False
        self.color_buttons = {}
        for key, label in pr.COLOR_LABELS.items():
            row = ttk.Frame(colors_frame)
            row.pack(fill="x", pady=3)
            ttk.Label(row, text=label, width=17).pack(side="left")
            btn = tk.Button(row, width=6, relief="solid", borderwidth=1,
                             command=lambda k=key: self._pick_color(k))
            btn.pack(side="left")
            self.color_buttons[key] = btn
            if key in pr.FONT_SIZE_ROLES:
                var = tk.StringVar(value=str(self.font_sizes[self.orientation.get()][key]))
                var.trace_add("write", lambda *_a, k=key: self._on_font_size_edit(k))
                self.font_size_vars[key] = var
                # Hand-rolled -/+ buttons around a plain entry: the themed
                # Spinbox's stacked arrows are only a few px tall here
                # Sized to match the color swatch's height: measure what each
                # widget wants by default and pad up the difference
                spin = ttk.Frame(row)
                spin.pack(side="left", padx=(12, 4))
                target_h = btn.winfo_reqheight()
                minus_btn = self._step_button(spin, "\u2212", lambda k=key: self._step_font_size(k, -1))
                entry = ttk.Entry(spin, width=4, textvariable=var, justify="center")
                plus_btn = self._step_button(spin, "+", lambda k=key: self._step_font_size(k, +1))
                for w in (minus_btn, entry, plus_btn):
                    w.pack(side="left", padx=(0, 3) if w is not plus_btn else 0)
                self.root.update_idletasks()
                for w in (minus_btn, plus_btn):
                    w.configure(pady=max(0, (target_h - w.winfo_reqheight()) // 2))
                entry.pack_configure(ipady=max(0, (target_h - entry.winfo_reqheight()) // 2))
                # leaving the box with a half-typed/invalid value snaps it
                # back to the last valid one instead of showing junk
                entry.bind("<FocusOut>", lambda _e: self._sync_font_size_vars())
                ttk.Label(row, text="px").pack(side="left")
        self._sync_color_mode_state()

        # --- Sensors / MangoHud Sensors / Extra Features ---
        # One shared self.sensor_vars across all three groups - each group
        # is just a separate LabelFrame, not a separate var dict (assigning
        # self.sensor_vars = {} per group would drop every switch but the
        # last group's, so their toggles would no longer reach the config).
        self.mangohud_when_active_only = tk.BooleanVar(
            value=config.get("mangohud_when_active_only", False)
        )
        self.sensor_vars = {}
        for title, labels in (
            ("Sensors", pr.SENSOR_LABELS),
            ("MangoHud Sensors", pr.MHSENSOR_LABELS),
            ("Extra Features", pr.EXTRA_LABELS),
        ):
            group = ttk.LabelFrame(controls, text=title, padding=SECTION_PADDING)
            group.pack(fill="x", pady=(0, SECTION_GAP))
            if title == "MangoHud Sensors":
                opt = ttk.Frame(group)
                opt.pack(fill="x", pady=(0, 6))
                ttk.Label(opt, text="Only while a game is running").pack(side="left")
                Switch(opt, variable=self.mangohud_when_active_only,
                       height=self._switch_height).pack(side="right")
            for key, label in labels.items():
                var = tk.BooleanVar(value=config["sensors"].get(key, True))
                self.sensor_vars[key] = var
                row = ttk.Frame(group)
                row.pack(fill="x", pady=3)
                ttk.Label(row, text=label).pack(side="left")
                Switch(row, variable=var, height=self._switch_height).pack(side="right")

        # --- Preview --- (the section's own title comes from the
        # LabelFrame itself now, not a separate heading widget)
        self.preview_label = ttk.Label(preview_body, anchor="center")
        self.preview_label.grid(row=0, column=0, sticky="nsew")

        # --- Apply --- (below the preview, not the controls column)
        self.apply_row = ttk.Frame(preview_body)
        self.apply_row.grid(row=1, column=0, pady=(8, 0))
        ttk.Label(self.apply_row, text="Drag widgets to move them", style="Muted.TLabel",
                  font=self._ui_font(-2)).pack(pady=(0, 6))
        button_row = ttk.Frame(self.apply_row)
        button_row.pack()
        self.apply_button = tk.Button(
            button_row, text="Apply", command=self._apply, font=default_font,
        )
        self.apply_button.pack(side="left", ipadx=10, ipady=0)  # matches wp_browse's height
        self.reset_button = tk.Button(
            button_row, text="Reset layout", command=self._reset_positions, font=default_font,
        )
        self.reset_button.pack(side="left", padx=(8, 0), ipadx=10, ipady=0)
        self._apply_default_bg = self.apply_button.cget("background")  # (re-set by _apply_theme)

        self._last_pil_img = None
        self._preview_size = (PREVIEW_WIDTH, PREVIEW_HEIGHT)

        # Drag-to-position: widget offsets are per orientation like the font
        # sizes. _widget_boxes is filled by every preview render with where
        # each widget landed (logical canvas px) - what clicks hit-test against.
        self.positions = {o: {k: list(v) for k, v in config["positions"][o].items()}
                          for o in pr.ORIENTATIONS}
        self._widget_boxes = {}
        self._hover = None
        self._drag = None
        self._drag_render_pending = False
        self.preview_label.bind("<Motion>", self._on_preview_motion)
        self.preview_label.bind("<Leave>", self._on_preview_leave)
        self.preview_label.bind("<ButtonPress-1>", self._on_preview_press)
        self.preview_label.bind("<B1-Motion>", self._on_preview_drag)
        self.preview_label.bind("<ButtonRelease-1>", self._on_preview_release)
        preview_frame.bind("<Configure>", lambda event: self._on_preview_resize())

        self._apply_theme()  # now that every widget exists
        self._apply_layout_mode()
        self._tick_preview()
        self.root.after(THEME_POLL_MS, self._poll_theme)

    def _apply_theme(self):
        """Colors the whole window for light or dark mode (self._dark).
        Stays on Tk's "default" ttk theme so every layout/size is exactly as
        it was, and just sets its colors; the plain tk widgets (buttons,
        switches, the brightness slider, combobox drop-downs) are recolored
        by walking the widget tree, so this can run again whenever the
        system's mode changes."""
        c = PALETTES["dark" if self._dark else "light"]
        style = ttk.Style()
        style.configure(".", background=c["bg"], foreground=c["fg"], fieldbackground=c["field"],
                        bordercolor=c["border"], lightcolor=c["bg"], darkcolor=c["bg"],
                        troughcolor=c["trough"], insertcolor=c["fg"])
        style.map(".", foreground=[("disabled", c["disabled"])])
        style.configure("TLabelframe", bordercolor=c["border"], lightcolor=c["border"],
                        darkcolor=c["border"])
        style.configure("Muted.TLabel", foreground=c["muted"])
        style.configure("TEntry", fieldbackground=c["field"], foreground=c["fg"],
                        insertcolor=c["fg"], bordercolor=c["border"])
        style.configure("TCombobox", fieldbackground=c["field"], foreground=c["fg"],
                        background=c["button"], arrowcolor=c["fg"], bordercolor=c["border"],
                        selectbackground=c["field"], selectforeground=c["fg"])
        style.map("TCombobox",
                  fieldbackground=[("readonly", c["field"]), ("disabled", c["bg"])],
                  foreground=[("disabled", c["disabled"])],
                  selectbackground=[("readonly", c["field"])],
                  selectforeground=[("readonly", c["fg"])])
        style.configure("TButton", background=c["button"], foreground=c["fg"])
        style.map("TButton", background=[("active", c["button_hover"])])
        self.root.configure(bg=c["bg"])
        self.root.option_add("*TCombobox*Listbox.background", c["field"])
        self.root.option_add("*TCombobox*Listbox.foreground", c["fg"])
        self.root.option_add("*TCombobox*Listbox.selectBackground", c["accent"])
        self.root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        self._apply_default_bg = c["button"]
        self._retheme_tk_widgets(self.root, c)

    def _retheme_tk_widgets(self, widget, c):
        swatches = getattr(self, "color_buttons", {}).values()
        for child in widget.winfo_children():
            kind = child.winfo_class()
            if isinstance(child, Switch):
                child.set_theme(c["bg"], c["switch_off"], c["switch_disabled"])
            elif kind == "Button" and child not in swatches:
                child.configure(bg=c["button"], fg=c["fg"], activebackground=c["button_hover"],
                                activeforeground=c["fg"], highlightbackground=c["bg"])
            elif kind == "Scale":
                child.configure(troughcolor=c["trough"], highlightbackground=c["bg"])
            elif kind == "TCombobox":
                # the drop-down list is its own (already created) window
                try:
                    popdown = self.root.tk.eval(f"ttk::combobox::PopdownWindow {child}")
                    self.root.tk.call(f"{popdown}.f.l", "configure",
                                      "-background", c["field"], "-foreground", c["fg"],
                                      "-selectbackground", c["accent"],
                                      "-selectforeground", "#ffffff")
                except tk.TclError:
                    pass
            self._retheme_tk_widgets(child, c)

    def _poll_theme(self):
        dark = system_prefers_dark()
        if dark != self._dark:
            self._dark = dark
            self._apply_theme()
        self.root.after(THEME_POLL_MS, self._poll_theme)

    def _ui_font(self, delta=0, bold=False):
        """The system UI font at `delta` points off its size (never below
        6pt) - a Font object, kept referenced so Tk doesn't drop it."""
        cache = self._ui_fonts
        key = (delta, bold)
        if key not in cache:
            cache[key] = tkfont.Font(
                root=self.root, family=self._font_family,
                size=max(6, self._font_size + delta), weight="bold" if bold else "normal",
            )
        return cache[key]

    def _apply_layout_mode(self):
        """Arranges controls and the live preview based on orientation:
        side by side for vertical (controls a fixed-width left column, the
        portrait preview filling the rest), or stacked for horizontal
        (controls a full-width row on top, the wide landscape preview
        filling the rest below it) - a side-by-side landscape preview would
        otherwise be squeezed into a tall, narrow leftover strip next to
        controls instead of the wide one it actually needs."""
        self.root.update_idletasks()
        horizontal = self.orientation.get() == "horizontal"
        if horizontal:
            # "new", not just "nw": controls has to actually stretch to
            # fill the full (now single) column's width - min_w below can
            # exceed controls' own natural width (the 900 floor), and
            # without the "e" it would just sit at that narrower natural
            # width, left-aligned, with the rest of the column empty
            # beside it exactly where the vertical layout's preview column
            # used to be.
            self.controls.grid(row=0, column=0, sticky="new")
            # padx matches controls' own padding, so Live preview's border
            # lines up with Display/Background/Sensors/Colors' borders
            # exactly instead of running flush to the window edges while
            # theirs sit inset inside controls' padding. pady's bottom
            # value mirrors that same inset at the window's bottom edge -
            # the top side needs none, controls' own bottom padding after
            # the Colors section already provides that gap.
            self._preview_frame.grid(
                row=1, column=0, sticky="nsew", padx=FRAME_PADDING, pady=(0, FRAME_PADDING)
            )
            self.root.columnconfigure(0, weight=1)
            self.root.columnconfigure(1, weight=0)
            self.root.rowconfigure(0, weight=0)
            self.root.rowconfigure(1, weight=1)
            min_w = max(self.controls.winfo_reqwidth() + 2 * FRAME_PADDING, 900)
            min_h = self.controls.winfo_reqheight() + 340
        else:
            self.controls.grid(row=0, column=0, sticky="nw")
            # "new", not "nsew": Live preview must NOT stretch vertically
            # to fill row 0 - it has to size itself to its own actual
            # content (an image sized to land it exactly at controls'
            # height, see _on_preview_resize()) and stop there, or grid
            # would stretch it to match row 0's height regardless of that
            # content, right back to overshooting Colors' (the last
            # section) bottom the same way sticky="nsew" here did before.
            # pady's top value matches controls' own top padding, so Live
            # preview's top border lines up with Display's (the first
            # section) instead of starting right at the row's own top
            # edge while Display starts FRAME_PADDING below it. padx's
            # right value gives it the same margin from the window's
            # right edge that controls' own padding gives Display/etc.
            # from the left edge - without it, Live preview's border sat
            # flush against the window edge while theirs sat inset.
            self._preview_frame.grid(
                row=0, column=1, sticky="new", pady=(FRAME_PADDING, 0), padx=(0, FRAME_PADDING)
            )
            self.root.columnconfigure(0, weight=0)
            self.root.columnconfigure(1, weight=1)
            self.root.rowconfigure(0, weight=0)
            self.root.rowconfigure(1, weight=0)
            # The controls column doesn't stretch (weight=0), so it can
            # force the preview column to zero width unless minsize
            # reserves it a usable amount up front.
            min_w = self.controls.winfo_reqwidth() + 380
            min_h = self.controls.winfo_reqheight()
        self.root.minsize(min_w, min_h)

        # minsize only ever grows an existing window, it never shrinks one -
        # so coming from vertical's wide side-by-side layout, horizontal's
        # single narrower column would otherwise leave whatever width the
        # window already had just sitting empty to the right of it (exactly
        # where the preview column used to be). Resize explicitly instead,
        # narrowing for horizontal and widening for vertical only when the
        # current size actually calls for it either way.
        current_w, current_h = self.root.winfo_width(), self.root.winfo_height()
        target_w = min_w if horizontal else max(current_w, min_w)
        target_h = max(current_h, min_h)
        if (target_w, target_h) != (current_w, current_h):
            self.root.geometry(f"{target_w}x{target_h}")

        self._on_preview_resize()

    def _on_wp_mode_selected(self, _event=None):
        self.wp_mode.set(self._wp_mode_by_label[self.wp_mode_combo.get()])
        self._sync_wp_state()

    def _sync_wp_state(self):
        if self.wp_mode.get() == "custom":
            # pack()'s default behavior appends to the end of whatever's
            # currently packed - re-showing this after being hidden would
            # otherwise drop it below the Game Mode controls instead of
            # back under the Source row where it belongs.
            self.custom_row.pack(fill="x", pady=(6, 0), after=self._wp_mode_row)
        else:
            self.custom_row.pack_forget()
        game_state = "normal" if self.game_mode_enabled.get() else "disabled"
        self.game_key_entry.configure(state=game_state)
        self.game_source_combo.configure(
            state="readonly" if self.game_mode_enabled.get() else "disabled")
        # the API key only matters for SteamGridDB - hide it for Steam's art
        if self.game_image_source.get() == "steamgriddb":
            self.game_key_row.pack(fill="x", padx=(20, 0), after=self.game_source_row)
            self.game_key_hint.pack(anchor="w", after=self.game_key_row)
        else:
            self.game_key_row.pack_forget()
            self.game_key_hint.pack_forget()
        if not self.game_mode_enabled.get():
            self.game_status_label.configure(text="")

    def _on_game_source_selected(self, _event=None):
        self.game_image_source.set(self._game_source_by_label[self.game_source_combo.get()])
        self._sync_wp_state()

    def _browse(self):
        path = filedialog.askopenfilename(
            title="Choose background image",
            filetypes=[("Images", "*.jpg *.jpeg *.png *.bmp *.webp"), ("All files", "*.*")],
        )
        if path:
            self.wp_path.set(path)
            self.wp_mode.set("custom")
            self.wp_mode_combo.set(pr.BACKGROUND_MODE_LABELS["custom"])
            self._sync_wp_state()

    @staticmethod
    def _rgb_to_hex(rgb):
        return "#%02x%02x%02x" % tuple(rgb)

    def _set_color_button(self, key, rgb):
        hexcolor = self._rgb_to_hex(rgb)
        self.color_buttons[key].configure(bg=hexcolor, activebackground=hexcolor)

    def _on_color_mode_selected(self, _event=None):
        self.color_mode.set(self._color_mode_by_label[self.color_mode_combo.get()])
        self._sync_color_mode_state()

    def _step_button(self, master, text, step):
        """A -/+ button that calls step() on click, and keeps repeating it
        (after a short delay) while held down."""
        # plain tk.Button with the color swatches' relief/border so it sits at
        # the same height as they do (ttk buttons pad themselves taller)
        button = tk.Button(master, text=text, width=2, relief="solid", borderwidth=1,
                           pady=0)
        state = {"job": None}

        def repeat(first=False):
            step()
            state["job"] = self.root.after(400 if first else 60, repeat)

        def stop(_event=None):
            if state["job"] is not None:
                self.root.after_cancel(state["job"])
                state["job"] = None

        button.bind("<ButtonPress-1>", lambda _e: repeat(first=True), add="+")
        button.bind("<ButtonRelease-1>", stop, add="+")
        button.bind("<Leave>", stop, add="+")
        return button

    def _step_font_size(self, role, delta):
        current = self.font_sizes[self.orientation.get()][role]
        new = max(pr.MIN_FONT_SIZE, min(pr.MAX_FONT_SIZE, current + delta))
        self.font_size_vars[role].set(str(new))

    def _on_brightness_change(self, raw):
        value = round(float(raw))
        self.brightness.set(value)
        self._brightness_label.configure(text=f"{value}%")
        if self._brightness_ready and self._brightness_save_job is None:
            # at most ~8 saves a second while dragging; the last value always
            # lands because the job reads the slider when it runs
            self._brightness_save_job = self.root.after(BRIGHTNESS_SAVE_MS, self._save_brightness)

    def _save_brightness(self):
        """Writes just the brightness into the saved config (the running
        driver picks it up on its next frame) - not the rest of the window's
        settings, which stay pending until Apply."""
        self._brightness_save_job = None
        value = self.brightness.get()
        saved = pr.load_config()
        if saved["brightness"] != value:
            saved["brightness"] = value
            pr.save_config(saved)

    def _on_font_size_edit(self, role):
        if self._loading_font_sizes:
            return
        try:
            size = int(self.font_size_vars[role].get())
        except ValueError:
            return  # mid-typing (empty/partial) - keep the last valid size
        if pr.MIN_FONT_SIZE <= size <= pr.MAX_FONT_SIZE:
            self.font_sizes[self.orientation.get()][role] = size

    def _sync_font_size_vars(self):
        """Puts the current orientation's stored sizes into the spinboxes."""
        self._loading_font_sizes = True
        try:
            for role, var in self.font_size_vars.items():
                var.set(str(self.font_sizes[self.orientation.get()][role]))
        finally:
            self._loading_font_sizes = False

    def _on_margin_edit(self, side):
        if self._loading_margins:
            return
        try:
            px = int(self.margin_vars[side].get())
        except ValueError:
            return  # mid-typing (empty/partial) - keep the last valid value
        if px >= 0:
            o = self.orientation.get()
            # let get_margins() clamp it the same way the renderer will
            self.margins[o] = pr.get_margins({"margins": {o: {**self.margins[o], side: px}}}, o)

    def _step_margin(self, side, delta):
        o = self.orientation.get()
        self.margins[o] = pr.get_margins(
            {"margins": {o: {**self.margins[o], side: self.margins[o][side] + delta}}}, o)
        self._sync_margin_vars()

    def _sync_margin_vars(self):
        """Puts the current orientation's stored margins into the boxes."""
        self._loading_margins = True
        try:
            for side, var in self.margin_vars.items():
                var.set(str(self.margins[self.orientation.get()][side]))
        finally:
            self._loading_margins = False

    def _on_orientation_selected(self, _event=None):
        self.orientation.set(self._orientation_by_label[self.orientation_combo.get()])
        self._sync_font_size_vars()
        self._sync_margin_vars()
        self._hover = None
        self._apply_layout_mode()  # re-arranges controls/preview and re-fits the preview

    def _sync_color_mode_state(self):
        # Swatches always show whichever colors are actually in effect -
        # only editable (and only meaningful to click) in "custom" mode.
        # "auto" is kept live-updated by _tick_preview() instead, since it
        # depends on the current background.
        mode = self.color_mode.get()
        for key in self.color_buttons:
            self.color_buttons[key].configure(state="normal" if mode == "custom" else "disabled")
        if mode == "custom":
            for key in self.color_buttons:
                self._set_color_button(key, self.colors[key])

    def _pick_color(self, key):
        rgb, _hexcolor = colorchooser.askcolor(
            color=self._rgb_to_hex(self.colors[key]),
            title=f"Choose {pr.COLOR_LABELS[key]} color",
        )
        if rgb is not None:
            self.colors[key] = [round(c) for c in rgb]
            self._set_color_button(key, self.colors[key])

    def _config_from_widgets(self):
        mode = self.wp_mode.get()
        wallpaper = self.wp_path.get().strip() if mode == "custom" else None
        return {
            "wallpaper": wallpaper or None,
            "background_mode": mode,
            "game_mode_enabled": self.game_mode_enabled.get(),
            "steamgriddb_api_key": self.game_api_key.get().strip(),
            "game_image_source": self.game_image_source.get(),
            "sensors": {k: v.get() for k, v in self.sensor_vars.items()},
            "colors": {k: list(v) for k, v in self.colors.items()},
            "color_mode": self.color_mode.get(),
            "orientation": self.orientation.get(),
            "font_sizes": {o: dict(v) for o, v in self.font_sizes.items()},
            "invert": self.invert.get(),
            "positions": {o: {k: list(v) for k, v in d.items()} for o, d in self.positions.items()},
            "margins": {o: dict(v) for o, v in self.margins.items()},
            "brightness": self.brightness.get(),
            "mangohud_when_active_only": self.mangohud_when_active_only.get(),
        }

    def _apply(self):
        pr.save_config(self._config_from_widgets())
        # Flash the button itself green rather than showing a status
        # message next to it - keeps it perfectly centered under the
        # preview at all times instead of shifting/reflowing for text.
        self.apply_button.configure(background="#4caf50", activebackground="#4caf50")
        self.root.after(600, lambda: self.apply_button.configure(
            background=self._apply_default_bg, activebackground=self._apply_default_bg,
        ))

    def _on_preview_resize(self):
        # Query actual settled geometry rather than trusting a <Configure>
        # event's payload, which can lag one resize behind mid-drag.
        self.root.update_idletasks()
        # preview_body already excludes preview_frame's own padding *and*
        # its border/title reservation (that's the point of measuring the
        # inner frame instead of preview_frame directly - see its creation).
        avail_w = max(self._preview_body.winfo_width(), 50)

        if self.orientation.get() == "vertical":
            # In vertical mode Live preview has to match controls' height
            # exactly (see _apply_layout_mode()), so the target here is
            # derived straight from controls' own measured height instead
            # of preview_body's current size - that would be self-
            # reinforcing (a taller image gives preview_frame a taller
            # reqheight, which grows the row to fit it, which then gets
            # measured as "more room available" next time, without ever
            # settling back down to controls' actual height). "chrome" is
            # everything in preview_frame that isn't the image itself
            # (its border, title, padding, the Apply button) - subtracting
            # it, the shared top pady, and Colors' own trailing
            # SECTION_GAP (controls' own reqheight includes that gap
            # *after* Colors, which isn't part of Colors' own border) from
            # controls' height gives the image exactly the room left over
            # after all of that fixed overhead, however big it is.
            chrome = self._preview_frame.winfo_reqheight() - self.preview_label.winfo_reqheight()
            avail_h = max(
                self.controls.winfo_reqheight() - FRAME_PADDING - SECTION_GAP - chrome, 50
            )
        else:
            # Horizontal mode has no such sibling to match - it just fills
            # whatever room row 1 actually gives it (which does grow with
            # the window), so measuring preview_body's own current height
            # is exactly right here.
            apply_h = self.apply_row.winfo_reqheight() + 8
            avail_h = max(self._preview_body.winfo_height() - apply_h, 50)

        # Fit the chosen orientation's logical canvas aspect ratio (portrait
        # 462x1920, or landscape 1920x462) into the available space,
        # whichever axis is the tighter constraint - the preview always
        # shows render_stats_pil()'s own upright logical image, never the
        # physical panel buffer's rotated layout.
        canvas_w, canvas_h = pr.CANVAS_SIZES[self.orientation.get()]
        ratio = canvas_w / canvas_h
        w, h = avail_w, round(avail_w / ratio)
        if h > avail_h:
            h, w = avail_h, round(avail_h * ratio)
        self._preview_size = (max(w, 40), max(h, 40))
        if self._last_pil_img is not None:
            self._show_preview(self._last_pil_img)

    def _show_preview(self, img):
        resized = img.resize(self._preview_size)
        active = self._drag["name"] if self._drag else self._hover
        if self._drag and any(self._drag.get("guides", ())):
            guide_x, guide_y = self._drag["guides"]
            gdraw = ImageDraw.Draw(resized)
            pw, ph = self._preview_size
            if guide_x:
                gdraw.line([(pw / 2, 0), (pw / 2, ph)], fill=GUIDE_COLOR, width=1)
            if guide_y:
                gdraw.line([(0, ph / 2), (pw, ph / 2)], fill=GUIDE_COLOR, width=1)
        box = self._widget_boxes.get(active)
        if box:
            k = self._preview_size[0] / img.width
            ImageDraw.Draw(resized).rectangle(
                [box[0] * k - 3, box[1] * k - 3, box[2] * k + 3, box[3] * k + 3],
                outline="#4caf50", width=2,
            )
        self._preview_photo = ImageTk.PhotoImage(resized)  # keep a reference -
                                                            # tkinter drops the
                                                            # image otherwise
        self.preview_label.configure(image=self._preview_photo)

    # --- drag widgets around the preview ---------------------------------

    def _preview_to_canvas(self, event):
        """Mouse position in the preview label -> logical canvas pixels (the
        image sits centered in the label)."""
        pw, ph = self._preview_size
        cw, ch = pr.CANVAS_SIZES[self.orientation.get()]
        left = (self.preview_label.winfo_width() - pw) / 2
        top = (self.preview_label.winfo_height() - ph) / 2
        return (event.x - left) * cw / pw, (event.y - top) * ch / ph

    def _widget_at(self, x, y, slop=6):
        """The widget under a canvas point (smallest box wins where boxes
        overlap, so a small widget on top of the music art stays grabbable)."""
        hits = [
            (max(1, (b[2] - b[0]) * (b[3] - b[1])), name)
            for name, b in self._widget_boxes.items()
            if b[0] - slop <= x <= b[2] + slop and b[1] - slop <= y <= b[3] + slop
        ]
        return min(hits)[1] if hits else None

    def _set_hover(self, name):
        if name != self._hover:
            self._hover = name
            self.preview_label.configure(cursor="fleur" if name else "")
            if self._last_pil_img is not None:
                self._show_preview(self._last_pil_img)

    def _on_preview_motion(self, event):
        if not self._drag:
            self._set_hover(self._widget_at(*self._preview_to_canvas(event)))

    def _on_preview_leave(self, _event):
        if not self._drag:
            self._set_hover(None)

    def _on_preview_press(self, event):
        x, y = self._preview_to_canvas(event)
        name = self._widget_at(x, y)
        if name is None:
            return
        self._hover = name
        self._drag = {
            "name": name, "start": (x, y), "box": self._widget_boxes[name],
            "off": tuple(self.positions[self.orientation.get()].get(name, (0, 0))),
        }

    def _on_preview_drag(self, event):
        d = self._drag
        if not d:
            return
        o = self.orientation.get()
        cw, ch = pr.CANVAS_SIZES[o]
        x, y = self._preview_to_canvas(event)
        bx0, by0, bx1, by1 = d["box"]
        # keep the whole widget on the canvas
        ddx = max(-bx0, min(cw - bx1, x - d["start"][0]))
        ddy = max(-by0, min(ch - by1, y - d["start"][1]))
        # snap the widget's center onto the canvas center, per axis, when
        # it's within a few screen pixels of it
        snap = SNAP_SCREEN_PX * cw / self._preview_size[0]
        mid_x, mid_y = (bx0 + bx1) / 2, (by0 + by1) / 2
        if abs(mid_x + ddx - cw / 2) <= snap:
            ddx = cw / 2 - mid_x
        if abs(mid_y + ddy - ch / 2) <= snap:
            ddy = ch / 2 - mid_y
        dx, dy = round(d["off"][0] + ddx), round(d["off"][1] + ddy)
        if abs(dx) < 6 and abs(dy) < 6:  # snap back onto the default slot
            dx = dy = 0
        # guides show for whichever center line the final position sits on
        shift_x, shift_y = dx - d["off"][0], dy - d["off"][1]
        d["guides"] = (abs(mid_x + shift_x - cw / 2) <= 1, abs(mid_y + shift_y - ch / 2) <= 1)
        if (dx, dy) == (0, 0):
            self.positions[o].pop(d["name"], None)
        else:
            self.positions[o][d["name"]] = [dx, dy]
        if not self._drag_render_pending:  # coalesce a burst of motion events
            self._drag_render_pending = True
            self.root.after_idle(self._render_drag_frame)

    def _render_drag_frame(self):
        self._drag_render_pending = False
        self._render_preview()

    def _on_preview_release(self, event):
        if self._drag:
            self._drag = None
            self._hover = self._widget_at(*self._preview_to_canvas(event))
            self._render_preview()

    def _reset_positions(self):
        self.positions[self.orientation.get()].clear()
        self._render_preview()

    def _render_preview(self):
        config = self._config_from_widgets()
        self._last_pil_img = pr.render_stats_pil(config, self._widget_boxes)
        self._on_preview_resize()  # also re-fits size in case it drifted
        return config

    def _tick_preview(self):
        config = self._render_preview()
        bg_path = pr.resolve_background_path(config)
        if self.color_mode.get() == "auto":
            auto_colors = pr.get_auto_colors(bg_path)
            for key, rgb in auto_colors.items():
                self._set_color_button(key, rgb)
        if self.game_mode_enabled.get():
            appid = pr.get_running_game_appid()
            if appid and bg_path and os.path.dirname(bg_path) in pr.GAME_IMAGE_DIRS:
                self.game_status_label.configure(
                    text=f"Game detected ({pr.describe_game(appid)}) - showing its cover art"
                )
            else:
                fallback = "custom image" if self.wp_mode.get() == "custom" else "desktop wallpaper"
                if appid:
                    text = f"Game detected ({pr.describe_game(appid)}) - no art found, showing {fallback}"
                else:
                    text = f"No game detected - showing {fallback}"
                self.game_status_label.configure(text=text)
        self.root.after(PREVIEW_REFRESH_MS, self._tick_preview)


def main():
    root = tk.Tk(className=WM_CLASS)
    try:
        icon = tk.PhotoImage(file=ICON_PATH)
        root.iconphoto(True, icon)
    except tk.TclError:
        pass  # icon.png missing/unreadable - not fatal, just no window icon
    SettingsApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
