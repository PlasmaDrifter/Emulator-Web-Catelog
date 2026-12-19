#!/usr/bin/env python3
"""
romcat - a tiny self-hosted ROM catalog that launches games in your real,
native emulators (not in-browser emulation). Runs on the same machine as
your emulators; browser is just the remote control.
"""
import copy
import io
import logging
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
import xml.etree.ElementTree as StdET
import zipfile
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

import defusedxml.ElementTree as ET
import requests
import ujson as json  # <-- This tells Python to use the ultra-fast parser everywhere
import yaml
from defusedxml import DefusedXmlException
from flask import Flask, g, jsonify, render_template, request, send_from_directory
from PIL import Image
from werkzeug.security import safe_join
from werkzeug.utils import secure_filename

# Preserve canonical SVG/XLink namespace prefixes when re-serializing sanitized SVGs
StdET.register_namespace("", "http://www.w3.org/2000/svg")
StdET.register_namespace("xlink", "http://www.w3.org/1999/xlink")
# Cap decoded image size to mitigate decompression bombs on cover/icon uploads
Image.MAX_IMAGE_PIXELS = 25_000_000

__version__ = "0.8.5"

MAX_LOG_ENTRIES = 250
LOG_BUFFER = deque(maxlen=MAX_LOG_ENTRIES)


class RingBufferLogHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
            LOG_BUFFER.append(msg)
        except Exception:
            self.handleError(record)


log_formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', datefmt='%b %d %H:%M:%S')
log_handler = RingBufferLogHandler()
log_handler.setFormatter(log_formatter)
log_handler.setLevel(logging.INFO)

logging.getLogger().addHandler(log_handler)
logging.getLogger().setLevel(logging.INFO)
logging.getLogger("werkzeug").addHandler(log_handler)

if getattr(sys, "frozen", False):
    BUNDLE_DIR = Path(sys._MEIPASS)
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BUNDLE_DIR = Path(__file__).resolve().parent
    BASE_DIR = BUNDLE_DIR

CONFIG_PATH = BASE_DIR / "config.yaml"
CONFIG_EXAMPLE_PATH = BUNDLE_DIR / "config.example.yaml"
COVERS_DIR = BASE_DIR / "covers" if getattr(sys, "frozen", False) else BASE_DIR / "static" / "covers"
FAVORITES_PATH = BASE_DIR / "favorites.json"
HIDDEN_PATH = BASE_DIR / "hidden.json"
LIBRARY_CACHE_PATH = BASE_DIR / "library.json"
SETTINGS_PATH = BASE_DIR / "settings.json"
STATS_PATH = BASE_DIR / "stats.json"
STATS_LOCK = threading.RLock()
SETTINGS_LOCK = threading.RLock()
CONFIG_LOCK = threading.RLock()
LIBRARY_LOCK = threading.RLock()
FAVORITES_LOCK = threading.RLock()
HIDDEN_LOCK = threading.RLock()
ICON_CACHE_LOCK = threading.RLock()
ACTIVE_SESSIONS = {}
ACTIVE_SESSIONS_LOCK = threading.RLock()
LAUNCH_LOCK = threading.Lock()
RECENT_LAUNCHES = {}
IN_FLIGHT_LAUNCHES = set()
LAUNCH_DEBOUNCE_SECONDS = 3.0
UPDATE_LOCK = threading.RLock()
_batch_cover_lock = threading.Lock()
UPDATE_CACHE_PATH = BASE_DIR / "update_cache.json"
UPDATE_CHECK_INTERVAL_SECONDS = 3600  # 1 hour
_journal_clear_since = None
COVERS_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_SETTINGS = {
    "title": "ROMcat",
    "icon": "/static/favicon.png",
    "theme": {
        "bg_body": "#14161a",
        "bg_header": "#1c1f26",
        "bg_tabs": "#181b21",
        "bg_card": "#22262e",
        "accent_color": "#3a7bd5",
        "tab_active_text": "#ffffff",
        "favorite_color": "#ff00ff",
        "favorite_star_color": "#ffd700",
        "text_primary": "#e8e8e8",
        "text_muted": "#9aa4b2",
        "border_color": "#2a2e37",
        "border_input": "#3a3f4b",
        "btn_hover_bg": "#343a46",
        "playing_color": "#10b981",
        "badge_update_color": "#ef4444",
        "hide_btn_color": "#ff3333",
        "unhide_btn_color": "#4ade80"
    },
    "custom_themes": {},
    "tab_icons": {},
    "visibility": {
        "show_search": True,
        "show_counts": True,
        "show_all_tab": True,
        "show_favorites_tab": True,
        "show_hidden_tab": False,
        "show_card_hide_buttons": False,
        "show_tab_icons": False,
        "show_favorite_stars": True,
        "show_github_link": True,
        "show_update_notification": False,
        "show_card_play_stats": True,
        "show_stats_button": True,
        "show_sort_control": True,
        "match_webpage_monitor": True
    }
}

template_dir = (BASE_DIR / "templates") if (BASE_DIR / "templates").is_dir() else (BUNDLE_DIR / "templates")
static_dir = (BASE_DIR / "static") if (BASE_DIR / "static").is_dir() else (BUNDLE_DIR / "static")

app = Flask(
    __name__,
    template_folder=str(template_dir),
    static_folder=str(static_dir)
)
app.json.sort_keys = False
# Enforce conservative request and multipart upload limits
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024
app.config["MAX_FORM_MEMORY_SIZE"] = 1024 * 1024
app.config["MAX_FORM_PARTS"] = 64


def _compute_style_version() -> str:
    css_path = Path(static_dir) / "css" / "style.css"
    try:
        return f"{__version__}-{css_path.stat().st_mtime_ns}"
    except OSError:
        return __version__


STYLE_VERSION = _compute_style_version()


@app.context_processor
def inject_asset_versions():
    return {"style_version": STYLE_VERSION}


# Global memory cache for library metadata
_library_cache = None

_HEX_COLOR_RE = re.compile(r"^#(?:[0-9A-Fa-f]{3}|[0-9A-Fa-f]{6})$")
_SAFE_FONT_FAMILY_RE = re.compile(r"^[A-Za-z0-9 ,\-_\"']{0,60}$")
_SAFE_FONT_SIZE_RE = re.compile(r"^\d{1,3}px$")
_SAFE_TAG_RE = re.compile(r"^v?\d+\.\d+\.\d+(?:[-+][A-Za-z0-9._-]+)?$")
_SVG_UNSAFE_TAGS = {
    "script", "foreignobject", "iframe", "object", "embed",
    "audio", "video", "animate", "animatetransform", "animatemotion", "set",
}
_SVG_CTRL_WS_RE = re.compile(r"[\s\x00-\x1f]+")


def _atomic_write_bytes(target_path: Path, content: bytes):
    """Write bytes atomically via a same-directory temporary file and os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(target_path.parent),
            prefix=f".{target_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = Path(f.name)
            f.write(content)
            f.flush()
        os.replace(str(tmp_path), str(target_path))
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _atomic_write_text(target_path: Path, content: str):
    """Write text atomically via a same-directory temporary file and os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target_path.parent),
            prefix=f".{target_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = Path(f.name)
            f.write(content)
            f.flush()
        os.replace(str(tmp_path), str(target_path))
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass
        raise


def _normalize_hex_color(value) -> str | None:
    """Validate and normalize #RGB or #RRGGBB hex colors to prevent CSS injection."""
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not _HEX_COLOR_RE.match(s):
        return None
    if len(s) == 4:
        return ("#" + "".join(ch * 2 for ch in s[1:])).upper()
    return s.lower()


def _sanitize_theme_dict(raw_theme: dict, fallback_theme: dict | None = None) -> dict:
    """Validate theme keys/values against strict hex colors and safe font constraints."""
    clean = dict(fallback_theme) if fallback_theme else {}
    if not isinstance(raw_theme, dict):
        return clean
    for k, v in raw_theme.items():
        if not isinstance(k, str) or not re.match(r"^[a-z0-9_]{1,30}$", k):
            continue
        if not isinstance(v, str):
            continue
        s = v.strip()
        if k in ("font_family", "custom_font_family"):
            if _SAFE_FONT_FAMILY_RE.match(s):
                clean[k] = s
        elif k == "font_size":
            if _SAFE_FONT_SIZE_RE.match(s):
                clean[k] = s
        else:
            norm = _normalize_hex_color(s)
            if norm:
                clean[k] = norm
    return clean


def _sanitize_icon_url(url) -> str | None:
    """Allow safe local /static/... paths or https:// URLs; reject scriptable schemes."""
    if not isinstance(url, str):
        return None
    s = url.strip()
    if not s or len(s) > 500:
        return None
    if any(ch in s for ch in ('"', "'", "<", ">", "\\", "\n", "\r", "\0")):
        return None
    unquoted = urllib.parse.unquote(s)
    if any(ch in unquoted for ch in ('"', "'", "<", ">", "\\", "\n", "\r", "\0")):
        return None
    if s.startswith("/static/"):
        if ".." in s.split("/") or ".." in unquoted.split("/"):
            return None
        return s
    parsed = urllib.parse.urlparse(s)
    if parsed.scheme == "https" and parsed.netloc:
        return s
    return None


def _sanitize_svg_bytes(raw_bytes: bytes) -> bytes | None:
    """Strip active script/event/external-object elements from uploaded SVGs."""
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if re.search(r"<!\s*(DOCTYPE|ENTITY)\b", text, flags=re.IGNORECASE):
        return None
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, DefusedXmlException):
        return None
    root_local = root.tag.rsplit("}", 1)[-1].lower()
    if root_local != "svg":
        return None

    def _clean_elem(elem):
        for child in list(elem):
            local = child.tag.rsplit("}", 1)[-1].lower()
            if local in _SVG_UNSAFE_TAGS:
                elem.remove(child)
            else:
                _clean_elem(child)
        for attr in list(elem.attrib.keys()):
            attr_local = attr.rsplit("}", 1)[-1].lower()
            val_norm = _SVG_CTRL_WS_RE.sub("", elem.attrib.get(attr, "")).lower()
            if attr_local.startswith("on"):
                del elem.attrib[attr]
            elif attr_local in ("href", "src") and val_norm.startswith(("javascript:", "vbscript:", "data:")):
                del elem.attrib[attr]

    _clean_elem(root)
    return ET.tostring(root, encoding="utf-8", xml_declaration=False)


