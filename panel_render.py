"""
Shared panel rendering and user-configurable settings for the Risemode smart
screen: which sensors to show and what background image to use. Used by both
risemode_driver.py (renders the frames actually sent to the panel) and
risemode_gui.py (renders an identical live preview from unsaved settings).

Kept separate from risemode_driver.py so the GUI doesn't need to touch
anything USB/device-specific to render a preview.
"""
import colorsys
import glob
import hashlib
import io
import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque

import psutil
from PIL import Image, ImageDraw, ImageFont, ImageOps

WIDTH, HEIGHT = 462, 1920  # the physical panel's fixed native buffer size -
                           # always portrait, regardless of ORIENTATION below

ORIENTATIONS = ("vertical", "horizontal")
ORIENTATION_LABELS = {
    "vertical": "Vertical (portrait)",
    "horizontal": "Horizontal (landscape)",
}
# The logical canvas each orientation is laid out and rendered at.
# "horizontal" renders a wide 1920x462 image with a row-based layout, then
# render_stats_image() rotates that into the panel's fixed portrait buffer
# above right before sending - the physical panel itself never changes
# size, only how the content is composed before being rotated to fit it.
CANVAS_SIZES = {
    "vertical": (WIDTH, HEIGHT),
    "horizontal": (HEIGHT, WIDTH),
}

MANGOHUD_LOG_DIR = os.path.expanduser("~/.local/share/mangohud_logs")
MANGOHUD_STALE_S = 3  # ignore logs that haven't been touched recently -
                       # means no game/GL app is currently running

BG_DIM_ALPHA = 140  # 0-255; darkens the wallpaper so stat text stays legible
                    # over bright/busy photos
BG_FALLBACK = (15, 15, 25)

STEAMGRIDDB_API_BASE = "https://www.steamgriddb.com/api/v2"
# Grids (portrait, 600x900) suit the vertical orientation's tall panel;
# heroes (wide, up to 3840x1240) suit horizontal's - see resolve_background_
# path(), which picks between them based on the config's orientation.
GRID_CACHE_DIR = os.path.expanduser("~/.cache/risemode-screen/grids")
HERO_CACHE_DIR = os.path.expanduser("~/.cache/risemode-screen/heroes")
# Steam's own art (no API key needed): the store CDN, plus whatever the Steam
# client already has on disk in its library cache. Cached separately from
# SteamGridDB's since the images differ.
STEAM_GRID_CACHE_DIR = os.path.expanduser("~/.cache/risemode-screen/steam-grids")
STEAM_HERO_CACHE_DIR = os.path.expanduser("~/.cache/risemode-screen/steam-heroes")
GAME_IMAGE_DIRS = (GRID_CACHE_DIR, HERO_CACHE_DIR, STEAM_GRID_CACHE_DIR, STEAM_HERO_CACHE_DIR)
STEAM_CDN_BASE = "https://cdn.cloudflare.steamstatic.com/steam/apps"
STEAM_LIBRARY_CACHE_DIRS = (
    os.path.expanduser("~/.steam/steam/appcache/librarycache"),
    os.path.expanduser("~/.local/share/Steam/appcache/librarycache"),
    os.path.expanduser("~/.var/app/com.valvesoftware.Steam/.local/share/Steam/appcache/librarycache"),
)
HERO_4K_WIDTH = 3840  # SteamGridDB's "4K" hero dimension is 3840x1240,
                      # vs. 1920x620 for the standard size
GAME_DETECT_INTERVAL_S = 5  # how often to re-scan for a running Steam game -
                            # doesn't need checking every frame like the
                            # panel's own render loop

ART_CACHE_DIR = os.path.expanduser("~/.cache/risemode-screen/art")
ART_CACHE_KEEP = 200  # album art churns per-track (unlike game art), so the
                      # cache dir is pruned to its most-recently-used N files
ART_FETCH_RETRY_S = 30  # cooldown before retrying a failed remote-art fetch
MUSIC_INFO_INTERVAL_S = 1  # how often to re-run playerctl - track metadata
                           # doesn't change fast enough to poll every frame

CONFIG_PATH = os.path.expanduser("~/.config/risemode-screen/config.json")
# The base background is always one of these two - Game Mode isn't a third
# alternative to them, it's an independent overlay (see GAME_MODE_LABEL)
# that swaps in a grid/hero image on top of whichever of these is picked,
# only while a game is actually running.
BACKGROUND_MODES = ("desktop", "custom")
BACKGROUND_MODE_LABELS = {
    "desktop": "Desktop wallpaper (auto-updates)",
    "custom": "Custom image",
}
GAME_MODE_LABEL = "Game Mode"
GAME_IMAGE_SOURCES = ("steamgriddb", "steam")
GAME_IMAGE_SOURCE_LABELS = {
    "steamgriddb": "SteamGridDB (needs API key)",
    "steam": "Steam (official art)",
}
DEFAULT_SENSORS = {
    "cpu": True, "cpu_temp": True, "ram": True,
    "gpu": True, "gpu_temp": True, "gpu_vram": True, "gpu_power": True,
    "fps": True, "fps_low1": True, "frametime": True,
    "clock": True, "date": True,
    "music": True,
}
SENSOR_LABELS = {
    "cpu": "CPU usage",
    "cpu_temp": "CPU temperature",
    "ram": "RAM usage",
    "gpu": "GPU usage",
    "gpu_temp": "GPU temperature",
    "gpu_vram": "GPU VRAM usage",
    "gpu_power": "GPU power draw",
}

MHSENSOR_LABELS = {
    "fps": "FPS",
    "fps_low1": "1% low",
    "frametime": "Frame time (stutter)",
}

EXTRA_LABELS = {
    "music": "Now playing",
    "clock": "Clock",
    "date": "Date",
}

# The whole panel draws through just 4 color roles - every sensor block
# uses the same label/value/secondary scheme (e.g. GPU temp, the clock's
# date) rather than each having its own, so that's the level these are
# customizable at.
DEFAULT_COLORS = {
    "label": [0, 200, 255],      # e.g. "CPU", "GPU", "FPS"
    "value": [255, 255, 255],    # the big numbers, and the clock's time
    "secondary": [255, 150, 0],  # temps, VRAM, power, the clock's date
    "separator": [60, 60, 80],   # the line above the FPS/frame time section
}
COLOR_LABELS = {
    "label": "Labels",
    "value": "Values",
    "secondary": "Secondary readings",
    "separator": "Separator line",
}

# Text size per colour role (the separator is a line, not text, so it has no
# size). Stored per orientation because the two layouts have different base
# sizes - the numbers are the literal pixel sizes of that layout's text, and
# the defaults are exactly what the layouts always used, so nothing changes
# until a size is edited.
FONT_SIZE_ROLES = ("label", "value", "secondary")
DEFAULT_FONT_SIZES = {
    "vertical":   {"label": 36, "value": 64, "secondary": 36},
    "horizontal": {"label": 24, "value": 46, "secondary": 22},
}
MIN_FONT_SIZE, MAX_FONT_SIZE = 10, 150

# Draggable widgets - each is drawn as one unit that the settings GUI can move
# around the preview. A widget's position is an (dx, dy) offset from wherever
# the layout would put it by default, per orientation, so an untouched config
# looks exactly like it always did (and the other widgets keep their flow when
# one is moved - it just leaves its old slot empty).
WIDGET_NAMES = ("cpu", "ram", "gpu", "fps", "fps_low1", "frametime", "clock", "date", "music")


def get_positions(config, orientation):
    """{widget: (dx, dy)} for the orientation - unknown widgets and malformed
    entries are dropped, and a widget at (0, 0) isn't stored at all."""
    saved = (config.get("positions") or {}).get(orientation)
    out = {}
    if isinstance(saved, dict):
        for name, off in saved.items():
            if (name in WIDGET_NAMES and isinstance(off, (list, tuple)) and len(off) == 2
                    and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in off)):
                dx, dy = round(off[0]), round(off[1])
                if dx or dy:
                    out[name] = (dx, dy)
    return out


# Black margins around the image, in px, per orientation and per side as the
# panel is seen (so "top" is the top of the upright preview, whichever way the
# panel is mounted). The content is laid out in the smaller area left inside
# them rather than drawn full-size and cropped, so nothing ends up hidden
# under the margin. MIN_CONTENT_PX keeps at least that much of each axis.
MARGIN_SIDES = ("top", "bottom", "left", "right")
MARGIN_LABELS = {"top": "Top", "bottom": "Bottom", "left": "Left", "right": "Right"}
MIN_CONTENT_PX = 100


def get_margins(config, orientation):
    """{side: px} for `orientation` - missing/invalid values are 0, and each
    axis is clamped so the content area keeps at least MIN_CONTENT_PX."""
    saved = (config.get("margins") or {}).get(orientation) or {}
    out = {}
    for side in MARGIN_SIDES:
        value = saved.get(side, 0)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            value = 0
        out[side] = max(0, round(value))
    canvas_w, canvas_h = CANVAS_SIZES[orientation]
    for a, b, total in (("left", "right", canvas_w), ("top", "bottom", canvas_h)):
        room = total - MIN_CONTENT_PX
        if out[a] + out[b] > room:
            out[a] = min(out[a], room)
            out[b] = room - out[a]
    return out


# Panel backlight brightness, in percent - sent to the panel by the driver as
# the protocol's LIG command (see risemode_driver.py), not applied to the image.
MIN_BRIGHTNESS, MAX_BRIGHTNESS, DEFAULT_BRIGHTNESS = 10, 100, 50


def get_brightness(config):
    """config's brightness as an int percent within range (the Windows app's
    default, 50, if missing or invalid)."""
    value = config.get("brightness", DEFAULT_BRIGHTNESS)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_BRIGHTNESS
    return max(MIN_BRIGHTNESS, min(MAX_BRIGHTNESS, round(value)))


def _clean_font_size(value, default):
    """`value` as an int within the allowed range, else `default` - a hand-
    edited or corrupt config just falls back instead of breaking rendering."""
    try:
        size = int(value)
    except (TypeError, ValueError):
        return default
    return size if MIN_FONT_SIZE <= size <= MAX_FONT_SIZE else default


def get_font_sizes(config, orientation):
    """The label/value/secondary text sizes for `orientation`, from a config
    dict (falling back per-role to the defaults)."""
    saved = (config.get("font_sizes") or {}).get(orientation) or {}
    defaults = DEFAULT_FONT_SIZES[orientation]
    return {role: _clean_font_size(saved.get(role), defaults[role]) for role in FONT_SIZE_ROLES}