def _get_json_dict() -> tuple[dict | None, tuple | None]:
    """Parse request JSON as a dict, rejecting non-JSON or non-object payloads."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None, (jsonify({"ok": False, "error": "Invalid JSON object payload"}), 400)
    return data, None


def _is_valid_release_tag(tag: str) -> bool:
    return isinstance(tag, str) and bool(_SAFE_TAG_RE.match(tag.strip()))


def _validate_steamgriddb_url(image_url: str) -> str | None:
    """Ensure image URL strictly points to an allowed SteamGridDB HTTPS host and clean path."""
    if not isinstance(image_url, str) or not image_url.strip():
        return None
    parsed_url = urllib.parse.urlparse(image_url.strip())
    if parsed_url.scheme not in ("http", "https"):
        return None
    hostname = (parsed_url.hostname or "").lower()
    if hostname == "cdn2.steamgriddb.com":
        base_host = "cdn2.steamgriddb.com"
    elif hostname == "images.steamgriddb.com":
        base_host = "images.steamgriddb.com"
    elif hostname in ("steamgriddb.com", "www.steamgriddb.com"):
        base_host = "www.steamgriddb.com"
    else:
        return None
    path = parsed_url.path
    if not re.match(r"^/[a-zA-Z0-9_\-\./]+$", path) or ".." in path:
        return None
    safe_url = f"https://{base_host}{path}"
    if parsed_url.query and re.match(r"^[a-zA-Z0-9_=&-]+$", parsed_url.query):
        safe_url = f"{safe_url}?{parsed_url.query}"
    return safe_url


def _is_same_host_origin(header_url: str, expected_host: str) -> bool:
    """Validate Origin/Referer netloc matches request host (treating localhost/127.0.0.1 as loopback equivalents)."""
    try:
        parsed = urllib.parse.urlparse(header_url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    req_host = expected_host.lower()
    hdr_host = parsed.netloc.lower()
    if hdr_host == req_host:
        return True
    loopback_aliases = {"127.0.0.1", "localhost", "[::1]"}
    req_name, _, req_port = req_host.rpartition(":") if ":" in req_host and not req_host.endswith("]") else (req_host, "", "")
    hdr_name, _, hdr_port = hdr_host.rpartition(":") if ":" in hdr_host and not hdr_host.endswith("]") else (hdr_host, "", "")
    return req_name in loopback_aliases and hdr_name in loopback_aliases and req_port == hdr_port


@app.before_request
def security_before_request():
    g.csp_nonce = secrets.token_urlsafe(16)
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        sec_fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            return jsonify({"ok": False, "error": "Cross-origin request blocked"}), 403
        origin = request.headers.get("Origin")
        if origin:
            if not _is_same_host_origin(origin, request.host):
                return jsonify({"ok": False, "error": "Invalid request origin"}), 403
        else:
            referer = request.headers.get("Referer")
            if referer and not _is_same_host_origin(referer, request.host):
                return jsonify({"ok": False, "error": "Invalid request referer"}), 403


def get_contrast_color(hex_color: str) -> str:
    if not hex_color:
        return "#ffffff"
    clean = hex_color.lstrip("#")
    if len(clean) == 3:
        clean = "".join(c + c for c in clean)
    if len(clean) != 6:
        return "#ffffff"
    try:
        r, g, b = int(clean[0:2], 16), int(clean[2:4], 16), int(clean[4:6], 16)
        yiq = (r * 299 + g * 587 + b * 114) / 1000
        return "#000000" if yiq >= 140 else "#ffffff"
    except Exception:
        return "#ffffff"


_settings_cache = None
_settings_mtime_ns = 0


def _build_default_settings() -> dict:
    settings = {
        "title": DEFAULT_SETTINGS["title"],
        "icon": DEFAULT_SETTINGS["icon"],
        "theme": dict(DEFAULT_SETTINGS["theme"]),
        "custom_themes": copy.deepcopy(DEFAULT_SETTINGS["custom_themes"]),
        "tab_icons": dict(DEFAULT_SETTINGS["tab_icons"]),
        "visibility": dict(DEFAULT_SETTINGS["visibility"]),
    }
    settings["theme"]["accent_contrast"] = get_contrast_color(settings["theme"].get("accent_color", "#88c0d0"))
    return settings


def load_settings() -> dict:
    global _settings_cache, _settings_mtime_ns
    with SETTINGS_LOCK:
        if not SETTINGS_PATH.exists():
            return _build_default_settings()
        try:
            current_mtime_ns = SETTINGS_PATH.stat().st_mtime_ns
            if _settings_cache is not None and current_mtime_ns == _settings_mtime_ns:
                return copy.deepcopy(_settings_cache)
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            settings = _build_default_settings()
            if isinstance(data, dict):
                if data.get("title"):
                    settings["title"] = str(data["title"])
                safe_icon = _sanitize_icon_url(data.get("icon"))
                if safe_icon:
                    settings["icon"] = safe_icon
                if isinstance(data.get("theme"), dict):
                    settings["theme"] = _sanitize_theme_dict(data["theme"], settings["theme"])
                if isinstance(data.get("custom_themes"), dict):
                    sanitized_custom = {}
                    for tname, tvals in data["custom_themes"].items():
                        if isinstance(tname, str) and isinstance(tvals, dict):
                            sanitized_custom[tname[:40]] = _sanitize_theme_dict(tvals)
                    settings["custom_themes"] = sanitized_custom
                if isinstance(data.get("tab_icons"), dict):
                    clean_tab_icons = {}
                    for tid, tsrc in data["tab_icons"].items():
                        safe_tsrc = _sanitize_icon_url(tsrc)
                        if isinstance(tid, str) and safe_tsrc:
                            clean_tab_icons[tid] = safe_tsrc
                    settings["tab_icons"] = clean_tab_icons
                if isinstance(data.get("visibility"), dict):
                    for vk, vv in data["visibility"].items():
                        if isinstance(vk, str):
                            settings["visibility"][vk] = bool(vv)
            settings["theme"]["accent_contrast"] = get_contrast_color(settings["theme"].get("accent_color", "#88c0d0"))
            _settings_cache = settings
            _settings_mtime_ns = current_mtime_ns
            return copy.deepcopy(settings)
        except Exception:
            return _build_default_settings()


def save_settings(settings: dict):
    global _settings_cache, _settings_mtime_ns
    with SETTINGS_LOCK:
        snapshot = copy.deepcopy(settings)
        _atomic_write_text(SETTINGS_PATH, json.dumps(snapshot, indent=2))
        _settings_cache = snapshot
        try:
            _settings_mtime_ns = SETTINGS_PATH.stat().st_mtime_ns
        except OSError:
            pass


def load_favorites() -> set:
    with FAVORITES_LOCK:
        if not FAVORITES_PATH.exists():
            return set()
        try:
            return set(json.loads(FAVORITES_PATH.read_text(encoding="utf-8")))
        except Exception:
            return set()


def save_favorites(favorites: set):
    with FAVORITES_LOCK:
        _atomic_write_text(FAVORITES_PATH, json.dumps(sorted(favorites), indent=2))


def load_hidden() -> set:
    with HIDDEN_LOCK:
        if not HIDDEN_PATH.exists():
            return set()
        try:
            return set(json.loads(HIDDEN_PATH.read_text(encoding="utf-8")))
        except Exception:
            return set()


def save_hidden(hidden: set):
    with HIDDEN_LOCK:
        _atomic_write_text(HIDDEN_PATH, json.dumps(sorted(hidden), indent=2))


def format_duration(seconds: int) -> str:
    """Format seconds into minutes/hours, rounding up to the nearest minute (no seconds displayed)."""
    if not seconds or seconds <= 0:
        return "0m"
    total_minutes = (int(seconds) + 59) // 60
    if total_minutes < 60:
        return f"{total_minutes}m"
    hours = total_minutes // 60
    rem_minutes = total_minutes % 60
    if rem_minutes == 0:
        return f"{hours}h"
    return f"{hours}h {rem_minutes}m"


_stats_cache = None
_stats_mtime_ns = 0


def _empty_stats() -> dict:
    return {
        "version": 1,
        "summary": {
            "total_play_time_seconds": 0,
            "total_sessions": 0,
            "last_played": 0,
        },
        "systems": {},
        "games": {},
        "recent_sessions": [],
        "daily_activity": {},
    }


def load_stats() -> dict:
    """Load play statistics from stats.json with mtime-based caching."""
    global _stats_cache, _stats_mtime_ns
    with STATS_LOCK:
        if STATS_PATH.exists():
            try:
                current_mtime_ns = STATS_PATH.stat().st_mtime_ns
                if _stats_cache is not None and current_mtime_ns == _stats_mtime_ns:
                    return copy.deepcopy(_stats_cache)
                loaded = json.loads(STATS_PATH.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    _stats_cache = loaded
                    _stats_mtime_ns = current_mtime_ns
                    return copy.deepcopy(loaded)
            except Exception as e:
                logging.error(f"Error reading stats.json: {e}")
        return _empty_stats()


def save_stats(stats_data: dict):
    """Atomically save play statistics to disk under STATS_LOCK."""
    global _stats_cache, _stats_mtime_ns
    with STATS_LOCK:
        try:
            snapshot = copy.deepcopy(stats_data)
            _atomic_write_text(STATS_PATH, json.dumps(snapshot, indent=2))
            _stats_cache = snapshot
            try:
                _stats_mtime_ns = STATS_PATH.stat().st_mtime_ns
            except OSError:
                pass
        except Exception as e:
            logging.error(f"Error saving stats.json: {e}")


def record_play_session(system: str, filename: str, title: str, start_time: int, duration_seconds: int):
    """Record a completed play session to stats.json."""
    with STATS_LOCK:
        stats = load_stats()
        summary = stats.setdefault("summary", {
            "total_play_time_seconds": 0,
            "total_sessions": 0,
            "last_played": 0
        })
        summary["total_play_time_seconds"] = summary.get("total_play_time_seconds", 0) + duration_seconds
        summary["total_sessions"] = summary.get("total_sessions", 0) + 1
        summary["last_played"] = int(start_time + duration_seconds)

        systems = stats.setdefault("systems", {})
        sys_stat = systems.setdefault(system, {
            "play_count": 0,
            "play_time_seconds": 0
        })
        sys_stat["play_count"] = sys_stat.get("play_count", 0) + 1
        sys_stat["play_time_seconds"] = sys_stat.get("play_time_seconds", 0) + duration_seconds

        # Daily activity tracking
        date_key = time.strftime("%Y-%m-%d", time.localtime(start_time))
        daily = stats.setdefault("daily_activity", {})
        day_stat = daily.setdefault(date_key, {
            "play_time_seconds": 0,
            "play_count": 0,
            "systems": {}
        })
        day_stat["play_time_seconds"] = day_stat.get("play_time_seconds", 0) + duration_seconds
        day_stat["play_count"] = day_stat.get("play_count", 0) + 1
        day_systems = day_stat.setdefault("systems", {})
        day_systems[system] = day_systems.get(system, 0) + duration_seconds

        games = stats.setdefault("games", {})
        game_key = f"{system}:{filename}"
        game_stat = games.setdefault(game_key, {
            "title": title,
            "system": system,
            "filename": filename,
            "play_count": 0,
            "play_time_seconds": 0,
            "first_played": start_time,
            "last_played": 0
        })
        game_stat["title"] = title
        game_stat["system"] = system
        game_stat["filename"] = filename
        game_stat["play_count"] = game_stat.get("play_count", 0) + 1
        game_stat["play_time_seconds"] = game_stat.get("play_time_seconds", 0) + duration_seconds
        game_stat["longest_session_seconds"] = max(game_stat.get("longest_session_seconds", 0), duration_seconds)
        game_stat["last_played"] = int(start_time + duration_seconds)
        if not game_stat.get("first_played"):
            game_stat["first_played"] = start_time

        # Game-level daily activity tracking for 14-day sparklines
        g_daily = game_stat.setdefault("daily", {})
        g_daily[date_key] = g_daily.get(date_key, 0) + duration_seconds

        recent = stats.setdefault("recent_sessions", [])
        recent.insert(0, {
            "game_key": game_key,
            "system": system,
            "filename": filename,
            "title": title,
            "started_at": start_time,
            "duration_seconds": duration_seconds
        })
        if len(recent) > 50:
            stats["recent_sessions"] = recent[:50]

        save_stats(stats)


def _monitor_play_session(session_id: str, proc, system: str, filename: str, title: str, start_time: float):
    """Wait for emulator process termination in background thread, enforcing 30-second minimum."""
    try:
        if proc:
            proc.wait()
    except Exception as e:
        logging.warning(f"Error tracking emulator session process: {e}")

    end_time = time.time()
    elapsed_seconds = int(end_time - start_time)
    with ACTIVE_SESSIONS_LOCK:
        ACTIVE_SESSIONS.pop(session_id, None)

    if elapsed_seconds < 30:
        logging.info(f"Play session for [{system}] '{title}' lasted {elapsed_seconds}s (< 30s threshold). Not counted.")
        return

    logging.info(f"Play session ended for [{system}] '{title}': {elapsed_seconds}s. Recording statistics.")
    record_play_session(system, filename, title, int(start_time), elapsed_seconds)



def _escape_yaml_single_quoted(val: str) -> str:
    return "'" + val.replace("'", "''") + "'"


def resilient_yaml_load(raw_text: str):
    """Safely parse YAML with fallback handling for unescaped Windows backslashes."""
    if not isinstance(raw_text, str) or not raw_text:
        return {}
    try:
        return yaml.safe_load(raw_text) or {}
    except Exception:
        # Handle unescaped backslashes in Windows paths (e.g. "C:\Users\...")
        try:
            fixed = re.sub(
                r'"([A-Za-z]:\\[^"]+)"',
                lambda m: _escape_yaml_single_quoted(m.group(1).replace("\\\\", "\\")),
                raw_text
            )
            return yaml.safe_load(fixed) or {}
        except Exception:
            try:
                fixed = raw_text.replace("\\", "/")
                return yaml.safe_load(fixed) or {}
            except Exception:
                return {}


_config_cache = None
_config_mtime_ns = 0


def load_config() -> dict:
    global _config_cache, _config_mtime_ns
    with CONFIG_LOCK:
        if not CONFIG_PATH.exists():
            if CONFIG_EXAMPLE_PATH.exists():
                shutil.copy(CONFIG_EXAMPLE_PATH, CONFIG_PATH)
            else:
                return {"systems": {}, "steamgriddb": {"api_key": ""}}
        try:
            current_mtime_ns = CONFIG_PATH.stat().st_mtime_ns
            if _config_cache is not None and current_mtime_ns == _config_mtime_ns:
                return _config_cache
            raw_text = CONFIG_PATH.read_text(encoding="utf-8")
            parsed = resilient_yaml_load(raw_text)
            if isinstance(parsed, dict) and isinstance(parsed.get("systems"), dict):
                _config_cache = parsed
                _config_mtime_ns = current_mtime_ns
                return parsed
            return {"systems": {}, "steamgriddb": {"api_key": ""}}
        except Exception as e:
            logging.error(f"Error loading config.yaml: {e}")
            return _config_cache if _config_cache is not None else {"systems": {}, "steamgriddb": {"api_key": ""}}


def remove_brackets_and_parentheses(text: str) -> str:
    """Linear character parser to remove parenthesized and bracketed tags without regex backtracking."""
    result = []
    depth_paren = 0
    depth_bracket = 0
    for ch in text:
        if ch == "(":
            depth_paren += 1
        elif ch == ")" and depth_paren > 0:
            depth_paren -= 1
        elif ch == "[":
            depth_bracket += 1
        elif ch == "]" and depth_bracket > 0:
            depth_bracket -= 1
        elif depth_paren == 0 and depth_bracket == 0:
            result.append(ch)
    return "".join(result)


def clean_title(filename: str) -> str:
    """Strip extension and common ROM tags like (USA), (Rev 1), [!] etc.,
    and normalize underscores/dashes into spaces for better search matches."""
    name = Path(filename).stem
    if name.lower().endswith(".nkit"):
        name = name[:-5]
    name = remove_brackets_and_parentheses(name)
    name = name.replace("_", " ").replace("-", " ")
    return " ".join(name.split())


def get_sort_title(title: str) -> str:
    """Helper to get a lowercase title string ignoring any leading 'The ' for sorting."""
    t = title.strip().lower()
    if t.startswith("the "):
        return t[4:]
    return t


def safe_key(system: str, filename: str) -> str:
    """Filesystem-safe cache key for a rom's cover image."""
    stem = Path(filename).stem
    key = f"{system}_{stem}"
    clean_k = re.sub(r"[^a-zA-Z0-9_\-]", "_", key)
    safe = secure_filename(clean_k.strip("_"))
    return safe or clean_k or "cover"


def compress_and_save_image(img_bytes: bytes, out_path: str) -> bool:
    """Resizes and compresses images to a standard grid size, writing atomically."""
    out_p = Path(out_path)
    tmp_path = None
    try:
        with Image.open(io.BytesIO(img_bytes)) as raw_img:
            if raw_img.mode in ("RGBA", "LA", "PA"):
                rgba = raw_img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (20, 22, 26))
                bg.paste(rgba, mask=rgba.split()[-1])
                img = bg
            elif raw_img.mode != "RGB":
                img = raw_img.convert("RGB")
            else:
                img = raw_img.copy()
        img = img.resize((300, 400), Image.Resampling.LANCZOS)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(out_p.parent),
            prefix=f".{out_p.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = Path(f.name)
            img.save(f, "JPEG", quality=80, optimize=True)
            f.flush()
        os.replace(str(tmp_path), str(out_p))
        return True
    except Exception as e:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        logging.error(f"Compression error: {e}")
        return False


def scan_library():
    """Walk configured folders and build the game list, grouped by system."""
    config = load_config()
    favorites = load_favorites()
    hidden = load_hidden()
    library = {}

    COVERS_DIR.mkdir(parents=True, exist_ok=True)
    existing_covers = {p.name for p in COVERS_DIR.iterdir() if p.is_file()}

    systems_map = config.get("systems", {})
    if not isinstance(systems_map, dict):
        return library

    for sys_id, sys_cfg in systems_map.items():
        if not isinstance(sys_cfg, dict):
            continue
        folders_cfg = sys_cfg.get("folder", [])
        if isinstance(folders_cfg, str):
            folders = [folders_cfg]
        elif isinstance(folders_cfg, (list, tuple)):
            folders = [f for f in folders_cfg if isinstance(f, str)]
        else:
            folders = []
        raw_exts = sys_cfg.get("extensions", [])
        if isinstance(raw_exts, (list, tuple, set)):
            exts_set = {
                (e.lower() if e.startswith(".") else f".{e.lower()}")
                for e in raw_exts
                if isinstance(e, str) and e.strip()
            }
        else:
            exts_set = set()
        if not exts_set:
            library[sys_id] = {"name": sys_cfg.get("name") or sys_id, "games": []}
            continue
        games = []
        seen_paths = set()

        for folder_str in folders:
            cleaned_str = str(folder_str).strip().strip('"').strip("'")
            if not cleaned_str or "\0" in cleaned_str:
                continue
            expanded = os.path.expanduser(os.path.expandvars(cleaned_str))
            folder_real = os.path.realpath(os.path.abspath(expanded))
            if not os.path.isdir(folder_real):
                continue

            # Case-insensitive filesystem walk
            for root, _dirs, files in os.walk(folder_real):
                for file in files:
                    ext = Path(file).suffix.lower()
                    if ext not in exts_set:
                        continue
                    entry = Path(root) / file
                    try:
                        resolved_entry = entry.resolve()
                        resolved_path = str(resolved_entry)
                    except OSError:
                        resolved_entry = entry
                        resolved_path = str(entry)
                    if resolved_path in seen_paths:
                        continue
                    seen_paths.add(resolved_path)

                    try:
                        relative = resolved_entry.relative_to(folder_real)
                        parts = relative.parts
                        is_wiiu = sys_id.lower() == "wiiu"
                        stem_lower = entry.stem.lower().removesuffix(".nkit")
                        is_generic_name = stem_lower in ("game", "boot", "main")
                        display_name = parts[0] if len(parts) > 1 and (is_wiiu or is_generic_name) else entry.name
                    except Exception:
                        display_name = entry.name

                    key = safe_key(sys_id, display_name)

                    cover_path = None
                    candidates = [key]
                    legacy_k = re.sub(r"[^a-zA-Z0-9_\-]", "_", f"{sys_id}_{Path(display_name).stem}")
                    if legacy_k not in candidates:
                        candidates.append(legacy_k)

                    for cand in candidates:
                        for ext_type in (".jpg", ".jpeg", ".png"):
                            if f"{cand}{ext_type}" in existing_covers:
                                cover_path = f"/static/covers/{cand}{ext_type}"
                                break
                        if cover_path:
                            break

                    fav_key = f"{sys_id}:{display_name}"
                    games.append({
                        "title": clean_title(display_name),
                        "filename": display_name,
                        "path": str(entry),
                        "cover": cover_path,
                        "key": key,
                        "favorite": fav_key in favorites,
                        "hidden": fav_key in hidden,
                    })
        games.sort(key=lambda g: (not g["favorite"], get_sort_title(g["title"])))
        library[sys_id] = {
            "name": sys_cfg.get("name") or sys_id,
            "games": games,
        }
    return library


_game_lookup_cache = None


def get_game_lookup() -> dict:
    """Fast in-memory index mapping '{system}:{filename}' to game metadata dict."""
    global _game_lookup_cache
    with LIBRARY_LOCK:
        if _game_lookup_cache is not None:
            return _game_lookup_cache
        library = load_cached_library()
        lookup = {}
        for sys_id, sys_data in library.items():
            for g_item in sys_data.get("games", []):
                fn = g_item.get("filename")
                if fn:
                    lookup[f"{sys_id}:{fn}"] = g_item
        _game_lookup_cache = lookup
        return lookup


def load_cached_library():
    """Load the pre-scanned library from disk if it exists."""
    global _library_cache
    with LIBRARY_LOCK:
        if _library_cache is not None:
            return _library_cache

        if LIBRARY_CACHE_PATH.exists():
            try:
                _library_cache = json.loads(LIBRARY_CACHE_PATH.read_text(encoding="utf-8"))
                return _library_cache
            except Exception as e:
                logging.error(f"Error reading library cache file: {e}")

        # Automated fall-back on first-ever run if JSON doesn't exist
        return save_library_cache(scan_library())


def save_library_cache(library_data):
    """Save the library metadata to disk to avoid future scans."""
    global _library_cache, _game_lookup_cache
    with LIBRARY_LOCK:
        _library_cache = library_data
        _game_lookup_cache = None
        try:
            _atomic_write_text(LIBRARY_CACHE_PATH, json.dumps(library_data, indent=2))
        except Exception as e:
            logging.error(f"Error writing library cache file: {e}")
        return _library_cache


@app.template_filter("format_duration")
def jinja_format_duration(seconds):
    try:
        return format_duration(int(seconds or 0))
    except Exception:
        return "0m"


@app.route("/")
def index():
    library = load_cached_library()
    settings = load_settings()
    stats = load_stats()
    return render_template("index.html", library=library, settings=settings, stats=stats, version=__version__)


@app.route("/stats")
def stats_page():
    settings = load_settings()
    stats = load_stats()
    config = load_config()
    return render_template("stats.html", settings=settings, stats=stats, config=config, version=__version__)




@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    if request.method == "POST":
        data, err_resp = _get_json_dict()
        if err_resp:
            return err_resp
        with SETTINGS_LOCK:
            settings = load_settings()
            if "title" in data and data["title"] is not None:
                settings["title"] = str(data["title"]).replace("\r", " ").replace("\n", " ").strip()[:80] or DEFAULT_SETTINGS["title"]
            if "icon" in data and data["icon"] is not None:
                safe_icon = _sanitize_icon_url(data["icon"])
                if safe_icon:
                    settings["icon"] = safe_icon
                elif str(data["icon"]).strip() == "":
                    settings["icon"] = DEFAULT_SETTINGS["icon"]
                else:
                    return jsonify({"ok": False, "error": "Invalid icon URL"}), 400
            if "theme" in data and isinstance(data["theme"], dict):
                settings["theme"] = _sanitize_theme_dict(data["theme"], settings["theme"])
                settings["theme"]["accent_contrast"] = get_contrast_color(settings["theme"].get("accent_color", "#88c0d0"))
            if "custom_themes" in data and isinstance(data["custom_themes"], dict):
                sanitized_custom = {}
                for tname, tvals in data["custom_themes"].items():
                    if isinstance(tname, str) and tname.strip() and isinstance(tvals, dict):
                        sanitized_custom[tname.strip()[:40]] = _sanitize_theme_dict(tvals)
                settings["custom_themes"] = sanitized_custom
            if "tab_icons" in data and isinstance(data["tab_icons"], dict):
                clean_tab_icons = {}
                for tid, tsrc in data["tab_icons"].items():
                    safe_tsrc = _sanitize_icon_url(tsrc)
                    if isinstance(tid, str) and safe_tsrc:
                        clean_tab_icons[tid] = safe_tsrc
                settings["tab_icons"] = clean_tab_icons
            if "visibility" in data and isinstance(data["visibility"], dict):
                for vk, vv in data["visibility"].items():
                    if isinstance(vk, str):
                        settings["visibility"][vk] = bool(vv)
            save_settings(settings)
        return jsonify({"ok": True, "settings": settings})
    return jsonify(load_settings())


@app.route("/api/theme/save", methods=["POST"])
def api_save_theme():
    data, err_resp = _get_json_dict()
    if err_resp:
        return err_resp
    name = str(data.get("name") or "").strip()
    theme_colors = data.get("theme")
    if not name:
        return jsonify({"ok": False, "error": "Theme name is required"}), 400
    if len(name) > 40:
        name = name[:40]
    if not isinstance(theme_colors, dict):
        return jsonify({"ok": False, "error": "Invalid theme color data"}), 400

    clean_theme = _sanitize_theme_dict(theme_colors)
    if not clean_theme:
        return jsonify({"ok": False, "error": "No valid theme color values provided"}), 400

    with SETTINGS_LOCK:
        settings = load_settings()
        if "custom_themes" not in settings or not isinstance(settings["custom_themes"], dict):
            settings["custom_themes"] = {}
        settings["custom_themes"][name] = clean_theme
        save_settings(settings)
    return jsonify({"ok": True, "name": name, "custom_themes": settings["custom_themes"]})


@app.route("/api/theme/delete", methods=["POST"])
def api_delete_theme():
    data, err_resp = _get_json_dict()
    if err_resp:
        return err_resp
    name = str(data.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "Theme name is required"}), 400

    with SETTINGS_LOCK:
        settings = load_settings()
        if "custom_themes" in settings and isinstance(settings["custom_themes"], dict):
            if name in settings["custom_themes"]:
                del settings["custom_themes"][name]
                save_settings(settings)
                return jsonify({"ok": True, "custom_themes": settings["custom_themes"]})
    return jsonify({"ok": False, "error": "Theme not found"}), 404


CONSOLE_DISPLAY_NAMES = {
    "nes": "NES",
    "snes": "SNES",
    "n64": "Nintendo 64",
    "gamecube": "GameCube",
    "wii": "Wii",
    "wiiu": "Wii U",
    "switch": "Switch",
    "switch2": "Switch 2",
    "switch 2": "Switch 2",
    "gameboy": "Game Boy",
    "gba": "GBA",
    "ds": "Nintendo DS",
    "3ds": "Nintendo 3DS",
    "ps1": "PS 1",
    "ps2": "PS 2",
    "ps3": "PS 3",
    "ps4": "PS 4",
    "ps5": "PS 5",
    "psp": "PSP",
    "psvita": "PS Vita",
    "xbox": "Xbox",
    "xbox360": "Xbox 360",
    "xboxone": "Xbox One",
    "xboxseries": "Xbox Series",
    "genesis": "Genesis / Mega Drive",
    "dreamcast": "Dreamcast",
    "saturn": "Saturn",
    "mastersystem": "Master System",
    "segacd": "Sega CD",
    "sega32x": "Sega 32X",
    "gamegear": "Game Gear",
    "atari2600": "Atari 2600",
    "atari5200": "Atari 5200",
    "atari7800": "Atari 7800",
    "atarilynx": "Atari Lynx",
    "atarijaguar": "Atari Jaguar",
    "c64": "Commodore 64",
    "amiga": "Amiga",
    "vic20": "VIC-20",
    "neogeo": "Neo Geo",
    "arcade": "Arcade",
    "retro": "Retro",
    "custom": "Custom",
    "ui": "UI",
}

MANUFACTURER_GROUPS = {
    # Nintendo
    "nes": (1, "Nintendo"),
    "snes": (2, "Nintendo"),
    "n64": (3, "Nintendo"),
    "gamecube": (4, "Nintendo"),
    "wii": (5, "Nintendo"),
    "wiiu": (6, "Nintendo"),
    "switch": (7, "Nintendo"),
    "switch2": (8, "Nintendo"),
    "gameboy": (9, "Nintendo"),
    "gba": (10, "Nintendo"),
    "gbc": (11, "Nintendo"),
    "ds": (12, "Nintendo"),
    "3ds": (13, "Nintendo"),
    "famicom": (14, "Nintendo"),
    "sfc": (15, "Nintendo"),
    "virtualboy": (16, "Nintendo"),
    "pokemonmini": (17, "Nintendo"),

    # PlayStation
    "ps1": (20, "PlayStation"),
    "ps2": (21, "PlayStation"),
    "ps3": (22, "PlayStation"),
    "ps4": (23, "PlayStation"),
    "ps5": (24, "PlayStation"),
    "psp": (25, "PlayStation"),
    "psvita": (26, "PlayStation"),
    "playstation": (27, "PlayStation"),

    # Xbox
    "xbox": (30, "Xbox"),
    "xbox360": (31, "Xbox"),
    "xboxone": (32, "Xbox"),
    "xboxseries": (33, "Xbox"),

    # Sega
    "mastersystem": (40, "Sega"),
    "genesis": (41, "Sega"),
    "segacd": (42, "Sega"),
    "sega32x": (43, "Sega"),
    "saturn": (44, "Sega"),
    "dreamcast": (45, "Sega"),
    "gamegear": (46, "Sega"),
    "sg1000": (47, "Sega"),

    # Custom
    "custom": (99, "Custom"),
}


def get_manufacturer_group(cat_id: str) -> tuple[str, str]:
    """Returns (group_id, group_name) for a console category folder."""
    clean_k = cat_id.lower().replace("-", "").replace("_", "")
    if clean_k == "custom":
        return ("custom", "Custom")
    if clean_k in MANUFACTURER_GROUPS:
        mfg = MANUFACTURER_GROUPS[clean_k][1]
        return (mfg.lower(), mfg)
    # All other consoles (Atari, Commodore, Neo Geo, Arcade, etc.) belong to Retro
    return ("retro", "Retro")


def format_console_name(key: str) -> str:
    k_lower = key.lower().replace("-", "").replace("_", "")
    if k_lower in CONSOLE_DISPLAY_NAMES:
        return CONSOLE_DISPLAY_NAMES[k_lower]
    if key.lower() in CONSOLE_DISPLAY_NAMES:
        return CONSOLE_DISPLAY_NAMES[key.lower()]
    if len(key) <= 4:
        return key.upper()
    return key.replace("-", " ").replace("_", " ").title()


def format_icon_name(stem: str, cat_id: str) -> str:
    clean = stem.lower().replace("-", " ").replace("_", " ")
    if clean in ("icon", "default", "logo") and cat_id:
        return format_console_name(cat_id)
    titled = clean.title()
    subbed = re.sub(r"\bPlaystation\s+Ps(\d+)\b", r"PS \1", titled)
    subbed = re.sub(r"\bPlaystation\s+(\d+)\b", r"PS \1", subbed)
    subbed = re.sub(r"\bPlaystation\s+Psvita\b", "PS Vita", subbed)
    subbed = re.sub(r"\bPlaystation\s+Psp\b", "PSP", subbed)
    subbed = re.sub(r"\bPlaystation\s+Vita\b", "PS Vita", subbed)
    subbed = re.sub(r"\bPs(\d+)\b", r"PS \1", subbed)
    subbed = re.sub(r"\bPsvita\b", "PS Vita", subbed)
    subbed = re.sub(r"\bPsp\b", "PSP", subbed)
    return subbed.strip()


def scan_icon_categories():
    icons_dir = (BASE_DIR / "static" / "icons").resolve()
    bundled_icons = (BUNDLE_DIR / "static" / "icons").resolve()
    valid_exts = {".svg", ".png", ".jpg", ".jpeg", ".webp", ".ico"}

    base_dirs = [bundled_icons] if bundled_icons == icons_dir else [bundled_icons, icons_dir]
    cat_dirs = {}
    for base in base_dirs:
        if base.exists() and base.is_dir():
            for item in sorted(base.iterdir()):
                if item.is_dir() and not item.name.startswith("."):
                    cat_id = item.name.lower()
                    cat_dirs.setdefault(cat_id, []).append(item)

    # Always ensure custom category folder exists
    custom_dir = (icons_dir / "custom").resolve()
    custom_dir.mkdir(parents=True, exist_ok=True)
    if "custom" not in cat_dirs:
        cat_dirs["custom"] = [custom_dir]
    elif custom_dir not in cat_dirs["custom"]:
        cat_dirs["custom"].append(custom_dir)

    categories = []
    icons = []

    def get_sort_key(cat_id):
        clean_k = cat_id.lower().replace("-", "").replace("_", "")
        if clean_k in MANUFACTURER_GROUPS:
            return (0, MANUFACTURER_GROUPS[clean_k][0], clean_k)
        if cat_id in MANUFACTURER_GROUPS:
            return (0, MANUFACTURER_GROUPS[cat_id][0], cat_id)
        if cat_id == "custom":
            return (0, 99, "custom")
        return (1, 80, cat_id)

    sorted_cat_keys = sorted(cat_dirs.keys(), key=get_sort_key)

    group_counts = {
        "nintendo": 0,
        "playstation": 0,
        "xbox": 0,
        "sega": 0,
        "retro": 0,
        "custom": 0,
    }

    for cat_id in sorted_cat_keys:
        paths = cat_dirs[cat_id]
        cat_icons = []
        seen_filenames = set()
        group_id, group_name = get_manufacturer_group(cat_id)
        for p_dir in paths:
            dir_name = p_dir.name
            for f in sorted(p_dir.iterdir()):
                if f.is_file() and f.suffix.lower() in valid_exts and f.name not in seen_filenames and not f.name.startswith("."):
                    if any(ch in f.name for ch in ('"', "'", "<", ">", "\\", "\n", "\r", "\0")):
                        continue
                    seen_filenames.add(f.name)
                    stem = format_icon_name(f.stem, cat_id)
                    cat_icons.append({
                        "id": f"{cat_id}/{f.name}",
                        "name": stem,
                        "cat": cat_id,
                        "group": group_id,
                        "manufacturer": group_name,
                        "src": f"/static/icons/{dir_name}/{f.name}",
                    })
        group_counts[group_id] = group_counts.get(group_id, 0) + len(cat_icons)
        categories.append({
            "id": cat_id,
            "name": format_console_name(cat_id),
            "group": group_id,
            "manufacturer": group_name,
            "count": len(cat_icons)
        })
        icons.extend(cat_icons)

    # Prepend All to categories
    categories.insert(0, {
        "id": "all",
        "name": "All",
        "group": "all",
        "manufacturer": "All",
        "count": len(icons)
    })

    # Manufacturer groups for the UI
    groups = [
        {"id": "all", "name": "All", "count": len(icons)},
        {"id": "nintendo", "name": "Nintendo", "count": group_counts["nintendo"]},
        {"id": "playstation", "name": "PlayStation", "count": group_counts["playstation"]},
        {"id": "xbox", "name": "Xbox", "count": group_counts["xbox"]},
        {"id": "sega", "name": "Sega", "count": group_counts["sega"]},
        {"id": "retro", "name": "Retro", "count": group_counts["retro"]},
        {"id": "custom", "name": "Custom", "count": group_counts["custom"]},
    ]

    return {"ok": True, "groups": groups, "categories": categories, "icons": icons}


@app.route("/api/icons", methods=["GET"])
def api_icons():
    return jsonify(scan_icon_categories())