COLOR_MODES = ("custom", "auto")
COLOR_MODE_LABELS = {
    "custom": "Custom",
    "auto": "Auto (from background)",
}


def load_config():
    """Reads the GUI-editable config from disk. A missing file, missing
    keys, or a corrupt file all just fall back to sane defaults, so a fresh
    install or an older config written before a new sensor was added both
    work without special-casing."""
    try:
        with open(CONFIG_PATH) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    sensors = dict(DEFAULT_SENSORS)
    saved_sensors = data.get("sensors", {})
    sensors.update(saved_sensors)
    if "date" not in saved_sensors and "clock" in saved_sensors:
        # The date used to be part of the one "clock" toggle - a config
        # saved before they were split keeps showing/hiding it with the
        # clock instead of the date suddenly reappearing.
        sensors["date"] = saved_sensors["clock"]
    colors = dict(DEFAULT_COLORS)
    colors.update(data.get("colors", {}))
    color_mode = data.get("color_mode", "custom")
    if color_mode not in COLOR_MODES:
        color_mode = "custom"
    # Configs saved before Game Mode existed have no background_mode at all -
    # infer it from wallpaper instead of silently discarding a custom image.
    background_mode = data.get(
        "background_mode", "custom" if data.get("wallpaper") else "desktop"
    )
    game_mode_enabled = bool(data.get("game_mode_enabled", False))
    if background_mode == "game":
        # Migrates configs from when Game Mode was its own third radio
        # option instead of an overlay on top of desktop/custom - falls
        # back to whichever of those the wallpaper implies, same as a
        # config with no background_mode at all.
        background_mode = "custom" if data.get("wallpaper") else "desktop"
        game_mode_enabled = True
    if background_mode not in BACKGROUND_MODES:
        background_mode = "desktop"
    # Configs from before this option keep using SteamGridDB if they had a
    # key set up; anyone without one gets Steam's own art, which needs none.
    game_image_source = data.get(
        "game_image_source", "steamgriddb" if data.get("steamgriddb_api_key") else "steam"
    )
    if game_image_source not in GAME_IMAGE_SOURCES:
        game_image_source = "steamgriddb"
    orientation = data.get("orientation", "vertical")
    if orientation not in ORIENTATIONS:
        orientation = "vertical"
    return {
        "wallpaper": data.get("wallpaper"),
        "background_mode": background_mode,
        "game_mode_enabled": game_mode_enabled,
        "steamgriddb_api_key": data.get("steamgriddb_api_key", ""),
        "game_image_source": game_image_source,
        "sensors": sensors,
        "colors": colors,
        "color_mode": color_mode,
        "orientation": orientation,
        "font_sizes": {o: get_font_sizes(data, o) for o in ORIENTATIONS},
        "invert": bool(data.get("invert", False)),
        "positions": {o: {k: list(v) for k, v in get_positions(data, o).items()}
                      for o in ORIENTATIONS},
        "margins": {o: get_margins(data, o) for o in ORIENTATIONS},
        "brightness": get_brightness(data),
        "mangohud_when_active_only": bool(data.get("mangohud_when_active_only", False)),
    }


def save_config(config):
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(config, f, indent=2)
    os.replace(tmp, CONFIG_PATH)  # atomic - never leaves a half-written file


_config_cache = {"mtime": None, "data": load_config()}


def get_config():
    """Cached, auto-reloading read of the on-disk config. The driver's run
    loop calls this every frame so changes applied from the GUI take effect
    live, without needing to restart the service."""
    try:
        mtime = os.path.getmtime(CONFIG_PATH)
    except OSError:
        mtime = None
    if mtime != _config_cache["mtime"]:
        _config_cache["data"] = load_config()
        _config_cache["mtime"] = mtime
    return _config_cache["data"]


def get_gpu_stats():
    """Returns (load%, temp_c, vram_used_mb, vram_total_mb, power_w), all
    None if nvidia-smi isn't available - these are always-on system stats
    (like CPU/RAM), not tied to any particular game being logged."""
    try:
        out = subprocess.check_output(
            ["nvidia-smi",
             "--query-gpu=utilization.gpu,temperature.gpu,memory.used,"
             "memory.total,power.draw",
             "--format=csv,noheader,nounits"],
            timeout=1,
        ).decode().strip()
        load, temp, vram_used, vram_total, power = out.split(",")
        return float(load), float(temp), float(vram_used), float(vram_total), float(power)
    except (subprocess.SubprocessError, OSError, ValueError):
        return None, None, None, None, None


SENSOR_REFRESH_INTERVAL_S = 1.0  # how often CPU/RAM/temps/GPU are actually
# re-measured. These used to be read fresh on every render frame (16/s in
# "windows" mode) - which made CPU% and GPU% visibly flicker, since psutil's
# cpu_percent() with no explicit interval reports usage over just the ~60ms
# since the last call, a window short enough to swing wildly - and spawned
# nvidia-smi as a subprocess 16 times a second for no real benefit, since
# none of this changes meaningfully faster than about once a second anyway.

_system_stats_cache = {"time": 0.0, "stats": None}


def get_system_stats():
    """(cpu%, mem%, cpu_temp, gpu_load, gpu_temp, gpu_vram_used,
    gpu_vram_total, gpu_power) - a snapshot refreshed at most every
    SENSOR_REFRESH_INTERVAL_S; the same values are reused for every render
    frame in between, so the panel's numbers update at a calm, readable
    pace regardless of how many frames per second are actually streamed."""
    now = time.time()
    cache = _system_stats_cache
    if cache["stats"] is None or now - cache["time"] > SENSOR_REFRESH_INTERVAL_S:
        cpu = psutil.cpu_percent()
        mem = psutil.virtual_memory().percent
        cpu_temp = get_cpu_temp()
        cache["stats"] = (cpu, mem, cpu_temp) + get_gpu_stats()
        cache["time"] = now
    return cache["stats"]


def get_cpu_temp():
    """Best-effort CPU package temperature via psutil/lm-sensors. Chip
    names vary by vendor/kernel (k10temp on AMD, coretemp on Intel) - prefer
    those, otherwise fall back to whatever's first available."""
    try:
        temps = psutil.sensors_temperatures()
    except (AttributeError, OSError):
        return None
    for chip in ("k10temp", "coretemp"):
        entries = temps.get(chip)
        if entries:
            for e in entries:
                if e.label in ("Tctl", "Package id 0"):
                    return e.current
            return entries[0].current
    for entries in temps.values():
        if entries:
            return entries[0].current
    return None


_mangohud_columns_cache = {"path": None, "columns": None}


def _mangohud_columns(path):
    """MangoHud's CSV opens with a 2-line system-info block, then a header
    row naming the actual per-frame columns - their order depends on
    MangoHud's config/version, so it can't be hardcoded. Cached per log
    file to avoid re-reading it every frame."""
    if _mangohud_columns_cache["path"] == path:
        return _mangohud_columns_cache["columns"]
    try:
        with open(path, errors="ignore") as f:
            f.readline()  # system-info header (os,cpu,gpu,ram,...)
            f.readline()  # system-info values
            columns = f.readline().strip().split(",")
    except OSError:
        columns = None
    _mangohud_columns_cache.update(path=path, columns=columns)
    return columns


def get_game_stats():
    """Reads the latest per-frame row MangoHud logged for whatever game/GL
    app is currently running (see README for setup), keyed by MangoHud's
    own column names - fps, frametime, gpu_vram_used, cpu_temp, and
    whatever else the current config logs. Empty dict if nothing is
    currently logging."""
    try:
        logs = [
            p for p in glob.glob(os.path.join(MANGOHUD_LOG_DIR, "*.csv"))
            if not p.endswith("_summary.csv")
        ]
        if not logs:
            return {}
        latest = max(logs, key=os.path.getmtime)
        if time.time() - os.path.getmtime(latest) > MANGOHUD_STALE_S:
            return {}
        columns = _mangohud_columns(latest)
        if not columns:
            return {}
        with open(latest, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 4096))
            lines = f.read().decode(errors="ignore").splitlines()
        for line in reversed(lines):
            if line and line[0].isdigit():
                stats = {}
                for name, value in zip(columns, line.split(",")):
                    try:
                        stats[name] = float(value)
                    except ValueError:
                        pass
                return stats
        return {}
    except (OSError, ValueError):
        return {}


_MUSIC_FIELDS = ("status", "xesam:artist", "xesam:title", "mpris:artUrl",
                 "position", "mpris:length")

_music_info_cache = {"time": 0.0, "info": {}}


def _read_music_info():
    """One `playerctl metadata` call for the currently active MPRIS player.
    Returns {} when nothing is playing/paused, no player is running, or
    playerctl isn't installed - the widget just won't be drawn in any of
    those cases, same as Game Mode when no game is running."""
    fmt = "\t".join("{{" + f + "}}" for f in _MUSIC_FIELDS)
    try:
        out = subprocess.check_output(
            ["playerctl", "metadata", "--format", fmt],
            timeout=1, stderr=subprocess.DEVNULL,
        ).decode("utf-8", "replace").strip("\n")
    except (subprocess.SubprocessError, OSError):
        return {}
    parts = out.split("\t")
    if len(parts) < len(_MUSIC_FIELDS):
        return {}
    status, artist, title, art_url, position, length = parts[:6]
    if status.strip().lower() not in ("playing", "paused"):
        return {}

    def _us_to_s(v):
        try:
            return float(v) / 1_000_000
        except ValueError:
            return None

    return {
        "status": status.strip().lower(),
        "artist": artist.strip(),
        "title": title.strip(),
        "art_url": art_url.strip() or None,
        "position": _us_to_s(position),
        "length": _us_to_s(length),
        "read_at": time.time(),
    }


def get_music_info():
    """Cached, throttled wrapper around _read_music_info() - spawning
    playerctl on every one of the render loop's ~6 frames/sec is wasteful,
    and track metadata doesn't change anywhere near that fast."""
    now = time.time()
    if now - _music_info_cache["time"] > MUSIC_INFO_INTERVAL_S:
        _music_info_cache["info"] = _read_music_info()
        _music_info_cache["time"] = now
    return _music_info_cache["info"]


def _music_progress(music):
    """0..1 fraction of the track elapsed, or None if the player doesn't
    report a length (live streams). While playing, the last polled position
    is advanced by the wall time since that poll so the bar moves smoothly
    between the 1s metadata refreshes."""
    length = music.get("length")
    position = music.get("position")
    if not length or position is None:
        return None
    if music.get("status") == "playing":
        position += time.time() - music.get("read_at", time.time())
    return max(0.0, min(1.0, position / length))


def load_font(size):
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


_font_cache = {}


def _font(size):
    """Memoized load_font(). Text sizes are user-configurable (see
    DEFAULT_FONT_SIZES) and the music block derives its own from its box, so
    fonts are requested by size on the fly; this keeps that from re-reading
    the TTF on every frame."""
    f = _font_cache.get(size)
    if f is None:
        f = _font_cache[size] = load_font(size)
    return f


# Codepoint ranges DejaVu Sans (the panel's normal font) doesn't cover, so
# text in them needs a fallback font instead of rendering as tofu - this is
# only used for the music widget's title/artist, the one place arbitrary
# (not English-and-us-authored) text ever reaches the panel. Ranges, not a
# per-glyph "does this font have it" probe: simpler, and DejaVu's own
# coverage (Latin/Cyrillic/Greek/common symbols/...) is broad enough that
# treating anything outside these known gaps as "DejaVu already has it" is
# a fine approximation - it isn't exhaustive (Thai/Arabic/Devanagari also
# aren't covered), just enough to fix the common case: CJK and emoji.
_FALLBACK_RANGES = (
    (0x3000, 0x303F),    # CJK punctuation
    (0x3040, 0x30FF),    # Hiragana, Katakana
    (0x3400, 0x4DBF),    # CJK Extension A
    (0x4E00, 0x9FFF),    # CJK Unified Ideographs
    (0xAC00, 0xD7A3),    # Hangul syllables
    (0xF900, 0xFAFF),    # CJK compatibility ideographs
    (0xFF00, 0xFFEF),    # halfwidth/fullwidth forms
    (0x1F000, 0x1FFFF),  # emoji & supplementary pictographs
    (0x20000, 0x2FFFF),  # rarer CJK ideograph extensions
)
_EMOJI_RANGE = (0x1F000, 0x1FFFF)


def _needs_fallback_font(ch):
    cp = ord(ch)
    return any(lo <= cp <= hi for lo, hi in _FALLBACK_RANGES)


_fc_match_cache = {}


def _fallback_font(ch, size):
    """Resolves a character DejaVu Sans doesn't cover to whatever font the
    system's own fontconfig setup already has installed for it (Noto Sans
    CJK, an emoji font, ...) - via `fc-match`, the standard system font
    resolver, rather than hardcoding specific package paths that vary by
    distro/installation. Returns None if fontconfig has nothing better (or
    isn't installed at all), or if the match it finds can't actually be
    loaded at this pixel size - the emoji range in particular tends to
    resolve to a colour bitmap-strike font (e.g. Noto Color Emoji) that
    only renders at its own fixed sizes, which Pillow can't rasterize
    arbitrarily; callers fall back to the base font (tofu) in that case,
    same as if no fallback existed. A plain (non-colour) emoji font like
    `fonts-noto-emoji`, if installed, works fine here - fontconfig will
    just prefer it automatically once it's on the system."""
    cp = ord(ch)
    key = (cp, size)
    if key in _fc_match_cache:
        return _fc_match_cache[key]

    font = None
    generic = "emoji" if _EMOJI_RANGE[0] <= cp <= _EMOJI_RANGE[1] else ""
    try:
        out = subprocess.check_output(
            ["fc-match", "-f", "%{file}|%{index}", f"{generic}:charset={cp:x}"],
            timeout=1,
        ).decode(errors="replace")
        path, _, index = out.partition("|")
        if path:
            font = ImageFont.truetype(path, size, index=int(index) if index.strip().isdigit() else 0)
    except (subprocess.SubprocessError, OSError, ValueError):
        font = None

    _fc_match_cache[key] = font
    return font


def _text_runs(text, base_font, size):
    """Splits `text` into (font, substring) runs - consecutive characters
    needing the same font. Only characters in _FALLBACK_RANGES ever look up
    a different font than `base_font`; everything else (the common case)
    stays a single run in the base font, so ordinary English/Latin text
    costs nothing extra."""
    runs = []
    cur_font, cur_chars = base_font, []
    for ch in text:
        font = (_fallback_font(ch, size) or base_font) if _needs_fallback_font(ch) else base_font
        if font is cur_font:
            cur_chars.append(ch)
        else:
            if cur_chars:
                runs.append((cur_font, "".join(cur_chars)))
            cur_font, cur_chars = font, [ch]
    if cur_chars:
        runs.append((cur_font, "".join(cur_chars)))
    return runs or [(base_font, "")]


def _runs_width(draw, runs):
    return sum(draw.textlength(s, font=f) for f, s in runs)


def _draw_runs(draw, x, y, runs, fill):
    for font, s in runs:
        draw.text((x, y), s, font=font, fill=fill)
        x += draw.textlength(s, font=font)



def get_wallpaper_path():
    """Reads the current GNOME desktop wallpaper file path via gsettings.
    Returns None if not on GNOME, nothing is set, or it isn't a local file."""
    for key in ("picture-uri-dark", "picture-uri"):
        try:
            uri = subprocess.check_output(
                ["gsettings", "get", "org.gnome.desktop.background", key],
                timeout=1,
            ).decode().strip().strip("'")
        except (subprocess.SubprocessError, OSError):
            return None
        if not uri:
            continue
        parsed = urllib.parse.urlparse(uri)
        if parsed.scheme == "file":
            return urllib.request.url2pathname(parsed.path)
    return None


# Steam gives "Add a Non-Steam Game" shortcuts (which is what Heroic's
# "add to Steam" makes) ids with the high bit set - so a Heroic game started
# from Steam has the launcher itself tagged with such an id. It isn't a real
# AppID with any art behind it.
STEAM_SHORTCUT_APPID_MIN = 2 ** 31


def _detect_running_game_appid():
    """Best-effort detection of a currently-running game, from environment
    variables the launchers set on every game process they start:
      - Steam sets SteamAppId - the game's Steam AppID, which is exactly what
        SteamGridDB's API keys off. 0 (what Proton run by something other
        than Steam, e.g. Heroic's umu, sets) and the huge ids Steam gives its
        non-Steam-game shortcuts aren't real AppIDs, so those are ignored.
      - Heroic (Epic/GOG/Amazon/sideloaded, Wine or native) sets
        HEROIC_APP_NAME; that's returned as "heroic:<app name>" and its art
        is then looked up by the game's title (see _heroic_game_info()).
    A Steam game wins if both are somehow present. Returns None if nothing
    is currently running (or it wasn't started by one of those launchers)."""
    heroic = None
    try:
        for proc in psutil.process_iter():
            try:
                env = proc.environ()
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                continue
            appid = env.get("SteamAppId")
            if appid and appid.isdigit() and 0 < int(appid) < STEAM_SHORTCUT_APPID_MIN:
                return appid
            name = env.get("HEROIC_APP_NAME")
            if name and heroic is None:
                heroic = f"heroic:{name}"
    except OSError:
        pass
    return heroic


# Where Heroic keeps its config (native install, then the Flatpak's) - its
# cached store libraries have every owned game's title and art URLs.
HEROIC_CONFIG_DIRS = (
    os.path.expanduser("~/.config/heroic"),
    os.path.expanduser("~/.var/app/com.heroicgameslauncher.hgl/config/heroic"),
)
_HEROIC_LIBRARIES = (  # (file under a config dir, key holding the game list)
    ("store_cache/legendary_library.json", "library"),
    ("store_cache/gog_library.json", "games"),
    ("store_cache/nile_library.json", "library"),
    ("sideload_apps/library.json", "games"),
)
_heroic_info_cache = {}


def _heroic_game_info(game_id):
    """{"title", "art_cover", "art_square", "art_background"} for a
    "heroic:<app name>" game id, from Heroic's cached libraries; None if it
    isn't in any of them. (Heroic's art_square is the tall/portrait art and
    art_cover the wide one.)"""
    app_name = game_id.split(":", 1)[1] if game_id.startswith("heroic:") else game_id
    if app_name in _heroic_info_cache:
        return _heroic_info_cache[app_name]
    for base in HEROIC_CONFIG_DIRS:
        for filename, key in _HEROIC_LIBRARIES:
            try:
                with open(os.path.join(base, filename)) as f:
                    games = json.load(f).get(key) or []
            except (OSError, ValueError, AttributeError):
                continue
            for game in games:
                if game.get("app_name") == app_name and game.get("title"):
                    _heroic_info_cache[app_name] = game
                    return game
    return None


def describe_game(game_id):
    """Human-readable name for a running-game id, for the GUI's status line."""
    if game_id and game_id.startswith("heroic:"):
        info = _heroic_game_info(game_id)
        return info["title"] if info else game_id.split(":", 1)[1]
    return f"AppID {game_id}"


def _cache_name(game_id):
    """Filesystem-safe cache file stem for a game id."""
    return "".join(c if c.isalnum() or c in "._-" else "_" for c in game_id)


def _normalize_title(text):
    return "".join(c for c in (text or "").casefold() if c.isalnum())


_game_appid_cache = {"time": 0.0, "appid": None}


def get_running_game_appid():
    """Cached, throttled wrapper around _detect_running_game_appid() -
    scanning every running process's environ is too heavy to redo every
    single frame like the rest of the panel's stats."""
    now = time.time()
    if now - _game_appid_cache["time"] > GAME_DETECT_INTERVAL_S:
        _game_appid_cache["appid"] = _detect_running_game_appid()
        _game_appid_cache["time"] = now
    return _game_appid_cache["appid"]


GAME_IMAGE_FETCH_RETRY_S = 30  # cooldown before retrying a failed fetch
                               # (bad/missing key, no image, offline, ...)
                               # - without this, "game" mode's per-second
                               # preview refresh would hammer the API every
                               # tick while a game is running and the fetch
                               # keeps failing

# Separate failure caches per image type/appid, not a shared one keyed by
# appid alone - a grid-fetch failure shouldn't cool down a hero fetch for
# the same game (they're independent SteamGridDB endpoints/results).
_grid_fetch_failures = {}
_hero_fetch_failures = {}

_USER_AGENT = "risemode-smart-screen-driver/1.0"
# Without a real User-Agent, urllib's default ("Python-urllib/x.y") gets
# blocked outright by SteamGridDB's Cloudflare WAF - a 403 with Cloudflare
# error 1010 ("browser/client denied"), not an auth or rate-limit problem
# at all, before the request even reaches their API or CDN.


_sgdb_game_ids = {}  # game title -> SteamGridDB game id (for non-Steam games)