@app.route("/api/open_icons_folder", methods=["POST"])
def api_open_icons_folder():
    icons_dir = (BASE_DIR / "static" / "icons").resolve()
    icons_dir.mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform.startswith("linux"):
            subprocess.Popen(["xdg-open", str(icons_dir)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(icons_dir)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif sys.platform == "win32":
            os.startfile(str(icons_dir))
        return jsonify({"ok": True, "path": str(icons_dir)})
    except Exception as e:
        logging.error(f"Error opening icons folder: {e}")
        return jsonify({"ok": False, "error": "Unable to open folder in system file manager.", "path": str(icons_dir)}), 500


@app.route("/api/create_icon_folder", methods=["POST"])
def api_create_icon_folder():
    data, err_resp = _get_json_dict()
    if err_resp:
        return err_resp
    folder_name = str(data.get("folder") or "").strip()
    if not folder_name:
        return jsonify({"ok": False, "error": "Folder name is required"}), 400
    safe_name = secure_filename(folder_name).lower().replace(" ", "_")
    if not safe_name:
        return jsonify({"ok": False, "error": "Invalid folder name"}), 400

    icons_dir = (BASE_DIR / "static" / "icons").resolve()
    target_dir = (icons_dir / safe_name).resolve()
    if os.path.commonpath([str(icons_dir), str(target_dir)]) != str(icons_dir):
        return jsonify({"ok": False, "error": "Invalid path"}), 400

    target_dir.mkdir(parents=True, exist_ok=True)
    return jsonify({"ok": True, "folder": safe_name, "name": format_console_name(safe_name)})


@app.route("/api/upload_icon", methods=["POST"])
def api_upload_icon():
    if "file" not in request.files:
        return jsonify({"ok": False, "error": "No file uploaded"}), 400
    file = request.files["file"]
    if not file or not file.filename:
        return jsonify({"ok": False, "error": "Empty filename"}), 400
    ext = Path(file.filename).suffix.lower()
    if ext not in [".png", ".svg", ".ico", ".jpg", ".jpeg", ".webp"]:
        return jsonify({"ok": False, "error": "Invalid image format"}), 400

    raw_bytes = file.read()
    if not raw_bytes:
        return jsonify({"ok": False, "error": "Empty file"}), 400

    if ext == ".svg":
        sanitized_svg = _sanitize_svg_bytes(raw_bytes)
        if sanitized_svg is None:
            return jsonify({"ok": False, "error": "Invalid or unsafe SVG file"}), 400
        payload_bytes = sanitized_svg
    else:
        try:
            with Image.open(io.BytesIO(raw_bytes)) as img_check:
                img_check.verify()
        except Exception:
            return jsonify({"ok": False, "error": "Invalid image file content"}), 400
        payload_bytes = raw_bytes

    icons_dir = (BASE_DIR / "static" / "icons").resolve()
    icons_dir.mkdir(parents=True, exist_ok=True)
    clean_stem = secure_filename(Path(file.filename).stem) or "custom_icon"
    icon_type = request.form.get("type", "header")
    tab_id = request.form.get("tab_id", "").strip()
    folder = request.form.get("folder", "").strip()

    # Determine target category folder
    target_folder = folder or (tab_id if tab_id not in ["all", "favorites", "hidden"] else "")
    if not target_folder or target_folder == "all":
        target_folder = "custom"

    safe_folder = secure_filename(target_folder).lower().replace(" ", "_") or "custom"
    dest_dir = (icons_dir / safe_folder).resolve()
    filename = f"{clean_stem}{ext}"
    target_path = (dest_dir / filename).resolve()
    if os.path.commonpath([str(icons_dir), str(target_path)]) != str(icons_dir):
        return jsonify({"ok": False, "error": "Invalid path"}), 400
    dest_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_bytes(target_path, payload_bytes)
    icon_url = f"/static/icons/{safe_folder}/{filename}"

    with SETTINGS_LOCK:
        settings = load_settings()
        if icon_type == "tab" and tab_id:
            if "tab_icons" not in settings or not isinstance(settings["tab_icons"], dict):
                settings["tab_icons"] = {}
            settings["tab_icons"][tab_id] = icon_url
            save_settings(settings)
        else:
            settings["icon"] = icon_url
            save_settings(settings)
    return jsonify({"ok": True, "icon": icon_url, "tab_id": tab_id if icon_type == "tab" else None, "folder": safe_folder})



@app.route("/favicon.ico")
def favicon():
    settings = load_settings()
    icon_path = settings.get("icon", "/static/favicon.png")
    if isinstance(icon_path, str) and icon_path.startswith("/static/"):
        rel_str = urllib.parse.unquote(icon_path[len("/static/"):]).split("?", 1)[0]
        parts = [p for p in Path(rel_str).parts if p and p not in (".", "..")]
        if parts and not any(ch in rel_str for ch in ("\\", "\0")):
            rel_path = os.path.join(*parts)
            base_static = (BASE_DIR / "static").resolve()
            bundled_static = (BUNDLE_DIR / "static").resolve()
            candidates = [base_static] if base_static == bundled_static else [base_static, bundled_static]
            for s_root in candidates:
                joined = safe_join(str(s_root), rel_path)
                if joined and os.path.isfile(joined):
                    return send_from_directory(s_root, rel_path)
    return send_from_directory(str(static_dir), "favicon.png")


@app.route("/api/rescan", methods=["POST"])
def api_rescan():
    global _library_cache, _game_lookup_cache
    with LIBRARY_LOCK:
        _library_cache = None
        _game_lookup_cache = None
        library_data = scan_library()
        save_library_cache(library_data)
    resp = {"ok": True, "library": library_data}
    resp.update(library_data)
    return jsonify(resp)


@app.route("/api/favorite", methods=["POST"])
def api_favorite():
    data, err_resp = _get_json_dict()
    if err_resp:
        return err_resp
    system = data.get("system")
    filename = data.get("filename")
    if not isinstance(system, str) or not isinstance(filename, str) or not system or not filename:
        return jsonify({"ok": False, "error": "missing system or filename"}), 400

    fav_key = f"{system}:{filename}"
    with FAVORITES_LOCK:
        favorites = load_favorites()
        if fav_key in favorites:
            favorites.discard(fav_key)
            is_fav = False
        else:
            favorites.add(fav_key)
            is_fav = True
        save_favorites(favorites)

    # Copy game list before sorting/replacing so concurrent readers never see half-mutated lists
    with LIBRARY_LOCK:
        library = load_cached_library()
        if system in library:
            updated_games = [
                (dict(game, favorite=is_fav) if game.get("filename") == filename else game)
                for game in library[system].get("games", [])
            ]
            updated_games.sort(key=lambda g_item: (not g_item.get("favorite"), get_sort_title(g_item.get("title", ""))))
            library[system]["games"] = updated_games
            save_library_cache(library)

    return jsonify({"ok": True, "favorite": is_fav})


@app.route("/api/hide", methods=["POST"])
def api_hide():
    data, err_resp = _get_json_dict()
    if err_resp:
        return err_resp
    system = data.get("system")
    filename = data.get("filename")
    if not isinstance(system, str) or not isinstance(filename, str) or not system or not filename:
        return jsonify({"ok": False, "error": "missing system or filename"}), 400

    hide_key = f"{system}:{filename}"
    with HIDDEN_LOCK:
        hidden = load_hidden()
        if hide_key in hidden:
            hidden.discard(hide_key)
            is_hidden = False
        else:
            hidden.add(hide_key)
            is_hidden = True
        save_hidden(hidden)

    # Copy game list before replacing so concurrent readers never see partial mutations
    with LIBRARY_LOCK:
        library = load_cached_library()
        if system in library:
            library[system]["games"] = [
                (dict(game, hidden=is_hidden) if game.get("filename") == filename else game)
                for game in library[system].get("games", [])
            ]
            save_library_cache(library)

    return jsonify({"ok": True, "hidden": is_hidden})


_KWIN_IGNORED_WINDOW_CLASSES = (
    "zen",
    "zen-beta",
    "zen-twilight",
    "firefox",
    "org.mozilla.firefox",
    "firefox-esr",
    "librewolf",
    "floorp",
    "google-chrome",
    "chromium",
    "chromium-browser",
    "brave-browser",
    "vivaldi-stable",
    "opera",
    "microsoft-edge",
    "org.kde.dolphin",
    "org.kde.konsole",
    "org.gnome.ptyxis",
    "kitty",
    "alacritty",
    "wezterm",
    "org.telegram.desktop",
    "antigravity",
    "romcat",
)


def _extract_emulator_window_tokens(cmd_template: str) -> list:
    """Extract lowercase window class/title match tokens from an emulator command."""
    stop_words = {
        "flatpak", "run", "env", "home", "usr", "bin", "opt", "local",
        "share", "applications", "appimage", "org", "com", "net", "io",
        "info", "dev", "app", "emu", "rom", "exe", "var", "lib",
        "github", "gitlab", "codeberg",
    }
    tokens = []
    seen = set()
    try:
        raw_parts = shlex.split(cmd_template.replace("{rom}", ""))
    except Exception:
        raw_parts = cmd_template.replace("{rom}", "").split()

    for part in raw_parts:
        if part.startswith("-"):
            continue
        cleaned = part.strip().strip('"').strip("'").lower()
        if not cleaned or "{" in cleaned or "}" in cleaned:
            continue
        base = os.path.basename(cleaned)
        candidates = [base] + re.split(r"[.\-_/:\\]+", cleaned)
        if base.endswith(".appimage"):
            candidates.append(base[:-9])
        for candidate in candidates:
            tok = candidate.strip()
            if not tok or tok.startswith("$"):
                continue
            if len(tok) < 3 or tok in stop_words or tok.endswith(".appimage"):
                continue
            if tok not in seen:
                seen.add(tok)
                tokens.append(tok)
    return tokens


def _kwin_open_bus(dbus_addr: str | None = None):
    """Open a Gio session D-Bus connection, returning (bus, Gio, GLib, owns_bus)."""
    try:
        from gi.repository import Gio, GLib
    except Exception:
        return None, None, None, False
    try:
        addr = dbus_addr or os.environ.get("DBUS_SESSION_BUS_ADDRESS")
        if addr:
            bus = Gio.DBusConnection.new_for_address_sync(
                addr,
                Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
                | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
                None,
                None,
            )
            return bus, Gio, GLib, True
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        return bus, Gio, GLib, False
    except Exception:
        return None, None, None, False


def _kwin_load_and_run_script(bus, Gio, GLib, js_code: str, prefix: str):
    """Write a temporary KWin script, load it via D-Bus, run it, and return (plugin_name, js_path)."""
    fd, js_path = tempfile.mkstemp(suffix=".js", prefix=f"{prefix}_")
    plugin_name = f"{prefix}_{os.getpid()}_{threading.get_ident()}_{int(time.time() * 1000)}"
    try:
        os.write(fd, js_code.encode("utf-8"))
        os.close(fd)
        ret = bus.call_sync(
            "org.kde.KWin",
            "/Scripting",
            "org.kde.kwin.Scripting",
            "loadScript",
            GLib.Variant("(ss)", (js_path, plugin_name)),
            GLib.VariantType("(i)"),
            Gio.DBusCallFlags.NONE,
            1500,
            None,
        )
        script_id = ret.unpack()[0]
        if script_id < 0:
            raise RuntimeError("KWin rejected script")
        bus.call_sync(
            "org.kde.KWin",
            f"/Scripting/Script{script_id}",
            "org.kde.kwin.Script",
            "run",
            None,
            None,
            Gio.DBusCallFlags.NONE,
            1500,
            None,
        )
        return plugin_name, js_path
    except Exception:
        try:
            os.unlink(js_path)
        except Exception:
            pass
        raise


def _kwin_unload_script(bus, Gio, GLib, plugin_name: str, js_path: str):
    """Best-effort unload of a temporary KWin script and removal of its temp file."""
    try:
        if plugin_name:
            bus.call_sync(
                "org.kde.KWin",
                "/Scripting",
                "org.kde.kwin.Scripting",
                "unloadScript",
                GLib.Variant("(s)", (plugin_name,)),
                GLib.VariantType("(b)"),
                Gio.DBusCallFlags.NONE,
                1500,
                None,
            )
    except Exception:
        pass
    try:
        if js_path and os.path.exists(js_path):
            os.unlink(js_path)
    except Exception:
        pass


def _kwin_eval_json(dbus_addr: str, body_js: str, timeout_ms: int = 1200, shared_bus=None, shared_gi=None):
    """Execute a short one-shot KWin script that passes a JSON result back over D-Bus."""
    if shared_bus is not None and shared_gi is not None:
        bus = shared_bus
        Gio, GLib = shared_gi
        owns_bus = False
    else:
        bus, Gio, GLib, owns_bus = _kwin_open_bus(dbus_addr)
    if not bus:
        return None

    ctx = GLib.MainContext.new()
    ctx.push_thread_default()
    reg_id = None
    plugin_name = None
    js_path = None
    loop = GLib.MainLoop.new(ctx, False)
    results = []

    obj_path = f"/RomcatKWin_{os.getpid()}_{threading.get_ident()}"
    node_info = Gio.DBusNodeInfo.new_for_xml(
        """
        <node>
          <interface name="local.romcat.KWinBridge">
            <method name="Report">
              <arg type="s" name="payload" direction="in"/>
            </method>
          </interface>
        </node>
        """
    )

    def _on_report(_conn, _sender, _path, _iface, _method, params, invocation):
        results.append(params.unpack()[0])
        invocation.return_value(None)
        loop.quit()

    try:
        reg_id = bus.register_object_with_closures2(
            obj_path, node_info.interfaces[0], _on_report, None, None
        )
        unique_name = bus.get_unique_name()
        full_js = f"""
(function() {{
    var __payload = null;
    try {{
        __payload = (function() {{
{body_js}
        }})();
    }} catch (e) {{
        __payload = {{ error: String(e) }};
    }}
    callDBus({json.dumps(unique_name)}, {json.dumps(obj_path)}, "local.romcat.KWinBridge", "Report", JSON.stringify(__payload));
}})();
"""
        plugin_name, js_path = _kwin_load_and_run_script(bus, Gio, GLib, full_js, "romcat_kwin_q")
        timer = GLib.timeout_source_new(timeout_ms)
        timer.set_callback(lambda *_args: loop.quit())
        timer.attach(ctx)
        loop.run()
        if not results:
            return None
        parsed = json.loads(results[0])
        if isinstance(parsed, dict) and parsed.get("error"):
            logging.debug(f"KWin script error: {parsed['error']}")
            return None
        return parsed
    except Exception as e:
        logging.debug(f"KWin D-Bus query skipped: {e}")
        return None
    finally:
        _kwin_unload_script(bus, Gio, GLib, plugin_name, js_path)
        if reg_id is not None:
            try:
                bus.unregister_object(reg_id)
            except Exception:
                pass
        ctx.pop_thread_default()
        if owns_bus:
            try:
                bus.close_sync(None)
            except Exception:
                pass


def _start_kwin_monitor_placement(env: dict, window_title: str, cmd_template: str):
    """Detect the monitor holding the ROMcat window and arm a KWin windowAdded placement watcher."""
    dbus_addr = env.get("DBUS_SESSION_BUS_ADDRESS")
    probe_js = f"""
var titleQuery = {json.dumps(window_title or "")}.toLowerCase();
var wins = workspace.windowList() || [];
var aw = workspace.activeWindow;
var browserHints = ["zen", "firefox", "chrome", "chromium", "brave", "vivaldi", "opera", "microsoft-edge", "msedge", "librewolf", "floorp", "romcat"];
var nonWebUtilities = ["org.kde.dolphin", "org.kde.konsole", "org.gnome.ptyxis", "kitty", "alacritty", "wezterm", "antigravity", "org.telegram.desktop"];
function isBrowserOrApp(w) {{
    var cls = (w && w.resourceClass ? w.resourceClass : "").toLowerCase();
    var cap = (w && w.caption ? w.caption : "").toLowerCase();
    for (var b = 0; b < browserHints.length; b++) {{
        if (cls.indexOf(browserHints[b]) !== -1) return true;
    }}
    return (
        cap.indexOf("zen browser") !== -1 ||
        cap.indexOf("mozilla firefox") !== -1 ||
        cap.indexOf("google chrome") !== -1 ||
        cap.indexOf("microsoft edge") !== -1
    );
}}
function isNonWebUtility(w) {{
    var cls = (w && w.resourceClass ? w.resourceClass : "").toLowerCase();
    for (var u = 0; u < nonWebUtilities.length; u++) {{
        if (cls === nonWebUtilities[u] || cls.indexOf(nonWebUtilities[u] + ".") === 0) return true;
    }}
    return false;
}}
var srcWin = null;
if (aw && !aw.specialWindow && aw.output) {{
    var awCap = (aw.caption || "").toLowerCase();
    if (!titleQuery || (isBrowserOrApp(aw) && awCap.indexOf(titleQuery) !== -1)) {{
        srcWin = aw;
    }}
}}
if (!srcWin && titleQuery) {{
    var matches = [];
    for (var i = 0; i < wins.length; i++) {{
        var w = wins[i];
        if (!w || w.specialWindow || !w.output) continue;
        var cap = (w.caption || "").toLowerCase();
        if (cap.indexOf(titleQuery) !== -1) {{
            matches.push(w);
        }}
    }}
    if (matches.length > 0) {{
        matches.sort(function(a, b) {{
            var ab = isBrowserOrApp(a) ? 2 : (isNonWebUtility(a) ? 0 : 1);
            var bb = isBrowserOrApp(b) ? 2 : (isNonWebUtility(b) ? 0 : 1);
            if (ab !== bb) return bb - ab;
            if (a.minimized !== b.minimized) return a.minimized ? 1 : -1;
            return (b.stackingOrder || 0) - (a.stackingOrder || 0);
        }});
        srcWin = matches[0];
    }}
}}
if (!srcWin && aw && aw.output) {{
    srcWin = aw;
}}
var targetOutput = (srcWin && srcWin.output) ? srcWin.output.name : (workspace.activeScreen ? workspace.activeScreen.name : null);
var existingIds = [];
for (var j = 0; j < wins.length; j++) {{
    if (wins[j] && wins[j].internalId) {{
        existingIds.push(wins[j].internalId.toString());
    }}
}}
return {{
    targetOutput: targetOutput,
    sourceWinId: (srcWin && srcWin.internalId) ? srcWin.internalId.toString() : "",
    screenCount: (workspace.screens || []).length,
    existingIds: existingIds
}};
"""
    probe = _kwin_eval_json(dbus_addr, probe_js)
    if not probe or probe.get("screenCount", 0) <= 1 or not probe.get("targetOutput"):
        return None

    target_output = probe["targetOutput"]
    source_win_id = probe.get("sourceWinId", "")
    existing_ids = probe.get("existingIds") or []
    match_tokens = _extract_emulator_window_tokens(cmd_template)

    watcher_js = f"""
(function() {{
    var targetOutputName = {json.dumps(target_output)};
    var sourceWinId = {json.dumps(source_win_id)};
    var existingMap = {{}};
    var initialIds = {json.dumps(existing_ids)};
    for (var i = 0; i < initialIds.length; i++) {{
        existingMap[initialIds[i]] = true;
    }}
    var neverMove = {json.dumps(list(_KWIN_IGNORED_WINDOW_CLASSES))};
    var matchTokens = {json.dumps(match_tokens)};
    var seenNew = {{}};

    function getTargetOutput() {{
        var screens = workspace.screens || [];
        for (var i = 0; i < screens.length; i++) {{
            if (screens[i] && screens[i].name === targetOutputName) {{
                return screens[i];
            }}
        }}
        return null;
    }}

    function isIgnoredWindow(w) {{
        var id = w.internalId ? w.internalId.toString() : "";
        if (!id || id === sourceWinId) return true;
        var cls = (w.resourceClass || "").toLowerCase();
        for (var i = 0; i < neverMove.length; i++) {{
            if (cls === neverMove[i] || cls.indexOf(neverMove[i] + ".") === 0) {{
                return true;
            }}
        }}
        return false;
    }}

    function matchesEmulator(w) {{
        if (!matchTokens || matchTokens.length === 0) return true;
        var cls = (w.resourceClass || "").toLowerCase();
        var cap = (w.caption || "").toLowerCase();
        for (var t = 0; t < matchTokens.length; t++) {{
            if (cls.indexOf(matchTokens[t]) !== -1 || cap.indexOf(matchTokens[t]) !== -1) {{
                return true;
            }}
        }}
        return false;
    }}

    function placeWindow(w) {{
        if (!w || w.deleted || w.specialWindow || !w.moveableAcrossScreens) return;
        var out = getTargetOutput();
        if (!out) return;
        if (!w.output || w.output.name !== out.name) {{
            workspace.sendClientToScreen(w, out);
        }}
        workspace.activeWindow = w;
    }}

    workspace.windowAdded.connect(function(w) {{
        if (!w || w.specialWindow || !w.moveableAcrossScreens) return;
        var id = w.internalId ? w.internalId.toString() : "";
        if (!id || existingMap[id] || seenNew[id]) return;
        if (isIgnoredWindow(w)) return;
        if (!matchesEmulator(w)) return;

        seenNew[id] = Date.now();
        placeWindow(w);

        var moving = false;
        function keepOnTarget() {{
            if (moving || w.deleted) return;
            var addedAt = seenNew[id] || 0;
            if (Date.now() - addedAt > 2000) return;
            var out = getTargetOutput();
            if (out && (!w.output || w.output.name !== out.name)) {{
                moving = true;
                try {{
                    workspace.sendClientToScreen(w, out);
                }} finally {{
                    moving = false;
                }}
            }}
        }}
        w.outputChanged.connect(keepOnTarget);
        w.fullScreenChanged.connect(keepOnTarget);
    }});
}})();
"""
    bus, Gio, GLib, owns_bus = _kwin_open_bus(dbus_addr)
    if not bus:
        return None
    try:
        plugin_name, js_path = _kwin_load_and_run_script(bus, Gio, GLib, watcher_js, "romcat_place")
        logging.info(f"Armed KWin monitor placement targeting output '{target_output}'")
        return {
            "dbus_addr": dbus_addr,
            "target_output": target_output,
            "source_win_id": source_win_id,
            "existing_ids": existing_ids,
            "match_tokens": match_tokens,
            "plugin_name": plugin_name,
            "js_path": js_path,
        }
    except Exception as e:
        logging.debug(f"Could not arm KWin watcher: {e}")
        return None
    finally:
        if owns_bus:
            try:
                bus.close_sync(None)
            except Exception:
                pass


def _cleanup_kwin_ctx(ctx_data: dict):
    """Unload a previously armed KWin placement script immediately."""
    if not ctx_data:
        return
    bus, Gio, GLib, owns_bus = _kwin_open_bus(ctx_data.get("dbus_addr"))
    plugin_name = ctx_data.get("plugin_name")
    js_path = ctx_data.get("js_path")
    if bus:
        try:
            _kwin_unload_script(bus, Gio, GLib, plugin_name, js_path)
        finally:
            if owns_bus:
                try:
                    bus.close_sync(None)
                except Exception:
                    pass
    elif js_path and os.path.exists(js_path):
        try:
            os.unlink(js_path)
        except Exception:
            pass


def _finish_kwin_monitor_placement(ctx_data: dict, proc):
    """Wait for the launched emulator window to appear/settle on targetOutput, then clean up KWin script."""
    if not ctx_data:
        return
    dbus_addr = ctx_data.get("dbus_addr")
    target_output = ctx_data.get("target_output")
    existing_ids = ctx_data.get("existing_ids") or []
    source_win_id = ctx_data.get("source_win_id") or ""
    match_tokens = ctx_data.get("match_tokens") or []

    check_new_js = f"""
var existingMap = {{}};
var initIds = {json.dumps(existing_ids)};
for (var i = 0; i < initIds.length; i++) existingMap[initIds[i]] = true;
var neverMove = {json.dumps(list(_KWIN_IGNORED_WINDOW_CLASSES))};
var sourceWinId = {json.dumps(source_win_id)};
var wins = workspace.windowList() || [];
var newCount = 0;
for (var j = 0; j < wins.length; j++) {{
    var w = wins[j];
    if (!w || w.specialWindow || !w.moveableAcrossScreens || !w.internalId) continue;
    var id = w.internalId.toString();
    if (existingMap[id] || id === sourceWinId) continue;
    var cls = (w.resourceClass || "").toLowerCase();
    var skip = false;
    for (var k = 0; k < neverMove.length; k++) {{
        if (cls === neverMove[k] || cls.indexOf(neverMove[k] + ".") === 0) {{ skip = true; break; }}
    }}
    if (!skip) newCount++;
}}
return {{ newCount: newCount }};
"""

    fallback_existing_js = f"""
var targetOutputName = {json.dumps(target_output)};
var tokens = {json.dumps(match_tokens)};
var neverMove = {json.dumps(list(_KWIN_IGNORED_WINDOW_CLASSES))};
var out = null;
var screens = workspace.screens || [];
for (var s = 0; s < screens.length; s++) {{
    if (screens[s] && screens[s].name === targetOutputName) {{ out = screens[s]; break; }}
}}
if (!out || tokens.length === 0) return {{ moved: 0 }};
var moved = 0;
var wins = workspace.windowList() || [];
for (var i = 0; i < wins.length; i++) {{
    var w = wins[i];
    if (!w || w.specialWindow || !w.moveableAcrossScreens) continue;
    var cls = (w.resourceClass || "").toLowerCase();
    var skip = false;
    for (var k = 0; k < neverMove.length; k++) {{
        if (cls === neverMove[k] || cls.indexOf(neverMove[k] + ".") === 0) {{ skip = true; break; }}
    }}
    if (skip) continue;
    var cap = (w.caption || "").toLowerCase();
    var matched = false;
    for (var t = 0; t < tokens.length; t++) {{
        if (cls.indexOf(tokens[t]) !== -1 || cap.indexOf(tokens[t]) !== -1) {{
            matched = true;
            break;
        }}
    }}
    if (matched) {{
        if (!w.output || w.output.name !== out.name) {{
            workspace.sendClientToScreen(w, out);
        }}
        workspace.activeWindow = w;
        moved++;
    }}
}}
return {{ moved: moved }};
"""

    bus, Gio, GLib, owns_bus = _kwin_open_bus(dbus_addr)
    shared_gi = (Gio, GLib) if bus else None
    try:
        start = time.time()
        tried_existing_fallback = False
        while time.time() - start < 10.0:
            time.sleep(0.5)
            proc_exited = proc is not None and proc.poll() is not None
            res = _kwin_eval_json(dbus_addr, check_new_js, shared_bus=bus, shared_gi=shared_gi)
            if res and res.get("newCount", 0) > 0:
                deadline = min(start + 10.0, time.time() + 2.5)
                while time.time() < deadline:
                    time.sleep(0.3)
                break

            elapsed = time.time() - start
            if (proc_exited or elapsed >= 2.5) and not tried_existing_fallback and match_tokens:
                tried_existing_fallback = True
                fb = _kwin_eval_json(dbus_addr, fallback_existing_js, shared_bus=bus, shared_gi=shared_gi)
                if fb and fb.get("moved", 0) > 0:
                    logging.info(f"Moved existing matching emulator window to '{target_output}'")
                    time.sleep(1.5)
                    break

            if proc_exited and elapsed >= 1.5:
                break
    finally:
        if bus:
            try:
                _kwin_unload_script(bus, Gio, GLib, ctx_data.get("plugin_name"), ctx_data.get("js_path"))
            finally:
                if owns_bus:
                    try:
                        bus.close_sync(None)
                    except Exception:
                        pass
        else:
            _cleanup_kwin_ctx(ctx_data)


def _build_launch_args(cmd_template: str, rom_path: str, windows: bool = False) -> list[str]:
    """Parse an emulator command template, expanding env vars only on template tokens, not on {rom}."""
    raw_parts = shlex.split(cmd_template, posix=not windows)
    args = []
    replaced_rom = False
    for raw_part in raw_parts:
        part = raw_part[1:-1] if (windows and len(raw_part) >= 2 and raw_part[0] == '"' and raw_part[-1] == '"') else raw_part
        if "{rom}" in part:
            replaced_rom = True
            idx = part.find("{rom}")
            prefix = os.path.expanduser(os.path.expandvars(part[:idx]))
            suffix = os.path.expanduser(os.path.expandvars(part[idx + 5:]))
            args.append(f"{prefix}{rom_path}{suffix}")
        else:
            args.append(os.path.expanduser(os.path.expandvars(part)))
    if not replaced_rom:
        args.append(rom_path)
    return args


@app.route("/api/launch", methods=["POST"])
def api_launch():
    data, err_resp = _get_json_dict()
    if err_resp:
        return err_resp
    system = data.get("system")
    path_param = str(data.get("path") or "").strip().strip('"').strip("'")
    filename_param = str(data.get("filename") or "").strip()
    window_title = str(data.get("window_title") or "").strip()

    if not isinstance(system, str) or not system:
        return jsonify({"ok": False, "error": "unknown system"}), 400

    config = load_config()
    systems_map = config.get("systems")
    sys_cfg = systems_map.get(system) if isinstance(systems_map, dict) else None
    if not isinstance(sys_cfg, dict):
        return jsonify({"ok": False, "error": "unknown system"}), 400
    cmd_template = sys_cfg.get("command")
    if not isinstance(cmd_template, str) or not cmd_template.strip():
        return jsonify({"ok": False, "error": "No launch command configured for this system."}), 400

    # Verify against server-scanned library cache to ensure path originates strictly from verified local scan
    lookup = get_game_lookup()
    matched_path = None
    matched_filename = None
    matched_title = ""
    if filename_param and f"{system}:{filename_param}" in lookup:
        g_item = lookup[f"{system}:{filename_param}"]
        matched_path = g_item.get("path")
        matched_filename = g_item.get("filename")
        matched_title = g_item.get("title") or os.path.basename(matched_path or "")
    else:
        library = load_cached_library()
        sys_games = library.get(system, {}).get("games", [])
        for game in sys_games:
            if game.get("path") == path_param or (filename_param and game.get("filename") == filename_param):
                matched_path = game.get("path")
                matched_filename = game.get("filename")
                matched_title = game.get("title") or os.path.basename(matched_path or "")
                break

    if not matched_path or not os.path.isfile(matched_path):
        logging.warning(f"Launch failed: Game path '{path_param}' not found in library cache for [{system}]")
        return jsonify({"ok": False, "error": "Game not found in library cache"}), 404

    # Preserve canonical library filename (e.g. folder name for Wii U / generic disc entries)
    filename_val = matched_filename or os.path.basename(matched_path)
    game_title = matched_title or filename_val
    launch_key = f"{system}:{matched_path}"
    with LAUNCH_LOCK:
        now = time.time()
        expired = [k for k, ts in RECENT_LAUNCHES.items() if now - ts >= LAUNCH_DEBOUNCE_SECONDS]
        for k in expired:
            RECENT_LAUNCHES.pop(k, None)
        if launch_key in IN_FLIGHT_LAUNCHES:
            logging.info(f"Duplicate launch blocked (in-flight) for [{system}] '{filename_val}'")
            return jsonify({"ok": False, "error": f"{game_title} is already launching."}), 429
        with ACTIVE_SESSIONS_LOCK:
            for sess in ACTIVE_SESSIONS.values():
                if sess.get("system") == system and sess.get("filename") == filename_val:
                    sess_proc = sess.get("proc")
                    if sess_proc is not None and sess_proc.poll() is None:
                        logging.info(f"Duplicate launch blocked for [{system}] '{filename_val}' (session still active)")
                        return jsonify({"ok": False, "error": f"{game_title} is already running."}), 409
        if launch_key in RECENT_LAUNCHES:
            logging.info(f"Duplicate launch blocked by debounce for [{system}] '{filename_val}'")
            return jsonify({"ok": False, "error": f"{game_title} is already launching."}), 429
        RECENT_LAUNCHES[launch_key] = now
        IN_FLIGHT_LAUNCHES.add(launch_key)

    kwin_ctx = None
    proc = None
    try:
        if os.name == "nt":
            # Windows execution (shell=False to prevent command injection)
            args = _build_launch_args(cmd_template, matched_path, windows=True)
            logging.info(f"Launching [{system}] '{os.path.basename(matched_path)}' on Windows with args: {args}")
            try:
                proc = subprocess.Popen(
                    args,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception as e:
                with LAUNCH_LOCK:
                    RECENT_LAUNCHES.pop(launch_key, None)
                logging.error(f"Failed to launch [{system}] on Windows: {e}")
                return jsonify({"ok": False, "error": "Emulator launch failed on Windows."}), 500
        else:
            # Linux / Unix execution
            env = os.environ.copy()
            uid = os.getuid() if hasattr(os, "getuid") else 1000
            runtime_dir = f"/run/user/{uid}"

            if "XDG_RUNTIME_DIR" not in env:
                env["XDG_RUNTIME_DIR"] = runtime_dir
            effective_runtime = env["XDG_RUNTIME_DIR"]
            if "DBUS_SESSION_BUS_ADDRESS" not in env and os.path.exists(f"{effective_runtime}/bus"):
                env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={effective_runtime}/bus"
            if "DISPLAY" not in env:
                env["DISPLAY"] = ":0"
            if "WAYLAND_DISPLAY" not in env and os.path.exists(f"{effective_runtime}/wayland-0"):
                env["WAYLAND_DISPLAY"] = "wayland-0"

            if "XAUTHORITY" not in env:
                xauth_candidates = []
                if os.path.isdir(effective_runtime):
                    try:
                        for entry in os.listdir(effective_runtime):
                            if entry.startswith("xauth_"):
                                candidate = os.path.join(effective_runtime, entry)
                                if os.path.isfile(candidate) and os.path.getsize(candidate) > 0:
                                    xauth_candidates.append((os.path.getmtime(candidate), candidate))
                    except OSError:
                        pass

                if xauth_candidates:
                    xauth_candidates.sort(reverse=True)
                    env["XAUTHORITY"] = xauth_candidates[0][1]
                else:
                    try:
                        res = subprocess.run(
                            ["systemctl", "--user", "show-environment"],
                            check=False, capture_output=True, text=True, timeout=1
                        )
                        for line in res.stdout.splitlines():
                            if line.startswith("XAUTHORITY="):
                                val = line.split("=", 1)[1].strip()
                                if val and os.path.exists(val):
                                    env["XAUTHORITY"] = val
                                    break
                    except Exception:
                        pass

                if "XAUTHORITY" not in env:
                    home_xauth = os.path.expanduser("~/.Xauthority")
                    if os.path.exists(home_xauth):
                        env["XAUTHORITY"] = home_xauth

            args = _build_launch_args(cmd_template, matched_path, windows=False)
            if args and not os.path.isabs(args[0]):
                resolved_bin = shutil.which(args[0])
                if not resolved_bin:
                    candidates = [
                        Path.home() / ".local" / "bin" / args[0],
                        Path.home() / "Applications" / args[0],
                        Path.home() / "Applications" / args[0].capitalize(),
                    ]
                    for cand in candidates:
                        if cand.is_file() and os.access(str(cand), os.X_OK):
                            resolved_bin = str(cand)
                            break
                if resolved_bin:
                    args[0] = resolved_bin
            if shutil.which("systemd-run") and os.path.exists(f"{effective_runtime}/bus"):
                args = ["systemd-run", "--user", "--scope", "--quiet"] + args

            exec_desc = " ".join(args) if isinstance(args, list) else cmd_template
            settings = load_settings()
            if settings.get("visibility", {}).get("match_webpage_monitor", True):
                kwin_ctx = _start_kwin_monitor_placement(env, window_title, cmd_template)
            else:
                kwin_ctx = None
            logging.info(f"Launching [{system}] '{os.path.basename(matched_path)}' with command: {exec_desc}")
            try:
                proc = subprocess.Popen(
                    args,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                    start_new_session=True,
                )
            except FileNotFoundError:
                _cleanup_kwin_ctx(kwin_ctx)
                with LAUNCH_LOCK:
                    RECENT_LAUNCHES.pop(launch_key, None)
                logging.error(f"Emulator executable not found for [{system}]. Command: {exec_desc}")
                return jsonify({"ok": False, "error": "Emulator executable not found. Please check your command in settings."}), 500
            except Exception as e:
                _cleanup_kwin_ctx(kwin_ctx)
                with LAUNCH_LOCK:
                    RECENT_LAUNCHES.pop(launch_key, None)
                logging.error(f"Failed to launch emulator process for [{system}]: {e}")
                return jsonify({"ok": False, "error": "Failed to launch emulator process."}), 500

        if kwin_ctx:
            placement_thread = threading.Thread(
                target=_finish_kwin_monitor_placement,
                args=(kwin_ctx, proc),
                daemon=True,
            )
            placement_thread.start()

        start_time = time.time()
        session_id = f"{system}:{filename_val}:{int(start_time * 1000)}"
        with ACTIVE_SESSIONS_LOCK:
            ACTIVE_SESSIONS[session_id] = {
                "session_id": session_id,
                "system": system,
                "filename": filename_val,
                "title": game_title,
                "started_at": start_time,
                "proc": proc,
            }

        monitor_thread = threading.Thread(
            target=_monitor_play_session,
            args=(session_id, proc, system, filename_val, game_title, start_time),
            daemon=True,
        )
        monitor_thread.start()
        return jsonify({"ok": True})
    finally:
        with LAUNCH_LOCK:
            IN_FLIGHT_LAUNCHES.discard(launch_key)


@app.route("/api/stats", methods=["GET"])
def api_get_stats():
    scope = (request.args.get("scope") or "").strip().lower()
    stats = load_stats()
    summary_raw = stats.get("summary", {})
    total_time = summary_raw.get("total_play_time_seconds", 0)
    total_sessions = summary_raw.get("total_sessions", 0)
    last_played = summary_raw.get("last_played", 0)

    active_list = []
    with ACTIVE_SESSIONS_LOCK:
        now = time.time()
        for s_id, s_info in ACTIVE_SESSIONS.items():
            s_proc = s_info.get("proc")
            if s_proc is not None and s_proc.poll() is not None:
                continue
            active_list.append({
                "session_id": s_id,
                "system": s_info.get("system") or "",
                "filename": s_info.get("filename") or "",
                "title": s_info.get("title") or "",
                "elapsed_seconds": int(now - s_info.get("started_at", now)),
            })

    rev = f"{total_time}:{total_sessions}:{last_played}:{_stats_mtime_ns}"
    if scope == "index":
        compact_games = {
            gk: {
                "play_count": gv.get("play_count", 0),
                "play_time_seconds": gv.get("play_time_seconds", 0),
            }
            for gk, gv in stats.get("games", {}).items()
            if isinstance(gv, dict) and gv.get("play_count", 0) > 0
        }
        return jsonify({
            "ok": True,
            "rev": rev,
            "active_sessions": active_list,
            "games": compact_games,
        })

    config = load_config()
    systems_cfg = config.get("systems", {}) if isinstance(config.get("systems"), dict) else {}
    lookup = get_game_lookup()

    systems_breakdown = []
    all_sys_ids = list(systems_cfg.keys())
    for s_id in stats.get("systems", {}):
        if s_id not in all_sys_ids:
            all_sys_ids.append(s_id)

    for sys_id in all_sys_ids:
        sys_stat = stats.get("systems", {}).get(sys_id, {})
        sec = sys_stat.get("play_time_seconds", 0)
        plays = sys_stat.get("play_count", 0)
        pct = round((sec / total_time * 100), 1) if total_time > 0 else 0
        sys_name = systems_cfg.get(sys_id, {}).get("name", sys_id.upper())
        systems_breakdown.append({
            "system": sys_id,
            "name": sys_name,
            "play_count": plays,
            "play_time_seconds": sec,
            "formatted_time": format_duration(sec),
            "percent": pct,
        })
    systems_breakdown.sort(key=lambda s: s["play_time_seconds"], reverse=True)

    now_dt = datetime.now()
    dates_30d = []
    dates_labels_30d = []
    daily_history = []
    daily_raw = stats.get("daily_activity", {})

    for i in range(29, -1, -1):
        dt = now_dt - timedelta(days=i)
        d_key = dt.strftime("%Y-%m-%d")
        d_lbl = f"{dt.strftime('%b')} {dt.day}"
        dates_30d.append(d_key)
        dates_labels_30d.append(d_lbl)

        d_stat = daily_raw.get(d_key, {})
        d_sec = d_stat.get("play_time_seconds", 0)
        daily_history.append({
            "date_key": d_key,
            "label": d_lbl,
            "short_label": str(dt.day),
            "weekday": dt.strftime("%a"),
            "play_time_seconds": d_sec,
            "formatted_time": format_duration(d_sec),
            "play_count": d_stat.get("play_count", 0),
            "systems": d_stat.get("systems", {}),
        })

    # Pre-index recent sessions by game_key and (system, filename) for O(1) lookups
    recent_by_key = {}
    recent_by_file = {}
    for r in stats.get("recent_sessions", []):
        r_session_item = {
            "started_at": r.get("started_at", 0),
            "duration_seconds": r.get("duration_seconds", 0),
            "formatted_duration": format_duration(r.get("duration_seconds", 0)),
        }
        r_gk = r.get("game_key")
        if r_gk and len(recent_by_key.setdefault(r_gk, [])) < 10:
            recent_by_key[r_gk].append(r_session_item)
        r_sys = r.get("system")
        r_fn = r.get("filename")
        if r_sys and r_fn and len(recent_by_file.setdefault((r_sys, r_fn), [])) < 10:
            recent_by_file[(r_sys, r_fn)].append(r_session_item)

    top_games = []
    for gkey, gstat in stats.get("games", {}).items():
        play_count = gstat.get("play_count", 0)
        if play_count > 0:
            sys_id = gstat.get("system", "")
            sec = gstat.get("play_time_seconds", 0)
            g_meta = lookup.get(gkey) or {}
            g_daily = gstat.get("daily", {})
            history_30d = [int(g_daily.get(d, 0)) for d in dates_30d]

            longest_sec = gstat.get("longest_session_seconds", 0)
            if not longest_sec:
                daily_vals = [int(v) for v in g_daily.values() if v > 0]
                longest_sec = max(daily_vals) if daily_vals else (sec // max(1, play_count))

            avg_sec = sec // max(1, play_count)
            first_played = gstat.get("first_played") or gstat.get("last_played", 0)
            last_played_g = gstat.get("last_played", 0)
            active_days_count = sum(1 for v in history_30d if v > 0)
            sys_total_time = stats.get("systems", {}).get(sys_id, {}).get("play_time_seconds", 0)
            pct_system = round((sec / sys_total_time * 100), 1) if sys_total_time > 0 else 0
            game_recent_sessions = recent_by_key.get(gkey) or recent_by_file.get((sys_id, gstat.get("filename", "")), [])

            top_games.append({
                "game_key": gkey,
                "title": gstat.get("title", ""),
                "system": sys_id,
                "system_name": systems_cfg.get(sys_id, {}).get("name", sys_id.upper()),
                "filename": gstat.get("filename", ""),
                "path": g_meta.get("path", ""),
                "play_count": play_count,
                "play_time_seconds": sec,
                "formatted_time": format_duration(sec),
                "longest_session_seconds": longest_sec,
                "formatted_longest_session": format_duration(longest_sec),
                "avg_session_seconds": avg_sec,
                "formatted_avg_session": format_duration(avg_sec),
                "first_played": first_played,
                "last_played": last_played_g,
                "pct_system": pct_system,
                "active_days_count": active_days_count,
                "daily": g_daily,
                "recent_sessions": game_recent_sessions,
                "cover": g_meta.get("cover"),
                "history_30d": history_30d,
                "history_dates": dates_labels_30d,
            })
    top_games.sort(key=lambda g: g["play_time_seconds"], reverse=True)

    recent_formatted = []
    for r in stats.get("recent_sessions", [])[:25]:
        gkey = r.get("game_key")
        g_meta = lookup.get(gkey) or {}
        r_sys = r.get("system") or ""
        recent_formatted.append({
            "game_key": gkey,
            "system": r_sys,
            "system_name": systems_cfg.get(r_sys, {}).get("name", r_sys.upper()),
            "filename": r.get("filename"),
            "path": g_meta.get("path", ""),
            "title": r.get("title"),
            "started_at": r.get("started_at"),
            "duration_seconds": r.get("duration_seconds", 0),
            "formatted_duration": format_duration(r.get("duration_seconds", 0)),
            "cover": g_meta.get("cover"),
        })

    distinct_games = len(top_games)
    top_console_name = systems_breakdown[0]["name"] if systems_breakdown and systems_breakdown[0]["play_time_seconds"] > 0 else "None"

    payload = {
        "ok": True,
        "rev": rev,
        "summary": {
            "total_play_time_seconds": total_time,
            "formatted_total_time": format_duration(total_time),
            "total_sessions": total_sessions,
            "total_distinct_games": distinct_games,
            "top_console": top_console_name,
            "last_played": last_played,
        },
        "systems": systems_breakdown,
        "top_games": top_games,
        "recent_sessions": recent_formatted,
        "active_sessions": active_list,
    }
    if scope != "stats":
        payload["daily_activity"] = daily_history
        payload["games"] = stats.get("games", {})
    return jsonify(payload)


@app.route("/api/stats/reset", methods=["POST"])
def api_reset_stats():
    if request.data:
        data, err_resp = _get_json_dict()
        if err_resp:
            return err_resp
    else:
        data = {}
    game_key = data.get("game_key")
    if game_key is not None and not isinstance(game_key, str):
        return jsonify({"ok": False, "error": "Invalid game_key"}), 400
    with STATS_LOCK:
        if game_key:
            stats = load_stats()
            games_map = stats.get("games", {})
            if game_key in games_map:
                removed_game = games_map.pop(game_key)
                removed_sys = removed_game.get("system")
                removed_daily = removed_game.get("daily", {}) if isinstance(removed_game.get("daily"), dict) else {}
                old_recent = stats.get("recent_sessions", [])
                kept_recent = [r for r in old_recent if r.get("game_key") != game_key]
                removed_recent_counts = {}
                for r in old_recent:
                    if r.get("game_key") == game_key:
                        ts = r.get("started_at")
                        if ts:
                            dk = time.strftime("%Y-%m-%d", time.localtime(ts))
                            removed_recent_counts[dk] = removed_recent_counts.get(dk, 0) + 1
                stats["recent_sessions"] = kept_recent

                new_systems = {}
                new_daily = {}
                total_sec = 0
                total_sess = 0
                max_last = 0
                for g in games_map.values():
                    sys_id = g.get("system")
                    p_cnt = g.get("play_count", 0)
                    p_sec = g.get("play_time_seconds", 0)
                    total_sec += p_sec
                    total_sess += p_cnt
                    max_last = max(max_last, g.get("last_played", 0))
                    if sys_id:
                        s_stat = new_systems.setdefault(sys_id, {"play_count": 0, "play_time_seconds": 0})
                        s_stat["play_count"] += p_cnt
                        s_stat["play_time_seconds"] += p_sec
                    g_daily = g.get("daily", {})
                    if isinstance(g_daily, dict):
                        for d_key, d_sec in g_daily.items():
                            d_sec_int = int(d_sec or 0)
                            if d_sec_int <= 0:
                                continue
                            day_entry = new_daily.setdefault(d_key, {
                                "play_time_seconds": 0,
                                "play_count": 0,
                                "systems": {},
                            })
                            day_entry["play_time_seconds"] += d_sec_int
                            if sys_id:
                                day_entry["systems"][sys_id] = day_entry["systems"].get(sys_id, 0) + d_sec_int

                # Carry forward play_count per remaining day without letting it drop below 0
                old_daily = stats.get("daily_activity", {})
                for d_key, day_entry in new_daily.items():
                    prev_count = int((old_daily.get(d_key) or {}).get("play_count", 0))
                    sub_count = removed_recent_counts.get(d_key, 0)
                    if sub_count == 0 and removed_sys and int(removed_daily.get(d_key, 0) or 0) > 0:
                        sub_count = 1
                    day_entry["play_count"] = max(1, prev_count - sub_count)

                stats["daily_activity"] = new_daily
                stats["systems"] = new_systems
                stats["summary"] = {
                    "total_play_time_seconds": total_sec,
                    "total_sessions": total_sess,
                    "last_played": max_last,
                }
                save_stats(stats)
                return jsonify({"ok": True, "message": f"Reset stats for {game_key}"})
            return jsonify({"ok": False, "error": "Game not found in stats"}), 404
        else:
            save_stats(_empty_stats())
            return jsonify({"ok": True, "message": "All play stats have been reset."})



def generate_title_candidates(title: str) -> list:
    """Generate progressive title variations to maximize SteamGridDB hit rate."""
    candidates = []
    cleaned = title.strip()
    if cleaned:
        candidates.append(cleaned)

    # Subtitle separation (e.g. 'Metroid Prime 2 - Echoes' -> 'Metroid Prime 2')
    for sep in (" - ", " : ", " – ", ": "):
        if sep in cleaned:
            base = cleaned.split(sep)[0].strip()
            if base and base not in candidates:
                candidates.append(base)

    # Disc, version, edition markers (e.g. 'Resident Evil 2 (Disc 1)' -> 'Resident Evil 2')
    disc_parts = re.split(r"(?i)\b(?:disc|disk|cd|side)\s*\d+", cleaned, maxsplit=1)
    disc_cleaned = disc_parts[0].rstrip(" ([{:-_").strip() if disc_parts else cleaned
    ver_parts = re.split(r"(?i)\b(?:v\d+(?:\.\d+)?|version\s*\d+|edition|remastered|anthology)\b", disc_cleaned, maxsplit=1)
    disc_cleaned = ver_parts[0].rstrip(" ([{:-_").strip() if ver_parts else disc_cleaned
    if disc_cleaned and disc_cleaned not in candidates:
        candidates.append(disc_cleaned)

    # Roman numerals normalization
    roman_map = [
        (r"\bVIII\b", "8"), (r"\bVII\b", "7"), (r"\bVI\b", "6"),
        (r"\bIV\b", "4"), (r"\bV\b", "5"), (r"\bIII\b", "3"),
        (r"\bII\b", "2"), (r"\bIX\b", "9"), (r"\bX\b", "10")
    ]
    for c in list(candidates):
        alt = c
        for r_pat, arabic in roman_map:
            alt = re.sub(r_pat, arabic, alt, flags=re.IGNORECASE)
        alt = " ".join(alt.split())
        if alt and alt not in candidates:
            candidates.append(alt)

    return candidates


def _download_image_bytes(image_url: str, max_bytes: int = 15 * 1024 * 1024, timeout: int = 15, session=None) -> bytes | None:
    """Stream an image from a validated SteamGridDB URL with redirect checks and size cap."""
    getter = session.get if session is not None else requests.get
    current_url = _validate_steamgriddb_url(image_url)
    for _ in range(4):
        if not current_url:
            return None
        with getter(current_url, timeout=timeout, stream=True, allow_redirects=False) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location")
                if not loc:
                    return None
                current_url = _validate_steamgriddb_url(urllib.parse.urljoin(current_url, loc))
                continue
            resp.raise_for_status()
            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise ValueError("Image download exceeded maximum allowed size")
            return bytes(buf)
    return None


def _remove_stale_cover_variants(covers_dir: Path, key: str, keep_name: str):
    """Remove old cover extensions for key only after the new cover has been written."""
    for old_ext in (".jpg", ".jpeg", ".png"):
        old_safe = secure_filename(f"{key}{old_ext}")
        if not old_safe or old_safe == keep_name:
            continue
        old_file = (covers_dir / old_safe).resolve()
        if os.path.commonpath([str(covers_dir), str(old_file)]) == str(covers_dir) and old_file.is_file():
            try:
                old_file.unlink()
            except OSError:
                pass


def fetch_one_cover(api_key: str, title: str, key: str, session=None) -> bool:
    headers = {"Authorization": f"Bearer {api_key}"}
    candidates = generate_title_candidates(title)
    owns_session = session is None
    sess = session if session is not None else requests.Session()
    tried_game_ids = set()

    try:
        for cand in candidates:
            try:
                search_url = f"https://www.steamgriddb.com/api/v2/search/autocomplete/{requests.utils.quote(cand)}"
                r = sess.get(search_url, headers=headers, timeout=10)
                r.raise_for_status()
                results = r.json().get("data", [])
                if not results:
                    continue
                game_id = results[0]["id"]
                if game_id in tried_game_ids:
                    continue
                tried_game_ids.add(game_id)

                # Prioritize 600x900 / 342x482 / 660x930 portrait box-art and exclude humor / nsfw
                grids_url = f"https://www.steamgriddb.com/api/v2/grids/game/{game_id}?dimensions=600x900,342x482,660x930&nsfw=false&humor=false"
                r = sess.get(grids_url, headers=headers, timeout=10)
                r.raise_for_status()
                grids = r.json().get("data", [])
                if not grids:
                    # Fallback to any dimensions without humor/nsfw
                    fallback_url = f"https://www.steamgriddb.com/api/v2/grids/game/{game_id}?nsfw=false&humor=false"
                    r = sess.get(fallback_url, headers=headers, timeout=10)
                    r.raise_for_status()
                    grids = r.json().get("data", [])

                if not grids:
                    continue

                image_url = grids[0].get("url")
                img_bytes = _download_image_bytes(image_url, session=sess)
                if not img_bytes:
                    continue

                safe_name = secure_filename(f"{key}.jpg")
                if not safe_name:
                    continue

                covers_dir = COVERS_DIR.resolve()
                out_path = (covers_dir / safe_name).resolve()
                if os.path.commonpath([str(covers_dir), str(out_path)]) != str(covers_dir):
                    return False

                if compress_and_save_image(img_bytes, str(out_path)):
                    _remove_stale_cover_variants(covers_dir, key, safe_name)
                    return True
            except Exception:
                continue
    finally:
        if owns_session:
            sess.close()

    return False


@app.route("/api/fetch_cover_single", methods=["POST"])
def api_fetch_cover_single():
    data, err_resp = _get_json_dict()
    if err_resp:
        return err_resp
    system = data.get("system")
    filename = data.get("filename")
    query = str(data.get("query") or "").strip()

    if not isinstance(system, str) or not isinstance(filename, str) or not system or not filename:
        return jsonify({"ok": False, "error": "Unknown system or filename"}), 400

    config = load_config()
    api_key = config.get("steamgriddb", {}).get("api_key", "")
    if not api_key or api_key == "YOUR_API_KEY_HERE":
        return jsonify({"ok": False, "error": "No SteamGridDB API key set in settings."}), 400

    systems_map = config.get("systems")
    if not isinstance(systems_map, dict) or system not in systems_map:
        return jsonify({"ok": False, "error": "Unknown system or filename"}), 400

    lookup = get_game_lookup()
    if f"{system}:{filename}" not in lookup:
        return jsonify({"ok": False, "error": "Game not found in library cache"}), 404

    key = safe_key(system, filename)
    title = query if query else clean_title(filename)
    success = fetch_one_cover(api_key, title, key)

    if not success:
        return jsonify({"ok": False, "error": f"No cover found on SteamGridDB for '{title}'"}), 404

    cover_url = f"/static/covers/{key}.jpg"
    with LIBRARY_LOCK:
        library = load_cached_library()
        if system in library:
            library[system]["games"] = [
                (dict(game, cover=cover_url) if game.get("filename") == filename else game)
                for game in library[system].get("games", [])
            ]
            save_library_cache(library)

    return jsonify({"ok": True, "cover": cover_url})


@app.route("/api/search_covers", methods=["POST"])
def api_search_covers():
    data, err_resp = _get_json_dict()
    if err_resp:
        return err_resp
    query = str(data.get("query") or "").strip()
    filename = data.get("filename")

    if not query and isinstance(filename, str) and filename:
        query = clean_title(filename)

    config = load_config()
    api_key = config.get("steamgriddb", {}).get("api_key", "")
    if not api_key or api_key == "YOUR_API_KEY_HERE":
        return jsonify({"ok": False, "error": "No SteamGridDB API key set in settings."}), 400

    headers = {"Authorization": f"Bearer {api_key}"}
    candidates = generate_title_candidates(query)

    game_matches = []
    grids_found = []
    with requests.Session() as sess:
        for cand in candidates:
            try:
                search_url = f"https://www.steamgriddb.com/api/v2/search/autocomplete/{requests.utils.quote(cand)}"
                r = sess.get(search_url, headers=headers, timeout=8)
                if r.ok:
                    items = r.json().get("data", [])
                    for g in items:
                        if not any(m["id"] == g["id"] for m in game_matches):
                            game_matches.append(g)
                if len(game_matches) >= 3:
                    break
            except Exception:
                pass

        if not game_matches:
            return jsonify({"ok": False, "error": f"No games found on SteamGridDB for '{query}'"}), 404

        # Get vertical portrait box-art grids for the matched games
        for g in game_matches[:3]:
            try:
                g_id = g["id"]
                grids_url = f"https://www.steamgriddb.com/api/v2/grids/game/{g_id}?dimensions=600x900,342x482,660x930&nsfw=false&humor=false"
                r = sess.get(grids_url, headers=headers, timeout=8)
                if r.ok:
                    items = r.json().get("data", [])
                    for item in items:
                        grids_found.append({
                            "id": item.get("id"),
                            "game_title": g.get("name"),
                            "thumb": item.get("thumb") or item.get("url"),
                            "url": item.get("url"),
                            "width": item.get("width"),
                            "height": item.get("height"),
                            "author": item.get("author", {}).get("name", "") if isinstance(item.get("author"), dict) else "",
                        })
                        if len(grids_found) >= 16:
                            break
                if len(grids_found) >= 12:
                    break
            except Exception:
                pass

        if not grids_found:
            # Fallback to any dimensions
            try:
                g_id = game_matches[0]["id"]
                fallback_url = f"https://www.steamgriddb.com/api/v2/grids/game/{g_id}?nsfw=false&humor=false"
                r = sess.get(fallback_url, headers=headers, timeout=8)
                if r.ok:
                    for item in r.json().get("data", [])[:12]:
                        grids_found.append({
                            "id": item.get("id"),
                            "game_title": game_matches[0].get("name"),
                            "thumb": item.get("thumb") or item.get("url"),
                            "url": item.get("url"),
                            "width": item.get("width"),
                            "height": item.get("height"),
                            "author": item.get("author", {}).get("name", "") if isinstance(item.get("author"), dict) else "",
                        })
            except Exception:
                pass

    return jsonify({"ok": True, "query": query, "games": game_matches[:3], "grids": grids_found})


@app.route("/api/apply_cover", methods=["POST"])
def api_apply_cover():
    data, err_resp = _get_json_dict()
    if err_resp:
        return err_resp
    system = data.get("system")
    filename = data.get("filename")
    image_url = data.get("image_url")

    if not isinstance(system, str) or not isinstance(filename, str) or not isinstance(image_url, str) or not system or not filename or not image_url:
        return jsonify({"ok": False, "error": "Missing system, filename, or image_url"}), 400

    config = load_config()
    systems_map = config.get("systems")
    if not isinstance(systems_map, dict) or system not in systems_map:
        return jsonify({"ok": False, "error": "Unknown system"}), 400

    lookup = get_game_lookup()
    if f"{system}:{filename}" not in lookup:
        return jsonify({"ok": False, "error": "Game not found in library cache"}), 404

    try:
        safe_url = _validate_steamgriddb_url(image_url)
        if not safe_url:
            return jsonify({"ok": False, "error": "Only valid SteamGridDB image URLs are permitted"}), 400

        img_bytes = _download_image_bytes(safe_url)
        if not img_bytes:
            return jsonify({"ok": False, "error": "Only valid SteamGridDB image URLs are permitted"}), 400

        key = safe_key(system, filename)
        safe_name = secure_filename(f"{key}.jpg")
        if not safe_name:
            return jsonify({"ok": False, "error": "Invalid filename"}), 400

        covers_dir = COVERS_DIR.resolve()
        out_path = (covers_dir / safe_name).resolve()
        if os.path.commonpath([str(covers_dir), str(out_path)]) != str(covers_dir):
            return jsonify({"ok": False, "error": "Directory traversal detected"}), 400

        if not compress_and_save_image(img_bytes, str(out_path)):
            return jsonify({"ok": False, "error": "Failed to process and save image"}), 500
        _remove_stale_cover_variants(covers_dir, key, safe_name)

        cover_url = f"/static/covers/{key}.jpg"
        with LIBRARY_LOCK:
            library = load_cached_library()
            if system in library:
                library[system]["games"] = [
                    (dict(game, cover=cover_url) if game.get("filename") == filename else game)
                    for game in library[system].get("games", [])
                ]
                save_library_cache(library)

        return jsonify({"ok": True, "cover": cover_url})
    except requests.RequestException:
        return jsonify({"ok": False, "error": "Failed to download image from SteamGridDB."}), 502
    except ValueError as ve:
        logging.warning(f"Cover download rejected: {ve}")
        return jsonify({"ok": False, "error": "Cover image rejected or exceeded maximum allowed size."}), 400
    except Exception:
        return jsonify({"ok": False, "error": "Failed to apply cover image."}), 500


@app.route("/api/fetch_covers", methods=["POST"])
def api_fetch_covers():
    config = load_config()
    api_key = config.get("steamgriddb", {}).get("api_key", "")
    if not api_key or api_key == "YOUR_API_KEY_HERE":
        return jsonify({"ok": False, "error": "No SteamGridDB API key set in settings."}), 400

    if request.data:
        data, err_resp = _get_json_dict()
        if err_resp:
            return err_resp
    else:
        data = {}
    target_system = str(data.get("system") or "").strip()
    overwrite = bool(data.get("overwrite", False))

    if not _batch_cover_lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": "A batch cover fetch is already running."}), 409

    try:
        # Snapshot targets under lock so network I/O never blocks or overwrites concurrent updates
        targets = []
        skipped = 0
        with LIBRARY_LOCK:
            library = load_cached_library()
            for sys_id, sys_data in library.items():
                if target_system and target_system != "all" and sys_id != target_system:
                    continue
                for game in sys_data.get("games", []):
                    if game.get("cover") and not overwrite:
                        skipped += 1
                        continue
                    targets.append((sys_id, game.get("filename", ""), game.get("title", ""), game.get("key", "")))

        fetched, failed = 0, 0
        updated_covers = {}
        with requests.Session() as sess:
            for sys_id, filename, title, raw_key in targets:
                safe_key_name = secure_filename(raw_key)
                if not safe_key_name:
                    failed += 1
                    continue
                if fetch_one_cover(api_key, title, safe_key_name, session=sess):
                    updated_covers[(sys_id, filename)] = f"/static/covers/{safe_key_name}.jpg"
                    fetched += 1
                else:
                    failed += 1

        if updated_covers:
            with LIBRARY_LOCK:
                current_library = load_cached_library()
                for sys_id, sys_data in current_library.items():
                    sys_games = sys_data.get("games", [])
                    if any((sys_id, g.get("filename", "")) in updated_covers for g in sys_games):
                        sys_data["games"] = [
                            (dict(g, cover=updated_covers[(sys_id, g.get("filename", ""))]) if (sys_id, g.get("filename", "")) in updated_covers else g)
                            for g in sys_games
                        ]
                save_library_cache(current_library)

        return jsonify({"ok": True, "fetched": fetched, "skipped": skipped, "failed": failed})
    finally:
        _batch_cover_lock.release()


@app.route("/api/config", methods=["GET"])
def api_get_config():
    try:
        with CONFIG_LOCK:
            raw_yaml = CONFIG_PATH.read_text(encoding="utf-8") if CONFIG_PATH.exists() else ""
        parsed = resilient_yaml_load(raw_yaml) if raw_yaml else {}
        systems_order = list(parsed.get("systems", {}).keys()) if isinstance(parsed, dict) and isinstance(parsed.get("systems"), dict) else []
        return jsonify({"ok": True, "raw_yaml": raw_yaml, "config": parsed, "systems_order": systems_order})
    except Exception:
        return jsonify({"ok": False, "error": "Failed to read configuration."}), 500


@app.route("/api/config", methods=["POST"])
def api_save_config():
    global _library_cache, _config_cache, _config_mtime_ns
    try:
        data, err_resp = _get_json_dict()
        if err_resp:
            return err_resp
        raw_yaml = data.get("raw_yaml")
        if raw_yaml is not None and not isinstance(raw_yaml, str):
            return jsonify({"ok": False, "error": "raw_yaml must be a string."}), 400
        if not raw_yaml and "config" in data:
            if not isinstance(data["config"], dict):
                return jsonify({"ok": False, "error": "config must be an object."}), 400
            raw_yaml = yaml.dump(data["config"], sort_keys=False)
        raw_yaml = raw_yaml or ""

        parsed = resilient_yaml_load(raw_yaml)
        if not isinstance(parsed, dict) or "systems" not in parsed:
            return jsonify({"ok": False, "error": "Invalid configuration: 'systems' block is required."}), 400

        systems = parsed.get("systems")
        if not isinstance(systems, dict) or not systems:
            return jsonify({"ok": False, "error": "Configuration must define at least one console under 'systems'."}), 400

        errors = []
        for sys_id, sys_cfg in systems.items():
            if not isinstance(sys_cfg, dict):
                errors.append(f"Console '{sys_id}' configuration must be a mapping.")
                continue
            name = sys_cfg.get("name", sys_id)
            folder = sys_cfg.get("folder")
            if not folder:
                errors.append(f"Console '{name}': ROM folder path is required.")
            elif not isinstance(folder, (str, list)):
                errors.append(f"Console '{name}': Folder path must be a string or list of paths.")
            else:
                f_list = [folder] if isinstance(folder, str) else folder
                if not f_list:
                    errors.append(f"Console '{name}': ROM folder path is required.")
                for f_item in f_list:
                    if not isinstance(f_item, str) or not f_item.strip() or "\0" in f_item:
                        errors.append(f"Console '{name}': Invalid folder path.")
                        break
            command = sys_cfg.get("command")
            if not isinstance(command, str) or not command.strip():
                errors.append(f"Console '{name}': Emulator launch command is required.")
            elif "{rom}" not in command:
                errors.append(f"Console '{name}': Emulator command must include the '{{rom}}' token.")
            exts = sys_cfg.get("extensions")
            if not isinstance(exts, list) or not exts or not all(isinstance(e, str) and e.strip() for e in exts):
                errors.append(f"Console '{name}': At least one allowed file extension is required (list of strings).")

        if errors:
            return jsonify({"ok": False, "error": "Validation failed", "errors": errors}), 400

        with CONFIG_LOCK:
            _atomic_write_text(CONFIG_PATH, raw_yaml)
            _config_cache = None
            _config_mtime_ns = 0
        with LIBRARY_LOCK:
            _library_cache = None
            library = scan_library()
            save_library_cache(library)
        systems_order = list(systems.keys())
        logging.info("Saved updated config.yaml and refreshed library")
        return jsonify({"ok": True, "config": parsed, "raw_yaml": raw_yaml, "library": library, "systems_order": systems_order})
    except Exception:
        return jsonify({"ok": False, "error": "Invalid YAML configuration syntax."}), 400


@app.route("/api/logs", methods=["GET"])
def api_logs():
    lines_limit = request.args.get("lines", default=100, type=int)
    lines_limit = max(10, min(lines_limit, 250))
    filter_query = (request.args.get("filter") or "").strip().lower()

    logs = []
    source = "memory"

    # Attempt to fetch from systemd journal if running as romcat.service on Linux
    if os.name != "nt" and shutil.which("journalctl"):
        try:
            fetch_n = 250 if filter_query else lines_limit
            cmd = ["journalctl", "--user", "-u", "romcat.service", "-n", str(fetch_n), "--no-pager"]
            if _journal_clear_since is not None:
                cmd.extend(["--since", f"@{int(_journal_clear_since)}"])
            proc = subprocess.run(
                cmd,
                check=False,
                capture_output=True,
                text=True,
                timeout=2,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                journal_lines = [line for line in proc.stdout.splitlines() if line.strip() and not line.startswith("-- Logs begin") and not line.startswith("-- No entries --")]
                if journal_lines:
                    logs = journal_lines
                    source = "systemd"
            elif proc.returncode == 0 and _journal_clear_since is not None:
                source = "systemd"
        except Exception:
            pass

    # Fall back to in-memory buffer if journalctl is unavailable (standalone app, container, etc.)
    if not logs and source != "systemd":
        logs = list(LOG_BUFFER)
        source = "memory"

    if filter_query:
        logs = [line for line in logs if filter_query in line.lower()]
    logs = logs[-lines_limit:]

    return jsonify({
        "ok": True,
        "logs": logs,
        "count": len(logs),
        "source": source,
    })


@app.route("/api/logs/clear", methods=["POST"])
def api_logs_clear():
    global _journal_clear_since
    LOG_BUFFER.clear()
    _journal_clear_since = time.time()
    return jsonify({"ok": True})


def parse_version(v_str: str) -> tuple:
    """Parse semver-like tag into ((major, minor, patch, ...), is_final_release)."""
    clean = str(v_str or "").strip().lstrip("vV")
    if not clean:
        return ((0,), True)
    base_and_build = clean.split("+", 1)[0]
    if "-" in base_and_build:
        core_part, _pre_part = base_and_build.split("-", 1)
        is_final = False
    else:
        core_part = base_and_build
        is_final = True
    parts = []
    for chunk in core_part.split("."):
        m = re.match(r"^(\d+)", chunk.strip())
        parts.append(int(m.group(1)) if m else 0)
    return (tuple(parts), is_final)


def _is_newer_version(candidate: str, current: str) -> bool:
    cand_core, cand_final = parse_version(candidate)
    curr_core, curr_final = parse_version(current)
    max_len = max(len(cand_core), len(curr_core))
    cand_pad = cand_core + (0,) * (max_len - len(cand_core))
    curr_pad = curr_core + (0,) * (max_len - len(curr_core))
    if cand_pad != curr_pad:
        return cand_pad > curr_pad
    return cand_final and not curr_final


def get_update_status(force: bool = False) -> dict:
    now = time.time()
    cached = {}
    with UPDATE_LOCK:
        if UPDATE_CACHE_PATH.exists():
            try:
                loaded = json.loads(UPDATE_CACHE_PATH.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cached = loaded
            except Exception:
                cached = {}

        last_checked = cached.get("last_checked", 0)
        # Valid cache within the 1-hour interval and matching current version
        if not force and (now - last_checked < UPDATE_CHECK_INTERVAL_SECONDS) and ("has_update" in cached) and (cached.get("current_version") == __version__):
            return cached

    # Query GitHub API outside lock
    try:
        resp = requests.get(
            "https://api.github.com/repos/PlasmaDrifter/Emulator-Web-Catelog/releases/latest",
            headers={"User-Agent": f"ROMCat/{__version__}"},
            timeout=5,
        )
        if resp.status_code == 200:
            rel = resp.json()
            tag = rel.get("tag_name", "")
            release_url = rel.get("html_url") or "https://github.com/PlasmaDrifter/Emulator-Web-Catelog/releases"
            has_update = _is_newer_version(tag, __version__) if tag else False
            result = {
                "ok": True,
                "has_update": has_update,
                "latest_version": tag,
                "current_version": __version__,
                "release_url": release_url,
                "last_checked": now,
            }
            with UPDATE_LOCK:
                try:
                    _atomic_write_text(UPDATE_CACHE_PATH, json.dumps(result, indent=2))
                except OSError:
                    pass
            return result
    except Exception as e:
        logging.debug(f"Update check failed: {e}")

    if cached and "has_update" in cached:
        return cached

    return {
        "ok": True,
        "has_update": False,
        "latest_version": f"v{__version__}",
        "current_version": __version__,
        "release_url": "https://github.com/PlasmaDrifter/Emulator-Web-Catelog/releases",
        "last_checked": now,
    }


@app.route("/api/status", methods=["GET"])
def api_status():
    return jsonify({
        "ok": True,
        "status": "ok",
        "version": __version__,
    })


@app.route("/api/check_update", methods=["GET"])
@app.route("/api/check-update", methods=["GET"])
def api_check_update():
    target = request.args.get("target")
    if target:
        if not _is_valid_release_tag(target):
            return jsonify({"ok": False, "error": "Invalid version tag format"}), 400
        clean_t = target.strip()
        return jsonify({
            "ok": True,
            "has_update": _is_newer_version(clean_t, __version__),
            "latest_version": clean_t,
            "current_version": __version__,
            "release_url": f"https://github.com/PlasmaDrifter/Emulator-Web-Catelog/releases/tag/{urllib.parse.quote(clean_t, safe='')}",
            "last_checked": time.time(),
        })
    force = request.args.get("force", "").lower() == "true"
    status = get_update_status(force=force)
    return jsonify(status)


def _safe_extract_tar(tar: tarfile.TarFile, extracted_dir: str):
    """Safely extract tar archive, enforcing data filter or manual traversal/link checks."""
    if hasattr(tarfile, "data_filter"):
        tar.extractall(path=extracted_dir, filter="data")
        return
    base_abs = os.path.abspath(extracted_dir)
    members = tar.getmembers()
    for member in members:
        if member.issym() or member.islnk() or member.isdev():
            raise RuntimeError(f"Security error: unsupported link/device in {member.name}")
        dest_path = os.path.abspath(os.path.join(base_abs, member.name))
        if os.path.commonpath([base_abs, dest_path]) != base_abs:
            raise RuntimeError(f"Security error: path traversal in {member.name}")
    tar.extractall(path=extracted_dir, members=members)


def _stream_download_to_file(url: str, dest_path: str, timeout: int = 60, max_bytes: int = 250 * 1024 * 1024):
    """Stream an HTTPS release archive download to disk with a maximum size cap."""
    with requests.get(url, headers={"User-Agent": f"ROMCat/{__version__}"}, timeout=timeout, stream=True) as resp:
        if resp.status_code != 200:
            raise RuntimeError(f"Release archive was not found on GitHub (HTTP {resp.status_code})")
        total = 0
        with open(dest_path, "wb") as f_out:
            for chunk in resp.iter_content(chunk_size=131072):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise RuntimeError("Downloaded archive exceeded maximum allowed size.")
                f_out.write(chunk)


def apply_self_update(target_tag: str = "") -> dict:
    """
    Dual-mode updater:
    1. If .git directory exists, run git pull --ff-only.
    2. Otherwise, download release archive via HTTPS and extract safely into BASE_DIR.
    """
    if target_tag and not _is_valid_release_tag(target_tag):
        raise ValueError("Invalid target release tag format.")

    allow_sim = os.environ.get("ROMCAT_ALLOW_UPDATE_SIM") == "1"
    repo_dir = BASE_DIR
    with UPDATE_LOCK:
        try:
            UPDATE_CACHE_PATH.unlink(missing_ok=True)
        except OSError:
            pass
    is_git = (repo_dir / ".git").is_dir()

    if is_git:
        # Only fail/block on tracked modifications; untracked notes/configs do not conflict with pull
        status_check = subprocess.run(
            ["git", "status", "--porcelain", "-uno"],
            check=False, cwd=str(repo_dir), capture_output=True, text=True, timeout=15,
        )
        if status_check.stdout.strip():
            if allow_sim:
                raw_ver = target_tag.lstrip("vV") if target_tag and _is_valid_release_tag(target_tag) else __version__
                new_ver = raw_ver if re.match(r"^\d+\.\d+\.\d+$", raw_ver) else __version__
                server_file = repo_dir / "app.py"
                content = server_file.read_text(encoding="utf-8")
                content = re.sub(r'__version__ = "[^"]+"', f'__version__ = "{new_ver}"', content, count=1)
                _atomic_write_text(server_file, content)
                return {"mode": "git-dev", "message": f"Updated to {new_ver} (development simulation mode)", "tag": new_ver}
            raise RuntimeError("Local tracked files have uncommitted changes. Commit or stash them before updating.")

        # Attempt standard fast-forward pull first
        res = subprocess.run(
            ["git", "pull", "--ff-only"],
            check=False, cwd=str(repo_dir), capture_output=True, text=True, timeout=60,
        )
        if res.returncode == 0:
            return {"mode": "git", "message": "Updated via git pull", "tag": target_tag or "latest"}

        branch_proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            check=False, cwd=str(repo_dir), capture_output=True, text=True, timeout=15,
        )
        current_branch = branch_proc.stdout.strip()
        if not current_branch or current_branch == "HEAD":
            raise RuntimeError("Repository is in detached HEAD state; checkout a branch before updating.")

        # Fast-forward failed (e.g. upstream history was rewritten); tracked working tree was verified clean above
        logging.warning("git pull --ff-only failed; attempting git fetch and reset to remote branch")
        fetch_res = subprocess.run(
            ["git", "fetch", "--prune", "--tags", "origin"],
            check=False, cwd=str(repo_dir), capture_output=True, text=True, timeout=60,
        )
        if fetch_res.returncode != 0:
            err_msg = fetch_res.stderr.strip() or fetch_res.stdout.strip()
            raise RuntimeError(f"Git fetch failed: {err_msg}")

        reset_res = subprocess.run(
            ["git", "reset", "--hard", f"origin/{current_branch}"],
            check=False, cwd=str(repo_dir), capture_output=True, text=True, timeout=60,
        )
        if reset_res.returncode != 0:
            err_msg = reset_res.stderr.strip() or reset_res.stdout.strip()
            raise RuntimeError(f"Git reset to origin/{current_branch} failed: {err_msg}")

        return {"mode": "git-reset", "message": f"Updated and synchronized to origin/{current_branch}", "tag": target_tag or "latest"}

    # Standalone archive download
    if not target_tag:
        info = get_update_status(force=True)
        target_tag = info.get("latest_version")
        if not target_tag or not _is_valid_release_tag(target_tag):
            raise RuntimeError("Could not determine valid latest release tag from GitHub.")

    if allow_sim and not getattr(sys, "frozen", False):
        raw_ver = target_tag.lstrip("vV")
        new_ver = raw_ver if re.match(r"^\d+\.\d+\.\d+$", raw_ver) else __version__
        server_file = BASE_DIR / "app.py"
        if server_file.is_file():
            content = server_file.read_text(encoding="utf-8")
            content = re.sub(r'__version__ = "[^"]+"', f'__version__ = "{new_ver}"', content, count=1)
            _atomic_write_text(server_file, content)
            return {"mode": "archive-sim", "message": f"Updated to {new_ver} (simulated update)", "tag": new_ver}

    clean_tag = target_tag if target_tag.startswith("v") else f"v{target_tag}"
    encoded_tag = urllib.parse.quote(clean_tag, safe="")

    if getattr(sys, "frozen", False):
        target_exe = Path(sys.executable).resolve()
        temp_backup = target_exe.with_suffix(".old")
        with tempfile.TemporaryDirectory() as tmp_dir:
            extracted_dir = os.path.join(tmp_dir, "extracted")
            os.makedirs(extracted_dir, exist_ok=True)
            if os.name == "nt":
                binary_archive_url = f"https://github.com/PlasmaDrifter/Emulator-Web-Catelog/releases/download/{encoded_tag}/ROMCat-{encoded_tag}-windows-x64.zip"
                archive_file = os.path.join(tmp_dir, "release.zip")
                _stream_download_to_file(binary_archive_url, archive_file, timeout=60)
                with zipfile.ZipFile(archive_file, "r") as zf:
                    exe_member = next((m for m in zf.namelist() if Path(m).name == "ROMCat.exe"), None)
                    if not exe_member:
                        raise RuntimeError("Downloaded archive did not contain ROMCat.exe.")
                    new_exe = os.path.join(extracted_dir, "ROMCat.exe")
                    with zf.open(exe_member) as src_f, open(new_exe, "wb") as dst_f:
                        shutil.copyfileobj(src_f, dst_f)
            else:
                binary_archive_url = f"https://github.com/PlasmaDrifter/Emulator-Web-Catelog/releases/download/{encoded_tag}/ROMCat-{encoded_tag}-linux-x86_64.tar.gz"
                archive_file = os.path.join(tmp_dir, "release.tar.gz")
                _stream_download_to_file(binary_archive_url, archive_file, timeout=60)
                with tarfile.open(archive_file, "r:gz") as tar:
                    _safe_extract_tar(tar, extracted_dir)
                new_exe = os.path.join(extracted_dir, "ROMCat")
                if not os.path.exists(new_exe):
                    raise RuntimeError("Downloaded archive did not contain ROMCat binary.")

            moved_backup = False
            try:
                target_exe.rename(temp_backup)
                moved_backup = True
            except OSError:
                target_exe.unlink(missing_ok=True)

            try:
                shutil.copy2(new_exe, target_exe)
                if os.name != "nt":
                    os.chmod(target_exe, 0o755)
            except Exception:
                if moved_backup and temp_backup.exists():
                    try:
                        temp_backup.rename(target_exe)
                    except OSError:
                        pass
                raise
            if moved_backup:
                try:
                    temp_backup.unlink(missing_ok=True)
                except OSError:
                    pass

            return {"mode": "standalone-binary", "message": f"Updated standalone binary to {target_tag}", "tag": target_tag}

    archive_url = f"https://github.com/PlasmaDrifter/Emulator-Web-Catelog/archive/refs/tags/{encoded_tag}.tar.gz"

    with tempfile.TemporaryDirectory() as tmp_dir:
        archive_file = os.path.join(tmp_dir, "release.tar.gz")
        extracted_dir = os.path.join(tmp_dir, "extracted")
        os.makedirs(extracted_dir, exist_ok=True)

        _stream_download_to_file(archive_url, archive_file, timeout=60)

        with tarfile.open(archive_file, "r:gz") as tar:
            _safe_extract_tar(tar, extracted_dir)

        subdirs = [
            os.path.join(extracted_dir, d)
            for d in os.listdir(extracted_dir)
            if os.path.isdir(os.path.join(extracted_dir, d))
        ]
        source_root = subdirs[0] if subdirs else extracted_dir

        for item in os.listdir(source_root):
            src = os.path.join(source_root, item)
            dst = os.path.join(str(BASE_DIR), item)
            if os.path.isdir(src):
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dst)

        return {"mode": "archive", "message": f"Updated to {target_tag} from archive", "tag": target_tag}


def trigger_server_restart():
    """Restarts the running server in-place or via systemd on a background thread."""
    def _restart():
        time.sleep(1.0)
        has_port_arg = any(a == "--port" or a.startswith("--port=") for a in sys.argv)
        is_service = (not has_port_arg and os.environ.get("PORT", "8420") == "8420" and "test" not in str(BASE_DIR).lower() and not getattr(sys, "frozen", False))
        if is_service and os.name != "nt" and shutil.which("systemctl"):
            try:
                check = subprocess.run(
                    ["systemctl", "--user", "is-active", "romcat.service"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=2,
                )
                if check.returncode == 0 and "active" in check.stdout:
                    subprocess.run(["systemctl", "--user", "restart", "romcat.service"], check=False, timeout=5)
                    return
            except Exception:
                pass

        extra_args = sys.argv[1:] if getattr(sys, "frozen", False) else sys.argv
        cmd_args = [sys.executable] + extra_args
        if not has_port_arg and "PORT" in os.environ:
            cmd_args += ["--port", str(os.environ["PORT"])]

        if os.name == "nt":
            subprocess.Popen(cmd_args, close_fds=True)
            os._exit(0)

        # Close all open file descriptors >= 3 so listening sockets are released immediately
        try:
            open_fds = [int(fd) for fd in os.listdir("/proc/self/fd") if fd.isdigit() and int(fd) >= 3]
        except Exception:
            open_fds = list(range(3, 4096))
        for fd in open_fds:
            try:
                os.close(fd)
            except OSError:
                pass

        os.execv(sys.executable, cmd_args)

    t = threading.Thread(target=_restart, daemon=True)
    t.start()


@app.route("/api/apply_update", methods=["POST"])
@app.route("/api/apply-update", methods=["POST"])
def api_apply_update():
    target = request.args.get("target")
    if not target and request.is_json:
        body = request.get_json(silent=True)
        if isinstance(body, dict):
            target = body.get("target")

    if target:
        if not _is_valid_release_tag(str(target)):
            return jsonify({"ok": False, "error": "Invalid target release tag format."}), 400
        latest_ver = str(target).strip()
    else:
        update_info = get_update_status(force=True)
        latest_ver = update_info.get("latest_version")

    try:
        result = apply_self_update(target_tag=latest_ver)
    except Exception as exc:
        logging.exception("Self-update failed")
        error_msg = "Self-update failed. Check application logs for details."
        if isinstance(exc, RuntimeError):
            err_text = str(exc)
            if "uncommitted changes" in err_text:
                error_msg = "Local tracked files have uncommitted changes. Commit or stash them before updating."
            elif "detached HEAD" in err_text:
                error_msg = "Repository is in detached HEAD state; checkout a branch before updating."
            elif "not found on GitHub" in err_text:
                error_msg = "Release archive was not found on GitHub."
            elif "exceeded maximum allowed size" in err_text:
                error_msg = "Downloaded archive exceeded maximum allowed size."
        return jsonify({"ok": False, "error": error_msg}), 500

    trigger_server_restart()
    return jsonify({
        "ok": True,
        "status": "restarting",
        "new_version": latest_ver,
        "mode": result.get("mode"),
        "message": result.get("message"),
    })


@app.route('/static/covers/<path:filename>')
def serve_covers(filename):
    clean_name = secure_filename(Path(filename).name)
    if not clean_name:
        return jsonify({"error": "Invalid filename"}), 400

    covers_resolved = str(COVERS_DIR.resolve())
    target_path = os.path.normpath(os.path.join(covers_resolved, clean_name))
    if os.path.commonpath([covers_resolved, target_path]) == covers_resolved and os.path.isfile(target_path):
        return send_from_directory(COVERS_DIR, clean_name)

    bundled_resolved = str((BUNDLE_DIR / "static" / "covers").resolve())
    bundled_target = os.path.normpath(os.path.join(bundled_resolved, clean_name))
    if os.path.commonpath([bundled_resolved, bundled_target]) == bundled_resolved and os.path.isfile(bundled_target):
        return send_from_directory(BUNDLE_DIR / "static" / "covers", clean_name)

    return jsonify({"error": "Cover not found"}), 404


_icon_file_cache = {}


@app.route('/static/icons/<path:filename>')
def serve_icons(filename):
    unquoted = urllib.parse.unquote(filename).split("?", 1)[0]
    if "\\" in unquoted or "\0" in unquoted:
        return jsonify({"error": "Icon not found"}), 404
    raw_parts = [p for p in Path(unquoted).parts if p and p not in ('.', '..')]
    if not raw_parts:
        return jsonify({"error": "Icon not found"}), 404
    clean_parts = [secure_filename(p) for p in raw_parts if secure_filename(p)]

    icons_dir = (BASE_DIR / "static" / "icons").resolve()
    bundled_icons = (BUNDLE_DIR / "static" / "icons").resolve()
    search_bases = [icons_dir] if icons_dir == bundled_icons else [icons_dir, bundled_icons]

    # 1. Direct safe path check (supports filenames with spaces and original casing)
    raw_rel = os.path.join(*raw_parts)
    for base in search_bases:
        target = safe_join(str(base), raw_rel)
        if target and os.path.isfile(target):
            return send_from_directory(base, raw_rel)

    # 2. Sanitized filename fallback
    if clean_parts:
        clean_rel = os.path.join(*clean_parts)
        for base in search_bases:
            target = safe_join(str(base), clean_rel)
            if target and os.path.isfile(target):
                return send_from_directory(base, clean_rel)

    # 3. Check memory cache (validating cached target still exists)
    base_name = raw_parts[-1]
    with ICON_CACHE_LOCK:
        cached = _icon_file_cache.get(base_name)
        if cached:
            cached_base, cached_rel = cached
            cached_full = safe_join(str(cached_base), cached_rel)
            if cached_full and os.path.isfile(cached_full):
                return send_from_directory(cached_base, cached_rel)
            _icon_file_cache.pop(base_name, None)

    # 4. Fallback: filename might be flat / legacy or differ in folder case
    for base in search_bases:
        if base.exists():
            for p in base.rglob(base_name):
                if p.is_file():
                    try:
                        rel = str(p.relative_to(base))
                        with ICON_CACHE_LOCK:
                            _icon_file_cache[base_name] = (base, rel)
                        return send_from_directory(base, rel)
                    except ValueError:
                        pass

    return jsonify({"error": "Icon not found"}), 404



@app.after_request
def add_cache_headers(response):
    if request.path.startswith('/static/covers/') or request.path.startswith('/static/icons/'):
        # Revalidate mutable user assets (ETag makes unchanged responses 304)
        response.headers['Cache-Control'] = 'public, max-age=0, must-revalidate'
    elif request.path.startswith('/static/'):
        response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
    else:
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'

    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    response.headers.setdefault('Referrer-Policy', 'same-origin')

    if request.path.startswith('/static/icons/') and request.path.lower().endswith('.svg'):
        response.headers['Content-Security-Policy'] = "sandbox; default-src 'none'; style-src 'unsafe-inline'"
    elif response.mimetype == 'text/html':
        nonce = getattr(g, 'csp_nonce', '')
        response.headers['Content-Security-Policy'] = (
            f"default-src 'self'; "
            f"script-src 'self' 'nonce-{nonce}'; "
            f"style-src 'self' 'unsafe-inline'; "
            f"img-src 'self' data: https:; "
            f"connect-src 'self'; "
            f"frame-ancestors 'self'"
        )
    return response


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="ROMcat server")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8420")), help="Port to run on")
    parser.add_argument("--host", type=str, default=os.environ.get("ROMCAT_HOST", "127.0.0.1"), help="Host interface to bind to")
    args, _ = parser.parse_known_args()
    app.run(host=args.host, port=args.port, debug=False)