def _sgdb_game_segment(game_id, api_key):
    """The SteamGridDB API path piece that names this game: "steam/<appid>"
    for a Steam game, or "game/<id>" for a Heroic one, found by searching
    SteamGridDB for its title. None if that fails."""
    if game_id.isdigit():
        return f"steam/{game_id}"
    info = _heroic_game_info(game_id)
    if not info:
        return None
    title = info["title"]
    if title not in _sgdb_game_ids:
        request = urllib.request.Request(
            f"{STEAMGRIDDB_API_BASE}/search/autocomplete/{urllib.parse.quote(title, safe='')}",
            headers={"Authorization": f"Bearer {api_key}", "User-Agent": _USER_AGENT},
        )
        try:
            with urllib.request.urlopen(request, timeout=4) as resp:
                results = json.loads(resp.read().decode()).get("data") or []
        except (urllib.error.URLError, OSError, ValueError):
            return None
        if not results:
            return None
        exact = [r for r in results if _normalize_title(r.get("name")) == _normalize_title(title)]
        _sgdb_game_ids[title] = (exact or results)[0].get("id")
    return f"game/{_sgdb_game_ids[title]}" if _sgdb_game_ids[title] else None


def _fetch_game_image(appid, api_key, *, endpoint, query, cache_dir, failures, rank_key):
    """Shared fetch/cache logic behind _fetch_game_grid_path() and
    _fetch_game_hero_path(): queries SteamGridDB's `endpoint` for `appid`,
    picks the best entry per `rank_key`, and downloads it to `cache_dir` -
    caching to disk on first use, since the art doesn't change, so every
    later call for the same game is just a cache hit, not a repeat
    API/network round-trip. Returns None on any failure (no API key
    configured, no network, no image available for this game, ...) so
    callers can fall back cleanly to the base background instead."""
    os.makedirs(cache_dir, exist_ok=True)
    stem = _cache_name(appid)
    for ext in ("png", "jpg", "jpeg", "webp"):
        cached = os.path.join(cache_dir, f"{stem}.{ext}")
        if os.path.isfile(cached):
            return cached
    if not api_key:
        return None
    last_failure = failures.get(appid)
    if last_failure is not None and time.time() - last_failure < GAME_IMAGE_FETCH_RETRY_S:
        return None

    def _fail():
        failures[appid] = time.time()
        return None

    segment = _sgdb_game_segment(appid, api_key)
    if segment is None:
        return _fail()
    url = f"{STEAMGRIDDB_API_BASE}/{endpoint}/{segment}?{query}"
    request = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {api_key}",
        "User-Agent": _USER_AGENT,
    })
    try:
        with urllib.request.urlopen(request, timeout=4) as resp:
            payload = json.loads(resp.read().decode())
    except (urllib.error.URLError, OSError, ValueError):
        return _fail()

    items = payload.get("data") or []
    if not items:
        return _fail()
    best = max(items, key=rank_key)
    image_url = best.get("url")
    if not image_url:
        return _fail()

    ext = image_url.rsplit(".", 1)[-1].split("?")[0].lower()
    if ext not in ("png", "jpg", "jpeg", "webp"):
        ext = "png"
    dest = os.path.join(cache_dir, f"{stem}.{ext}")
    image_request = urllib.request.Request(image_url, headers={"User-Agent": _USER_AGENT})
    try:
        with urllib.request.urlopen(image_request, timeout=6) as resp:
            image_bytes = resp.read()
        with open(dest, "wb") as f:
            f.write(image_bytes)
    except (urllib.error.URLError, OSError):
        return _fail()
    return dest


def _fetch_game_grid_path(appid, api_key):
    """The given Steam appid's top-voted portrait grid (600x900) - fits
    vertical orientation's tall panel far better than a wide hero image
    would."""
    return _fetch_game_image(
        appid, api_key,
        endpoint="grids", query="dimensions=600x900&types=static",
        cache_dir=GRID_CACHE_DIR, failures=_grid_fetch_failures,
        rank_key=lambda g: g.get("score", 0),  # most-voted
    )


def _fetch_game_hero_path(appid, api_key):
    """The given Steam appid's best-rated hero image (SteamGridDB's wide
    background art) - fits horizontal orientation's wide panel far better
    than a portrait grid would. Prefers their 4K/3840x1240 size over the
    standard 1920x620 one when available."""
    return _fetch_game_image(
        appid, api_key,
        endpoint="heroes", query="types=static",
        cache_dir=HERO_CACHE_DIR, failures=_hero_fetch_failures,
        # Prefer 4K art over the standard size regardless of score - only
        # breaking ties by score (most-voted) within whichever size tier
        # is actually available, since most entries carry a score of 0
        # anyway (SteamGridDB's voting is sparse) and a 4K image is the
        # more meaningful "best" here.
        rank_key=lambda h: (h.get("width", 0) >= HERO_4K_WIDTH, h.get("score", 0)),
    )


_steam_grid_failures = {}
_steam_hero_failures = {}

# Where to look for each kind of Steam art, in order. Portrait: the store
# CDN's 2x (1200x1800) first - the Steam client's own cached copy is only
# 300x450 - then 1x, then that local copy (works offline, and for newer
# games whose CDN files live under hashed paths). Hero: the local copy is the
# same 1920x620 as the CDN's, so prefer it and skip the network.
_STEAM_ART_SOURCES = {
    "grid": (("cdn", "library_600x900_2x.jpg"), ("cdn", "library_600x900.jpg"),
             ("local", ("library_600x900.jpg", "library_capsule.jpg"))),
    "hero": (("local", ("library_hero.jpg",)), ("cdn", "library_hero.jpg")),
}


def _find_local_steam_art(appid, names):
    """Path of the first of `names` the Steam client has cached for `appid`
    (flat `<appid>/<name>` or, in newer clients, `<appid>/<hash>/<name>`)."""
    for base in STEAM_LIBRARY_CACHE_DIRS:
        for name in names:
            for pattern in (f"{appid}/{name}", f"{appid}/*/{name}"):
                hits = glob.glob(os.path.join(base, pattern))
                if hits:
                    return hits[0]
    return None


def _fetch_steam_art(appid, kind, cache_dir, failures):
    """Steam's official art for `appid` ("grid" portrait or "hero" wide) -
    from the local Steam library cache or the public store CDN, no API key
    involved. Cached into `cache_dir` like the SteamGridDB images (and
    failures cooled down the same way); None if nothing could be found."""
    os.makedirs(cache_dir, exist_ok=True)
    dest = os.path.join(cache_dir, f"{_cache_name(appid)}.jpg")
    if os.path.isfile(dest):
        return dest
    last_failure = failures.get(appid)
    if last_failure is not None and time.time() - last_failure < GAME_IMAGE_FETCH_RETRY_S:
        return None

    if not appid.isdigit():
        path = _fetch_heroic_game_art(appid, kind, cache_dir, failures, dest)
        if not path:
            failures[appid] = time.time()
        return path

    for source, what in _STEAM_ART_SOURCES[kind]:
        try:
            if source == "local":
                local = _find_local_steam_art(appid, what)
                if local:
                    shutil.copyfile(local, dest)
                    return dest
            else:
                request = urllib.request.Request(
                    f"{STEAM_CDN_BASE}/{appid}/{what}", headers={"User-Agent": _USER_AGENT})
                with urllib.request.urlopen(request, timeout=6) as resp:
                    data = resp.read()
                with open(dest, "wb") as f:
                    f.write(data)
                return dest
        except (urllib.error.URLError, OSError):
            continue  # e.g. a 404 for that file name - try the next candidate
    failures[appid] = time.time()
    return None


_steam_title_ids = {}  # normalized title -> Steam appid or None


def _steam_appid_for_title(title):
    """The Steam AppID of the game with exactly this title (ignoring case and
    punctuation), via the public store search - so a game bought on Epic/GOG
    that's also on Steam can use Steam's art. None when there's no exact match."""
    key = _normalize_title(title)
    if key not in _steam_title_ids:
        request = urllib.request.Request(
            "https://store.steampowered.com/api/storesearch/?cc=us&l=en&term="
            + urllib.parse.quote(title, safe=""),
            headers={"User-Agent": _USER_AGENT},
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as resp:
                items = json.loads(resp.read().decode()).get("items") or []
        except (urllib.error.URLError, OSError, ValueError):
            return None  # not cached - might just be offline right now
        match = [i for i in items if i.get("type") == "app"
                 and _normalize_title(i.get("name")) == key]
        _steam_title_ids[key] = str(match[0]["id"]) if match else None
    return _steam_title_ids[key]


def _fetch_heroic_game_art(game_id, kind, cache_dir, failures, dest):
    """Steam-source art for a Heroic game: the same title's Steam art if it
    exists there, else the art Heroic itself has for the game (its portrait
    `art_square`, or wide `art_background` / `art_cover`). Copied/saved to
    `dest`; None if neither works."""
    info = _heroic_game_info(game_id)
    if not info:
        return None
    steam_id = _steam_appid_for_title(info["title"])
    if steam_id:
        path = _fetch_steam_art(steam_id, kind, cache_dir, failures)
        if path:
            shutil.copyfile(path, dest)
            return dest
    url = (info.get("art_square") if kind == "grid"
           else info.get("art_background") or info.get("art_cover"))
    if not url:
        return None
    try:
        with urllib.request.urlopen(
                urllib.request.Request(url, headers={"User-Agent": _USER_AGENT}), timeout=8) as resp:
            data = resp.read()
        with open(dest, "wb") as f:
            f.write(data)
    except (urllib.error.URLError, OSError):
        return None
    return dest


def _fetch_steam_grid_path(appid, _api_key=None):
    return _fetch_steam_art(appid, "grid", STEAM_GRID_CACHE_DIR, _steam_grid_failures)


def _fetch_steam_hero_path(appid, _api_key=None):
    return _fetch_steam_art(appid, "hero", STEAM_HERO_CACHE_DIR, _steam_hero_failures)


_art_fetch_failures = {}


def _prune_cache_dir(path, keep):
    """Deletes all but the `keep` most-recently-modified files in `path`."""
    try:
        files = [os.path.join(path, f) for f in os.listdir(path)]
        files = [f for f in files if os.path.isfile(f)]
        if len(files) <= keep:
            return
        files.sort(key=os.path.getmtime)
        for f in files[: len(files) - keep]:
            try:
                os.remove(f)
            except OSError:
                pass
    except OSError:
        pass


_SANDBOXED_PLAYER_NAMES = ("chrome", "chromium", "firefox", "spotify", "vlc")
_sandboxed_path_cache = {}  # reported path -> (resolved path or None, checked-at)
SANDBOXED_PATH_RETRY_S = 5  # how often to re-scan /proc for the same reported
                            # path if it wasn't found last time - the scan
                            # itself is not free, and a still-missing path
                            # rarely resolves a moment later


def _resolve_sandboxed_path(path):
    """Best-effort fallback for a file:// art path reported by a
    Flatpak/Snap-sandboxed player (seen with Chrome via Flatpak: YouTube's
    thumbnail gets saved to a temp file, and MPRIS reports it correctly,
    but the path only exists inside that player's own private /tmp - not
    in this, unsandboxed, process's view of the filesystem at all). Same-
    user processes' sandboxed filesystem is still reachable from outside
    through /proc/<pid>/root/<path>, so this looks for a player-like
    process whose root has the file at that same relative path. Cached per
    reported path (successes verified live, failures cooled down) since
    scanning /proc isn't free and this is called every render frame."""
    cached = _sandboxed_path_cache.get(path)
    if cached is not None:
        resolved, checked_at = cached
        if resolved and os.path.isfile(resolved):
            return resolved
        if resolved is None and time.time() - checked_at < SANDBOXED_PATH_RETRY_S:
            return None

    rel = path.lstrip("/")
    resolved = None
    try:
        for pid_dir in glob.glob("/proc/[0-9]*"):
            try:
                with open(f"{pid_dir}/cmdline", "rb") as f:
                    cmdline = f.read().decode(errors="ignore").lower()
            except OSError:
                continue
            if not any(name in cmdline for name in _SANDBOXED_PLAYER_NAMES):
                continue
            candidate = f"{pid_dir}/root/{rel}"
            if os.path.isfile(candidate):
                resolved = candidate
                break
    except OSError:
        resolved = None

    if len(_sandboxed_path_cache) > 20:
        now = time.time()
        for k, (_, t) in list(_sandboxed_path_cache.items()):
            if now - t > 30:
                _sandboxed_path_cache.pop(k, None)
    _sandboxed_path_cache[path] = (resolved, time.time())
    return resolved


def _fetch_album_art(art_url):
    """Resolves an MPRIS `mpris:artUrl` to a local file path. `file://`
    URLs (Spotify's Linux cache, some local players) are used directly, or
    resolved through a sandboxed player's own filesystem view if the plain
    path doesn't exist (see _resolve_sandboxed_path); `http(s)://` ones
    (browsers, streaming players) are downloaded once and cached to disk
    keyed by a hash of the URL, so the same track never re-fetches. Returns
    None on anything unusable - the widget then draws a plain note-glyph
    placeholder instead."""
    if not art_url:
        return None
    parsed = urllib.parse.urlparse(art_url)
    if parsed.scheme == "file":
        path = urllib.request.url2pathname(parsed.path)
        if os.path.isfile(path):
            return path
        return _resolve_sandboxed_path(path)
    if parsed.scheme not in ("http", "https"):
        return None

    os.makedirs(ART_CACHE_DIR, exist_ok=True)
    key = hashlib.sha1(art_url.encode()).hexdigest()
    for ext in ("jpg", "jpeg", "png", "webp"):
        cached = os.path.join(ART_CACHE_DIR, f"{key}.{ext}")
        if os.path.isfile(cached):
            return cached

    last_failure = _art_fetch_failures.get(key)
    if last_failure is not None and time.time() - last_failure < ART_FETCH_RETRY_S:
        return None

    ext = parsed.path.rsplit(".", 1)[-1].lower()
    if ext not in ("jpg", "jpeg", "png", "webp"):
        ext = "jpg"
    dest = os.path.join(ART_CACHE_DIR, f"{key}.{ext}")
    try:
        request = urllib.request.Request(art_url, headers={"User-Agent": _USER_AGENT})
        with urllib.request.urlopen(request, timeout=6) as resp:
            data = resp.read()
        with open(dest, "wb") as f:
            f.write(data)
    except (urllib.error.URLError, OSError):
        _art_fetch_failures[key] = time.time()
        return None
    _prune_cache_dir(ART_CACHE_DIR, ART_CACHE_KEEP)
    return dest


def resolve_background_path(config):
    """Figures out which image path load_background() should actually
    display. Starts from the base background_mode:
      - "custom" uses the saved wallpaper path as-is.
      - "desktop" (or anything unset) returns None, i.e. always follow the
        live wallpaper.

    Game Mode (game_mode_enabled) isn't a third alternative to those - it's
    an overlay on top of whichever base is picked, swapping in the
    currently-running game's cover art only while a game is actually
    detected and art for it is fetchable (from SteamGridDB or Steam's own art,
    per game_image_source) - a portrait grid image in
    vertical orientation, a wide hero image in horizontal (each fits its
    panel shape far better than the other would). The instant no game is
    running (or no art could be fetched), this falls straight back through
    to the base path above - so it's never stuck showing stale art from a
    game that has since closed.
    """
    mode = config.get(
        "background_mode", "custom" if config.get("wallpaper") else "desktop"
    )
    base_path = config.get("wallpaper") if mode == "custom" else None

    if config.get("game_mode_enabled"):
        appid = get_running_game_appid()
        if appid:
            api_key = config.get("steamgriddb_api_key", "")
            horizontal = config.get("orientation", "vertical") == "horizontal"
            if config.get("game_image_source", "steamgriddb") == "steam":
                fetch = _fetch_steam_hero_path if horizontal else _fetch_steam_grid_path
            else:
                fetch = _fetch_game_hero_path if horizontal else _fetch_game_grid_path
            image_path = fetch(appid, api_key)
            if image_path:
                return image_path

    return base_path


def _relative_luminance(rgb):
    """Standard perceived-brightness weighting (ITU-R BT.709), 0 (black) to
    1 (white) - human vision is far more sensitive to green than red or
    blue, so a plain (r+g+b)/3 average would misjudge e.g. a pure-green
    background as darker than it reads."""
    r, g, b = (c / 255 for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _color_at_luminance(hue, max_sat, target_luminance):
    """Finds an RGB at the given hue whose perceived luminance lands close
    to target_luminance, searching both value and saturation (up to
    max_sat). A saturated hue alone often can't reach a given target - a
    pure, fully-saturated red only reaches ~0.21 luminance even at HSV
    V=1.0 (red gets a small weight in perceived brightness - see
    _relative_luminance), so pushing V without also being willing to
    desaturate would silently fail to actually get any lighter, e.g.
    trying to make a light accent out of an already-vivid red background.
    Desaturating toward white/black is what actually moves luminance the
    rest of the way once the hue's own headroom runs out."""
    best_rgb, best_diff = None, None
    for i in range(13):
        v = i / 12
        for sat_frac in (1.0, 0.7, 0.4, 0.15, 0.0):
            r, g, b = colorsys.hsv_to_rgb(hue, max_sat * sat_frac, v)
            rgb = (r * 255, g * 255, b * 255)
            diff = abs(_relative_luminance(rgb) - target_luminance)
            if best_diff is None or diff < best_diff:
                best_diff, best_rgb = diff, rgb
    return [round(c) for c in best_rgb]


def _compute_auto_colors(bg_img):
    """Derives a color scheme from the background image, in two parts:

    1. Value/text color: plain black-or-white choice based on the
       background's overall luminance (the standard trick for guaranteed
       legible text on an arbitrary background - whichever of the two
       extremes has more contrast against the average brightness always
       reads clearly, unlike trying to pick some "just right" mid-tone).
    2. Label/secondary accent: the background's *own* average hue, not a
       rotated one - rotating away from it (complementary or triadic, both
       tried first) got contrast by picking a hue foreign to the photo,
       which read as random and clashing rather than belonging to it.
       Keeping the same hue makes the accent read as "a vivid shade of
       this photo's own color" instead. Contrast comes from targeting an
       actual perceived-luminance gap against the background via
       _color_at_luminance() (see there for why raw HSV brightness alone
       isn't enough), light against a dark background or dark against a
       light one. Label and secondary target different luminance gaps of
       that *same* hue rather than different hues, so they stay visually
       related to each other and to the photo.

    The separator blends the value color partway into the average
    background tone, keeping it the same subtle, low-key divider the
    fixed color schemes use rather than a high-contrast line competing
    for attention.
    """
    avg_r, avg_g, avg_b = bg_img.resize((1, 1), Image.LANCZOS).getpixel((0, 0))[:3]
    dark_bg = _relative_luminance((avg_r, avg_g, avg_b)) < 0.5

    value_color = [255, 255, 255] if dark_bg else [20, 20, 20]

    h, s, _v = colorsys.rgb_to_hsv(avg_r / 255, avg_g / 255, avg_b / 255)
    accent_sat = max(s, 0.6)
    label_rgb = _color_at_luminance(h, accent_sat, 0.88 if dark_bg else 0.12)
    secondary_rgb = _color_at_luminance(h, accent_sat, 0.68 if dark_bg else 0.28)

    separator_color = [
        round(0.35 * v + 0.65 * bg) for v, bg in zip(value_color, (avg_r, avg_g, avg_b))
    ]

    return {
        "label": label_rgb,
        "value": value_color,
        "secondary": secondary_rgb,
        "separator": separator_color,
    }


_background_cache = {
    "path": None, "mtime": None, "canvas_size": None, "image": None, "auto_colors": None,
}


def get_auto_colors(wallpaper_override=None, canvas_size=(WIDTH, HEIGHT)):
    """Colors derived from the current background image (see
    _compute_auto_colors) - cached alongside the background itself in
    load_background(), so this is only recomputed when the background
    actually changes, not every frame."""
    load_background(wallpaper_override, canvas_size)  # ensures the cache below is current
    return _background_cache["auto_colors"] or DEFAULT_COLORS


def load_background(wallpaper_override=None, canvas_size=(WIDTH, HEIGHT)):
    """Loads the panel background, center-cropped and scaled to fill the
    given logical canvas size (see CANVAS_SIZES - portrait for "vertical",
    landscape for "horizontal") and dimmed so stat text stays readable over
    it. If wallpaper_override is a readable file, it's used as-is (this is
    how the GUI's chosen image and the saved config's override both flow
    in); otherwise falls back to the desktop wallpaper. Cached and only
    re-decoded if the effective path, its mtime, or the requested
    canvas_size changes (switching orientation needs a differently-cropped
    image, not just a resize). Falls back to a plain dark background if
    nothing is set/found/readable."""
    if wallpaper_override and os.path.isfile(wallpaper_override):
        path = wallpaper_override
    else:
        path = get_wallpaper_path()
    if path is None or not os.path.isfile(path):
        fallback = Image.new("RGB", canvas_size, BG_FALLBACK)
        if _background_cache["path"] is not None or _background_cache["canvas_size"] != canvas_size:
            # was showing a real image (or a different-sized fallback)
            # before, now isn't - keep auto_colors in sync rather than
            # leaving it stale from that last image.
            _background_cache.update(
                path=None, mtime=None, canvas_size=canvas_size, image=fallback,
                auto_colors=_compute_auto_colors(fallback),
            )
        return fallback

    mtime = os.path.getmtime(path)
    if (_background_cache["path"] == path and _background_cache["mtime"] == mtime
            and _background_cache["canvas_size"] == canvas_size):
        return _background_cache["image"]

    try:
        src = Image.open(path).convert("RGB")
        canvas_w, canvas_h = canvas_size
        target_ratio = canvas_w / canvas_h
        # Which axis to fit is forced by the canvas' own shape (portrait
        # canvas -> fit height, landscape -> fit width), not auto-picked by
        # comparing to the source image's own aspect ratio - an unusual
        # source photo (e.g. already portrait-shaped) would otherwise flip
        # which axis gets cropped instead of always cropping the same one
        # for a given orientation.
        if canvas_h >= canvas_w:
            new_width = round(src.height * target_ratio)
            left = (src.width - new_width) // 2
            src = src.crop((left, 0, left + new_width, src.height))
        else:
            new_height = round(src.width / target_ratio)
            top = (src.height - new_height) // 2
            src = src.crop((0, top, src.width, top + new_height))
        src = src.resize(canvas_size, Image.LANCZOS)
        img = Image.blend(src, Image.new("RGB", canvas_size, (0, 0, 0)),
                           BG_DIM_ALPHA / 255)
    except (OSError, ValueError):
        img = Image.new("RGB", canvas_size, BG_FALLBACK)

    _background_cache.update(
        path=path, mtime=mtime, canvas_size=canvas_size, image=img,
        auto_colors=_compute_auto_colors(img),
    )
    return img

_fps_history = deque(maxlen=200)


_marquee_state = {}  # (text, font id, window width) -> {"off": px, "t": last-drawn time}
MARQUEE_SPEED_PX_S = 55  # scroll rate, wall-clock based so it looks the same
                         # regardless of the actual render frame rate


class _WidgetCanvas:
    """Stands in for both the ImageDraw and the Image while one widget is
    drawn: every coordinate is shifted by the widget's user offset, and the
    union of everything drawn is tracked as the widget's bounding box (used
    by the settings GUI to hit-test drags). Measuring calls (textlength/
    textbbox) are passed straight through untranslated."""

    def __init__(self, img, draw, offset=(0, 0)):
        self._img, self._draw = img, draw
        self.dx, self.dy = offset
        self.bbox = None
        self.im = draw.im

    def _grow(self, x0, y0, x1, y1):
        if x1 <= x0 or y1 <= y0:
            return
        b = self.bbox
        self.bbox = (x0, y0, x1, y1) if b is None else (
            min(b[0], x0), min(b[1], y0), max(b[2], x1), max(b[3], y1))

    def text(self, xy, text, font=None, fill=None):
        xy = (xy[0] + self.dx, xy[1] + self.dy)
        self._draw.text(xy, text, font=font, fill=fill)
        if text:
            self._grow(*self._draw.textbbox(xy, text, font=font))

    def textlength(self, text, font=None):
        return self._draw.textlength(text, font=font)

    def textbbox(self, xy, text, font=None):
        return self._draw.textbbox(xy, text, font=font)

    def line(self, xy, fill=None, width=0):
        pts = [(x + self.dx, y + self.dy) for x, y in xy]
        self._draw.line(pts, fill=fill, width=width)
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        self._grow(min(xs), min(ys) - width / 2, max(xs), max(ys) + width / 2)

    def rounded_rectangle(self, xy, radius=0, fill=None):
        x0, y0, x1, y1 = xy[0] + self.dx, xy[1] + self.dy, xy[2] + self.dx, xy[3] + self.dy
        self._draw.rounded_rectangle([x0, y0, x1, y1], radius=radius, fill=fill)
        self._grow(x0, y0, x1, y1)

    def crop(self, box):
        return self._img.crop((box[0] + self.dx, box[1] + self.dy,
                               box[2] + self.dx, box[3] + self.dy))

    def paste(self, im, box, mask=None):
        x, y = box[0] + self.dx, box[1] + self.dy
        self._img.paste(im, (x, y), mask)
        self._grow(x, y, x + im.width, y + im.height)


class _Widgets:
    """One _WidgetCanvas per widget name for a frame, created on first use
    with that widget's saved offset. boxes() then reports where each widget
    actually ended up."""

    def __init__(self, img, draw, offsets):
        self._img, self._draw, self._offsets = img, draw, offsets
        self._canvases = {}

    def __getitem__(self, name):
        if name not in self._canvases:
            self._canvases[name] = _WidgetCanvas(
                self._img, self._draw, self._offsets.get(name, (0, 0)))
        return self._canvases[name]

    def boxes(self):
        return {n: tuple(round(v) for v in c.bbox)
                for n, c in self._canvases.items() if c.bbox}


def _line_height(draw, text, font):
    """(pixel height, top offset) of one line - the top offset is what to
    subtract from a baseline y so the glyph tops sit flush at it."""
    bb = draw.textbbox((0, 0), text or "X", font=font)
    return bb[3] - bb[1], bb[1]


def _draw_text_line(img, draw, x, y_top, w, text, font, fill, align="left"):
    """One line of text in the window (x, y_top)..(x+w, y_top+height). If it
    fits it's drawn statically (align "left" or "center"); if it's wider
    than the window it scrolls left in a continuous loop with a blank gap
    between the wrapping copies, clipped to the window. `text` is split into
    per-character-range font runs first (see _text_runs) so CJK/emoji in
    track titles or artist names render instead of tofu, wherever the
    system has a font installed that covers them. Returns the line's pixel
    height."""
    text = " ".join(text.split())
    line_h, top = _line_height(draw, text, font)
    if not text:
        return line_h
    runs = _text_runs(text, font, font.size)
    tw = _runs_width(draw, runs)
    if tw <= w:
        tx = x + (w - tw) / 2 if align == "center" else x
        _draw_runs(draw, tx, y_top - top, runs, fill)
        return line_h

    gap = max(60, round(w * 0.35))
    period = tw + gap
    now = time.time()
    key = (text, id(font), int(w))
    st = _marquee_state.get(key)
    if st is None:
        if len(_marquee_state) > 24:  # drop entries not drawn in the last 5s
            for k in [k for k, v in _marquee_state.items() if now - v["t"] > 5]:
                _marquee_state.pop(k, None)
        st = _marquee_state[key] = {"off": 0.0, "t": now}
    st["off"] = (st["off"] + (now - st["t"]) * MARQUEE_SPEED_PX_S) % period
    st["t"] = now
    off = st["off"]

    x0, y0, wi = int(x), int(y_top), int(w)
    region = img.crop((x0, y0, x0 + wi, y0 + line_h))
    rdraw = ImageDraw.Draw(region)
    for start in (-off, period - off):
        _draw_runs(rdraw, start, -top, runs, fill)
    img.paste(region, (x0, y0))
    return line_h


# Video thumbnails (YouTube and the like) are wide, album covers square.
# MPRIS doesn't say which kind of media is playing, so the art's own shape
# decides: anything at least this wide is treated as a video and shown at
# VIDEO_THUMB_ASPECT (center-cropped) instead of as a square.
VIDEO_ART_MIN_ASPECT = 1.25
VIDEO_THUMB_ASPECT = 16 / 10


def _load_art(art_path):
    """The art as an RGB image, or None if missing/unreadable."""
    if not art_path:
        return None
    try:
        return Image.open(art_path).convert("RGB")
    except (OSError, ValueError):
        return None


def _is_video_art(art):
    return art is not None and art.width >= art.height * VIDEO_ART_MIN_ASPECT


def _prep_thumb(art, size, colors):
    """(image, mask) for a rounded thumbnail of `size` (w, h), center-cropped
    from `art` to that shape - a note-glyph placeholder when art is None."""
    w, h = size
    if art is not None:
        thumb = ImageOps.fit(art, (w, h), Image.LANCZOS)
    else:
        thumb = Image.new("RGB", (w, h), tuple(round(0.28 * c) for c in colors["value"]))
        td = ImageDraw.Draw(thumb)
        nf = _font(round(min(w, h) * 0.55))
        nb = td.textbbox((0, 0), "♫", font=nf)
        td.text(((w - (nb[2] - nb[0])) / 2 - nb[0],
                 (h - (nb[3] - nb[1])) / 2 - nb[1]),
                "♫", font=nf, fill=tuple(colors["secondary"]))
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [0, 0, w - 1, h - 1], radius=round(min(w, h) * 0.12), fill=255
    )
    return thumb, mask


def _draw_progress_bar(draw, x, y, w, h, progress, colors):
    draw.rounded_rectangle([x, y, x + w, y + h], radius=h / 2,
                           fill=tuple(colors["separator"]))
    filled = max(0.0, min(1.0, progress)) * w
    if filled > h:
        draw.rounded_rectangle([x, y, x + filled, y + h], radius=h / 2,
                               fill=tuple(colors["label"]))


def _draw_music_block(img, draw, box, art_path, title, artist, progress, colors, stacked=False,
                      text_scale=1.0):
    """Draws the "now playing" widget into `box` (x, y, w, h).

    stacked=False (landscape strip): rounded thumbnail on the left, title
    over artist to its right, progress bar under the text - sizes scale off
    the box's height.

    stacked=True (narrow vertical panel): a big centered thumbnail
    (~half the panel width) with centered title/artist and a full-width
    progress bar below it - sizes scale off the box's width, since text
    there gets the whole width rather than a cramped strip beside the art.

    Title/artist that don't fit their line marquee-scroll (see
    _draw_text_line). `art_path` None draws a note-glyph placeholder.
    `text_scale` multiplies the title/artist font size (1.0 = the default
    look) - the Appearance section's secondary size drives it."""
    x, y, w, h = box
    title = title or "Unknown"
    artist = artist or ""
    value = tuple(colors["value"])
    secondary = tuple(colors["secondary"])

    art = _load_art(art_path)
    video = _is_video_art(art)

    if stacked:
        if video:  # wider than the square, so it reads as a video frame
            art_w = round(w * 0.8)
            art_h = round(art_w / VIDEO_THUMB_ASPECT)
        else:
            art_w = art_h = round(w * 0.55)
        thumb, mask = _prep_thumb(art, (art_w, art_h), colors)
        img.paste(thumb, (x + (w - art_w) // 2, y), mask)

        cy = y + art_h + round(w * 0.05)
        line_font = _font(round(w * 0.083 * text_scale))
        cy += _draw_text_line(img, draw, x, cy, w, title, line_font, value, align="center")
        cy += round(w * 0.03)
        if artist:
            cy += _draw_text_line(img, draw, x, cy, w, artist, line_font, secondary, align="center")
            cy += round(w * 0.045)
        if progress is not None:
            _draw_progress_bar(draw, x, cy, w, max(3, round(w * 0.016)), progress, colors)
        return

    pad = round(h * 0.08)
    art_h = max(1, min(h - 2 * pad, round(w * 0.26)))
    art_w = art_h
    if video:  # same height as a cover, wider - capped so text keeps room
        art_w = min(round(art_h * VIDEO_THUMB_ASPECT), round(w * 0.42))
        art_h = round(art_w / VIDEO_THUMB_ASPECT)
    art_x, art_y = x + pad, y + (h - art_h) // 2 if video else y + pad
    thumb, mask = _prep_thumb(art, (art_w, art_h), colors)
    img.paste(thumb, (art_x, art_y), mask)

    text_x = art_x + art_w + round(h * 0.10)
    text_w = max(1, x + w - pad - text_x)
    line_font = _font(round(h * 0.19 * text_scale))
    th, _ = _line_height(draw, title, line_font)
    ah = _line_height(draw, artist, line_font)[0] if artist else 0
    line_gap = round(h * 0.09)
    bar_h = max(3, round(h * 0.05))
    block_h = th + line_gap + (ah + line_gap if artist else 0) + bar_h
    cy = y + (h - block_h) / 2

    _draw_text_line(img, draw, text_x, cy, text_w, title, line_font, value)
    cy += th + line_gap
    if artist:
        _draw_text_line(img, draw, text_x, cy, text_w, artist, line_font, secondary)
        cy += ah + line_gap
    if progress is not None:
        _draw_progress_bar(draw, text_x, cy, text_w, bar_h, progress, colors)


def _vpitch(base_px, size, role):
    """A vertical-layout line pitch (`base_px` at the default size for
    `role`) scaled with the chosen text size, so bigger/smaller text keeps
    the same proportional breathing room instead of overlapping or leaving
    gaps. At the default size this is exactly `base_px`."""
    return round(base_px * size / DEFAULT_FONT_SIZES["vertical"][role])


def _draw_device_block(draw, y, label, value_text, secondary_parts, colors, sizes):
    """Draws one `LABEL` / big-value block with optional smaller secondary
    readings (temperature, VRAM, power, ...) packed onto a single line right
    below it - the shared "device" visual theme CPU and GPU both use in the
    vertical layout (a stack of these, top to bottom). secondary_parts is a
    list of text strings (colors["secondary"] is used for all of them -
    callers used to pass a color per part, but every caller always passed
    the same one anyway); pass [] for none. `sizes` is the label/value/
    secondary size dict (see get_font_sizes)."""
    f_label, f_value, f_sec = (_font(sizes[r]) for r in FONT_SIZE_ROLES)
    draw.text((20, y), label, font=f_label, fill=tuple(colors["label"]))
    y += _vpitch(44, sizes["label"], "label")
    if value_text is not None:  # None = usage toggle off, temp/etc. still on
        draw.text((20, y), value_text, font=f_value, fill=tuple(colors["value"]))
        y += _vpitch(70 if secondary_parts else 90, sizes["value"], "value")
    if secondary_parts:
        x = 20
        gap = _vpitch(24, sizes["secondary"], "secondary")
        if len(secondary_parts) > 1:
            # a big secondary size can push the line past the panel edge -
            # tighten the gaps between readings (down to a small minimum)
            text_w = sum(draw.textlength(t, font=f_sec) for t in secondary_parts)
            room = (draw.im.size[0] - 40 - text_w) / (len(secondary_parts) - 1)
            gap = max(8, min(gap, room))
        for text in secondary_parts:
            draw.text((x, y), text, font=f_sec, fill=tuple(colors["secondary"]))
            x += draw.textlength(text, font=f_sec) + gap
        y += _vpitch(60, sizes["secondary"], "secondary")
    return y


# Distance from the vertical layout's bottom edge up to the top of the
# date line; the time sits one time-line pitch above it, and the music
# widget anchors 40px above whichever of the two is topmost - so moving this
# moves the whole clock group together.
VERTICAL_DATE_TOP_FROM_BOTTOM = 100


def _render_vertical(img, draw, canvas_w, canvas_h, sensors, cpu, mem, cpu_temp,
                      gpu_load, gpu_temp, gpu_vram_used, gpu_power,
                      fps, fps_low1, frametime, colors, music, sizes, widgets):
    """The original portrait layout: one column, each enabled block stacked
    top to bottom (CPU, RAM, GPU, a separator, FPS/1% low/frame time), with
    the clock (and the now-playing widget just above it) pinned to the
    bottom regardless of what's above them. `sizes` is the label/value/
    secondary text size dict for this layout; line spacing scales with it
    (see _vpitch)."""
    label_color = tuple(colors["label"])
    value_color = tuple(colors["value"])
    separator_color = tuple(colors["separator"])
    f_label, f_value, _f_sec = (_font(sizes[r]) for r in FONT_SIZE_ROLES)
    label_pitch = _vpitch(44, sizes["label"], "label")      # label -> its value
    value_pitch = _vpitch(90, sizes["value"], "value")      # value -> next block

    y = 40
    if sensors.get("cpu", True) or sensors.get("cpu_temp", True):
        primary = f"{cpu:.0f}%" if sensors.get("cpu", True) else None
        secondary = []
        if sensors.get("cpu_temp", True) and cpu_temp is not None:
            secondary.append(f"{cpu_temp:.0f}°C")
        y = _draw_device_block(widgets["cpu"], y, "CPU", primary, secondary, colors, sizes)

    if sensors.get("ram", True):
        y = _draw_device_block(widgets["ram"], y, "RAM", f"{mem:.0f}%", [], colors, sizes)

    if sensors.get("gpu", True) and gpu_load is not None:
        secondary = []
        if sensors.get("gpu_temp", True) and gpu_temp is not None:
            secondary.append(f"{gpu_temp:.0f}°C")
        if sensors.get("gpu_vram", True) and gpu_vram_used is not None:
            secondary.append(f"{gpu_vram_used / 1024:.1f}GB")
        if sensors.get("gpu_power", True) and gpu_power is not None:
            secondary.append(f"{gpu_power:.0f}W")
        y = _draw_device_block(widgets["gpu"], y, "GPU", f"{gpu_load:.0f}%", secondary, colors, sizes)

    if sensors.get("fps", True) or sensors.get("frametime", True):
        y += 30
        draw.line([(20, y), (canvas_w - 20, y)], fill=separator_color, width=2)
        y += 30

    def stat(name, label, text):
        nonlocal y
        w = widgets[name]
        w.text((20, y), label, font=f_label, fill=label_color)
        y += label_pitch
        w.text((20, y), text, font=f_value, fill=value_color)
        y += value_pitch

    if sensors.get("fps", True):
        stat("fps", "FPS", f"{fps:.1f}" if fps is not None else "--")
    if sensors.get("fps_low1", True):
        stat("fps_low1", "1% LOW", f"{fps_low1:.1f}" if fps_low1 is not None else "--")
    if sensors.get("frametime", True):
        stat("frametime", "FRAME TIME", f"{frametime:.1f}ms" if frametime is not None else "--")

    # Time and date are independent toggles, each with its own fixed slot -
    # switching one off never moves the other. The music widget anchors
    # above whichever of the two is topmost (or the bottom edge if neither).
    show_time = sensors.get("clock", True)
    show_date = sensors.get("date", True)
    # The time is value-role text (value size); the date is drawn in the
    # label colour so it follows the label size. The date anchors to the
    # bottom (pushed up only if a big size would run off the canvas) and the
    # time sits one value-size-scaled line above it - so a bigger time grows
    # upward rather than into the date.
    date_bottom = draw.textbbox((0, 0), "00/00/0000", font=f_label)[3]
    date_y = min(canvas_h - VERTICAL_DATE_TOP_FROM_BOTTOM, canvas_h - 12 - date_bottom)
    time_y = date_y - _vpitch(70, sizes["value"], "value")
    clock_top = time_y if show_time else (date_y if show_date else None)

    if sensors.get("music", True) and music:
        bw = canvas_w - 40
        # The widget's title/artist text follows the secondary size (both
        # share one size, per the earlier request), scaled from its own
        # box-relative base so the default look is unchanged.
        text_scale = sizes["secondary"] / DEFAULT_FONT_SIZES["vertical"]["secondary"]
        # art (~0.55*w) + room for the two centered text lines and the bar
        block_h = round(bw * 0.55) + round(bw * 0.34 * text_scale)
        block_bottom = (clock_top - 40) if clock_top is not None else (canvas_h - 40)
        _draw_music_block(
            widgets["music"], widgets["music"], (20, block_bottom - block_h, bw, block_h),
            _fetch_album_art(music.get("art_url")),
            music.get("title"), music.get("artist"), _music_progress(music), colors,
            stacked=True, text_scale=text_scale,
        )

    for shown, name, text, font, fill, y in (
        (show_time, "clock", time.strftime("%H:%M:%S"), f_value, value_color, time_y),
        (show_date, "date", time.strftime("%d/%m/%Y"), f_label, label_color, date_y),
    ):
        if shown:
            tw = draw.textlength(text, font=font)
            widgets[name].text(((canvas_w - tw) / 2, y), text, font=font, fill=fill)


def _draw_column(widgets, x0, col_width, canvas_h, label, value_text, secondary_text, owners,
                 colors, sizes):
    """Draws one label/value/secondary group centered (both axes) within a
    column of the given width - the horizontal layout's equivalent of
    _draw_device_block, since a short, wide canvas has room for several of
    these side by side but not stacked on top of each other. label=None
    skips that line entirely (used for the clock, which the vertical layout
    also shows with no label above it, just the time then the date).
    `owners` names the draggable widget each of the three lines belongs to
    (they differ only for the clock column, where time and date are
    separate widgets)."""
    lines = []
    if label:
        lines.append((label, _font(sizes["label"]), tuple(colors["label"]), owners[0]))
    if value_text is not None:  # None = just the small secondary line (date-only clock)
        lines.append((value_text, _font(sizes["value"]), tuple(colors["value"]), owners[1]))
    if secondary_text:
        lines.append((secondary_text, _font(sizes["secondary"]), tuple(colors["secondary"]),
                      owners[2]))
    if not lines:
        return

    gap = 8
    heights = [widgets[owner].textbbox((0, 0), text, font=font)[3]
               for text, font, _, owner in lines]
    total_h = sum(heights) + gap * (len(lines) - 1)
    y = (canvas_h - total_h) / 2
    for (text, font, color, owner), h in zip(lines, heights):
        canvas = widgets[owner]
        w = canvas.textlength(text, font=font)
        canvas.text((x0 + (col_width - w) / 2, y), text, font=font, fill=color)
        y += h + gap


def _column_widths(draw, columns, sizes, total_w, pad=24):
    """Column widths for the horizontal layout. Columns are equal by default,
    but a big font size can make one's text wider than its equal share (the
    clock's time, mostly) - such a column keeps its natural width and the
    rest split what's left, so nothing gets clipped or overlaps a neighbour.
    If even that doesn't fit, everything scales down proportionally."""
    fonts = (("label", 0), ("value", 1), ("secondary", 2))
    naturals = []
    for column in columns:
        w = 0
        for role, idx in fonts:
            text = column[idx]
            if text:
                w = max(w, draw.textlength(text, font=_font(sizes[role])))
        naturals.append(w + pad)

    if sum(naturals) >= total_w:
        scale = total_w / sum(naturals)
        return [n * scale for n in naturals]

    widths = [None] * len(columns)
    free = list(range(len(columns)))
    remaining = total_w
    while free:
        share = remaining / len(free)
        wide = [i for i in free if naturals[i] > share]
        if not wide:
            for i in free:
                widths[i] = share
            break
        for i in wide:
            widths[i] = naturals[i]
            remaining -= naturals[i]
            free.remove(i)
    return widths


def _render_horizontal(img, draw, canvas_w, canvas_h, sensors, cpu, mem, cpu_temp,
                        gpu_load, gpu_temp, gpu_vram_used, gpu_power,
                        fps, fps_low1, frametime, colors, music, sizes, widgets):
    """The landscape layout: since the canvas is short (canvas_h is the
    panel's native WIDTH, 462px) but wide (canvas_w is its native HEIGHT,
    1920px), there's no room to stack blocks vertically the way the
    portrait layout does - instead each enabled reading gets its own
    column, all in a single row, sized to evenly fill the width. Grouped
    the same way the vertical layout's separator line groups them (system
    stats vs. game stats+clock), just as a vertical divider instead. The
    now-playing widget, when shown, takes a full-width strip along the
    bottom and the columns center in the height left above it."""
    music_strip_h = round(canvas_h * 0.32) if (sensors.get("music", True) and music) else 0
    content_h = canvas_h - music_strip_h

    system_cols = []
    if sensors.get("cpu", True):
        secondary = (
            f"{cpu_temp:.0f}°C" if sensors.get("cpu_temp", True) and cpu_temp is not None else None
        )
        system_cols.append(("CPU", f"{cpu:.0f}%", secondary, ("cpu",) * 3))
    if sensors.get("ram", True):
        system_cols.append(("RAM", f"{mem:.0f}%", None, ("ram",) * 3))
    if sensors.get("gpu", True) and gpu_load is not None:
        parts = []
        if sensors.get("gpu_temp", True) and gpu_temp is not None:
            parts.append(f"{gpu_temp:.0f}°C")
        if sensors.get("gpu_vram", True) and gpu_vram_used is not None:
            parts.append(f"{gpu_vram_used / 1024:.1f}GB")
        if sensors.get("gpu_power", True) and gpu_power is not None:
            parts.append(f"{gpu_power:.0f}W")
        system_cols.append(("GPU", f"{gpu_load:.0f}%", " ".join(parts) if parts else None,
                            ("gpu",) * 3))

    game_cols = []
    if sensors.get("fps", True):
        game_cols.append(("FPS", f"{fps:.1f}" if fps is not None else "--", None,
                          ("fps",) * 3))
    if sensors.get("fps_low1", True):
        game_cols.append(("1% LOW", f"{fps_low1:.1f}" if fps_low1 is not None else "--", None,
                          ("fps_low1",) * 3))
    if sensors.get("frametime", True):
        game_cols.append(("FRAME TIME", f"{frametime:.1f}ms" if frametime is not None else "--",
                          None, ("frametime",) * 3))
    show_time, show_date = sensors.get("clock", True), sensors.get("date", True)
    if show_time or show_date:
        # one column either way; time on top, date under it, and either can
        # be left out (date-only is just the small secondary line)
        game_cols.append((
            None,
            time.strftime("%H:%M:%S") if show_time else None,
            time.strftime("%d/%m/%Y") if show_date else None,
            ("clock", "clock", "date"),
        ))

    columns = system_cols + game_cols
    if columns:
        widths = _column_widths(draw, columns, sizes, canvas_w)
        x = 0
        for (label, value_text, secondary_text, owners), col_width in zip(columns, widths):
            _draw_column(widgets, x, col_width, content_h,
                         label, value_text, secondary_text, owners, colors, sizes)
            x += col_width

        if system_cols and game_cols:
            sep_x = sum(widths[:len(system_cols)])
            margin = content_h * 0.2
            draw.line([(sep_x, margin), (sep_x, content_h - margin)],
                      fill=tuple(colors["separator"]), width=2)

    if music_strip_h:
        _draw_music_block(
            widgets["music"], widgets["music"], (20, content_h, canvas_w - 40, music_strip_h - 12),
            _fetch_album_art(music.get("art_url")),
            music.get("title"), music.get("artist"), _music_progress(music), colors,
            text_scale=sizes["secondary"] / DEFAULT_FONT_SIZES["horizontal"]["secondary"],
        )


def render_stats_pil(config=None, boxes=None):
    """Renders one frame as an upright (non-rotated) PIL Image, at whichever
    logical canvas size and layout the config's orientation calls for (see
    CANVAS_SIZES/_render_vertical/_render_horizontal). config defaults to
    the saved on-disk config; the GUI passes its own in-memory (not-yet-
    applied) selections here to preview them before saving. If `boxes` is a
    dict it's filled with {widget: (x0, y0, x1, y1)} - where each drawn
    widget landed on the logical canvas - for the GUI's drag hit-testing."""
    if config is None:
        config = get_config()
    sensors = config.get("sensors", DEFAULT_SENSORS)
    orientation = config.get("orientation", "vertical")
    if orientation not in ORIENTATIONS:
        orientation = "vertical"
    full_size = CANVAS_SIZES[orientation]
    margins = get_margins(config, orientation)
    # Everything below lays out and draws on just the area inside the
    # margins; it's pasted onto a black full-size canvas at the end.
    canvas_size = (full_size[0] - margins["left"] - margins["right"],
                   full_size[1] - margins["top"] - margins["bottom"])

    game_stats = get_game_stats()
    if config.get("mangohud_when_active_only") and not game_stats:
        # nothing logging right now - drop the MangoHud rows entirely for
        # this frame rather than showing them as "--"
        sensors = {**sensors, "fps": False, "fps_low1": False, "frametime": False}
    fps = game_stats.get("fps")
    frametime = game_stats.get("frametime")
    if fps is None:
        _fps_history.clear()
        fps_low1 = None
    else:
        _fps_history.append(fps)
        fps_low1 = fps
        if len(_fps_history) >= 10:
            sample = sorted(_fps_history)
            cutoff = max(1, len(sample) // 100)
            fps_low1 = sum(sample[:cutoff]) / cutoff

    bg_path = resolve_background_path(config)

    if config.get("color_mode", "custom") == "auto":
        colors = get_auto_colors(bg_path, canvas_size)
    else:
        colors = config.get("colors", DEFAULT_COLORS)

    img = load_background(bg_path, canvas_size).copy()  # copy: caller
                                     # draws on this, cached original must
                                     # stay untouched
    draw = ImageDraw.Draw(img)

    cpu, mem, cpu_temp, gpu_load, gpu_temp, gpu_vram_used, gpu_vram_total, gpu_power = (
        get_system_stats()
    )
    music = get_music_info() if sensors.get("music", True) else {}

    canvas_w, canvas_h = canvas_size
    render_fn = _render_horizontal if orientation == "horizontal" else _render_vertical
    widgets = _Widgets(img, draw, get_positions(config, orientation))
    render_fn(img, draw, canvas_w, canvas_h, sensors, cpu, mem, cpu_temp,
              gpu_load, gpu_temp, gpu_vram_used, gpu_power,
              fps, fps_low1, frametime, colors, music,
              get_font_sizes(config, orientation), widgets)
    ox, oy = margins["left"], margins["top"]
    if boxes is not None:
        # reported in full-canvas coordinates, which is what the GUI maps
        # its preview clicks into
        boxes.clear()
        boxes.update({n: (x0 + ox, y0 + oy, x1 + ox, y1 + oy)
                      for n, (x0, y0, x1, y1) in widgets.boxes().items()})

    if canvas_size != full_size:
        framed = Image.new("RGB", full_size, (0, 0, 0))
        framed.paste(img, (ox, oy))
        img = framed
    return img


# Landscape logical canvas -> portrait physical buffer. Flip the sign here
# if the panel ends up mounted the other way around in practice - there's
# no way to know which without the physical hardware in hand.
HORIZONTAL_ROTATE_DEGREES = -90


def render_stats_image(config=None):
    """Renders one frame as JPEG bytes, in the physical panel's fixed
    462x1920 buffer size regardless of the logical orientation chosen in
    settings - "horizontal" renders its own wide layout first (see
    render_stats_pil) and gets rotated into the tall physical buffer here.
    That rotation is separate from, and applied before, the unconditional
    180-degree one below, which is a fixed hardware/protocol quirk (see
    risemode_driver.py's protocol notes) unrelated to the chosen
    orientation."""
    if config is None:
        config = get_config()
    img = render_stats_pil(config)
    if config.get("orientation", "vertical") == "horizontal":
        img = img.rotate(HORIZONTAL_ROTATE_DEGREES, expand=True)
    # "invert" is an extra 180 degrees for a panel mounted the other way
    # up - which lands exactly on the fixed 180 below cancelling out, so
    # just skip it rather than rotating twice. Only the physical buffer
    # changes; render_stats_pil() (and so the GUI's preview) stays upright.
    if not config.get("invert"):
        img = img.rotate(180)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()
