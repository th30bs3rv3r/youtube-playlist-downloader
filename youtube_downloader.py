#!/usr/bin/env python3
"""Automated YouTube video and playlist downloader powered by yt-dlp."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from xml.sax.saxutils import escape as xml_escape

try:
    import rocket_animation
except ImportError:
    rocket_animation = None  # type: ignore[assignment]

try:
    import yt_dlp
    from yt_dlp.utils import DownloadError, sanitize_filename
except ImportError:
    print(
        "Error: yt-dlp is not installed.\n"
        "Install it with: pip install -U yt-dlp",
        file=sys.stderr,
    )
    sys.exit(1)

VALID_QUALITIES = ("best", "2160", "1440", "1080", "720", "480", "360")
VALID_AUDIO_FORMATS = ("mp3", "m4a", "opus", "flac", "wav")
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.toml"
DEFAULT_SETTINGS: dict[str, Any] = {
    "output": "./downloads",
    "quality": "best",
    "audio": False,
    "audio_format": "mp3",
    "subs": False,
    "sub_langs": "en.*",
    "embed_metadata": False,
    "embed_thumbnail": False,
    "archive": None,
    "auto_resume": True,
    "rate_limit": None,
    "cookies_file": None,
    "cookies_from_browser": None,
    "player_client": None,
    "pot_server_home": None,
    "sleep_interval": 3.0,
    "max_sleep_interval": 8.0,
    "sleep_interval_requests": 1.0,
    "animation": True,
    "paper": False,
    "sync_rocket": True,
    "notify": True,
    "sound": True,
}
CONFIG_KEY_MAP = {
    "output": "output",
    "quality": "quality",
    "audio": "audio",
    "audio_format": "audio_format",
    "subs": "subs",
    "sub_langs": "sub_langs",
    "embed_metadata": "embed_metadata",
    "embed_thumbnail": "embed_thumbnail",
    "archive": "archive",
    "auto_resume": "auto_resume",
    "rate_limit": "rate_limit",
    "cookies_file": "cookies_file",
    "cookies_from_browser": "cookies_from_browser",
    "player_client": "player_client",
    "pot_server_home": "pot_server_home",
    "sleep_interval": "sleep_interval",
    "max_sleep_interval": "max_sleep_interval",
    "sleep_interval_requests": "sleep_interval_requests",
    "animation": "animation",
    "paper": "paper",
    "sync_rocket": "sync_rocket",
    "notify": "notify",
    "sound": "sound",
}
STARTER_CONFIG_TOML = """# Default settings for youtube_downloader.py
# Any CLI flag passed on the command line overrides the values below.

output = "./downloads"
quality = "best"          # best, 2160, 1440, 1080, 720, 480, 360
audio = false             # true to extract audio only
audio_format = "mp3"      # mp3, m4a, opus, flac, wav

# Subtitles & embedding
subs = false
sub_langs = "en.*"
embed_metadata = false
embed_thumbnail = false

# Optional automation paths / throttling (uncomment to enable)
# auto_resume saves a per-playlist archive.txt automatically so interrupted playlists
# skip already-downloaded videos and resume where they left off.
auto_resume = true
# archive = "archive.txt"   # set to use one shared archive file instead
# rate_limit = "5M"

# Cookies for YouTube Premium, members-only, or age-restricted videos
# Use ONLY one of the two lines below (run --list-browsers to see detected browsers):
# cookies_file = "cookies.txt"
# cookies_from_browser = "auto"      # auto (prefers firefox), firefox, edge, chrome, brave, chrome:Profile 1

# Optional YouTube extractor client override if you hit stubborn HTTP 403 errors
# (leave commented to use yt-dlp defaults with auto-detected Node/Deno JS runtime)
# player_client = "tv,mweb"

# Optional bgutil-ytdlp-pot-provider server folder (auto-detected if located next to script or in ~/)
# pot_server_home = "./bgutil-ytdlp-pot-provider/server"

# Polite pacing to avoid YouTube "Sign in to confirm you're not a bot" rate limits
sleep_interval = 3          # minimum seconds to wait between videos (0 to disable)
max_sleep_interval = 8      # randomized max seconds between videos
sleep_interval_requests = 1 # seconds to wait between HTTP metadata requests

# Terminal UI & rocket animation
animation = true
paper = false             # true for light terminal backgrounds
sync_rocket = true        # true to sync launch/climb/landing to real download progress

# Completion notifications
notify = true             # desktop toast notification when finished
sound = true              # subtle audio chime when finished
"""
_DEFERRED_LOGS: list[str] = []


class _Logger:
    """Minimal yt-dlp logger that keeps terminal output clean."""

    def __init__(self, verbose: bool = False, display: _RocketDisplay | None = None) -> None:
        self.verbose = verbose
        self.display = display
        self.messages: list[str] = []

    def debug(self, msg: str) -> None:
        if self.verbose and not msg.startswith("[debug] "):
            print(msg)

    def info(self, msg: str) -> None:
        if self.verbose:
            print(msg)

    def warning(self, msg: str) -> None:
        formatted = f"[WARN] {msg}"
        if self.display is not None:
            self.display.set_message(formatted)
            self.messages.append(formatted)
        else:
            print(f"\n{formatted}", file=sys.stderr)

    def error(self, msg: str) -> None:
        formatted = f"[ERROR] {msg}"
        if self.display is not None:
            self.display.set_message(formatted)
            self.messages.append(formatted)
        else:
            print(f"\n{formatted}", file=sys.stderr)


class _RocketDisplay:
    """Live terminal dashboard displaying the animated ASCII rocket above download progress."""

    _LANDING_DURATION = 2.4

    def __init__(
        self,
        *,
        enabled: bool,
        paper: bool = False,
        fps: float = 20.0,
        sync_progress: bool = True,
    ) -> None:
        self.enabled = enabled and rocket_animation is not None
        self.paper = paper
        self.fps = max(1.0, fps)
        self.sync_progress = sync_progress
        self._render = rocket_animation.build_renderer() if self.enabled else None
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._start_time = 0.0
        self._header = "Preparing download..."
        self._current_file = ""
        self._progress = "Waiting for stream..."
        self._message = ""
        self._stage = "idle"
        self._target_pct: float | None = None
        self._display_pct = 0.0
        self._landing_start = 0.0
        self._active = False

    def set_header(self, text: str) -> None:
        with self._lock:
            self._header = text

    def set_status(self, current_file: str | None = None, progress: str | None = None) -> None:
        with self._lock:
            if current_file is not None:
                self._current_file = current_file
            if progress is not None:
                self._progress = progress

    def set_message(self, text: str) -> None:
        with self._lock:
            self._message = text

    def set_stage(self, stage: str, pct: float | None = None) -> None:
        with self._lock:
            prev_stage = self._stage
            self._stage = stage
            if stage == "idle":
                self._target_pct = None
                self._display_pct = 0.0
            elif stage == "downloading":
                if pct is None:
                    self._target_pct = None
                else:
                    clamped = max(0.0, min(100.0, pct))
                    if prev_stage in ("idle", "landing", "landed") or self._target_pct is None or clamped < self._display_pct - 5.0:
                        self._display_pct = clamped
                    self._target_pct = clamped
            elif stage == "landing":
                if prev_stage != "landing" and prev_stage != "landed":
                    self._landing_start = time.monotonic()

    def compute_loop_time(self, now: float | None = None) -> tuple[float | None, str]:
        """Map current download stage/percentage to the rocket timeline (loop_time, label)."""
        if not self.sync_progress or rocket_animation is None:
            return None, "FREE LOOP"

        arm = rocket_animation.ARM
        lift = rocket_animation.LIFT
        burn = rocket_animation.BURN
        land = rocket_animation.LAND
        current = time.monotonic() if now is None else now

        with self._lock:
            stage = self._stage
            target_pct = self._target_pct
            if stage == "downloading" and target_pct is not None:
                self._display_pct += (target_pct - self._display_pct) * 0.25
                pct = self._display_pct
            else:
                pct = self._display_pct
            landing_start = self._landing_start

        if stage == "idle":
            return 0.0, "ON PAD"

        if stage == "downloading":
            if target_pct is None:
                return None, "ASCENT"
            if pct < 5.0:
                t = arm + (pct / 5.0) * (lift - arm)
                return t, "IGNITION"
            if pct < 95.0:
                t = lift + ((pct - 5.0) / 90.0) * 5.6
                return t, "ASCENT"
            t = 8.6 + ((pct - 95.0) / 5.0) * 0.4
            return t, "ORBIT"

        if stage == "landing":
            frac = min(1.0, max(0.0, (current - landing_start) / self._LANDING_DURATION))
            start_t = land - burn
            end_t = land + 1.6
            if frac >= 1.0:
                with self._lock:
                    self._stage = "landed"
                return end_t, "TOUCHDOWN"
            return start_t + frac * (end_t - start_t), "LANDING"

        return land + 1.6, "TOUCHDOWN"

    def render_frame(self, elapsed: float, term_cols: int | None = None, term_rows: int | None = None) -> str:
        """Build a single combined frame (rocket art + live download status)."""
        assert self._render is not None
        if term_cols is None or term_rows is None:
            size = shutil.get_terminal_size((80, 34))
            term_cols = size.columns if term_cols is None else term_cols
            term_rows = size.lines if term_rows is None else term_rows

        loop_time, phase_label = self.compute_loop_time()

        with self._lock:
            header = self._header
            current_file = self._current_file
            progress = self._progress
            message = self._message

        def _clip(line: str) -> str:
            max_len = max(10, term_cols - 2)
            return line if len(line) <= max_len else line[: max_len - 1] + "…"

        art_lines = self._render(elapsed, paper=self.paper, loop_time=loop_time).splitlines()
        art_width = len(art_lines[0]) if art_lines else 48
        status_lines = [
            "─" * min(art_width, max(10, term_cols - 2)),
            _clip(f"[{phase_label}] {header}"),
        ]
        if current_file:
            status_lines.append(_clip(f"File: {current_file}"))
        status_lines.append(_clip(progress))
        if message:
            status_lines.append(_clip(message))
        status_lines.append("[Ctrl+C to cancel]")

        # Trim only top empty sky rows if the terminal window is shorter than 28 + status lines.
        available_art_rows = term_rows - len(status_lines) - 1
        if available_art_rows < len(art_lines):
            keep = max(10, available_art_rows)
            art_lines = art_lines[-keep:]

        pad_left = " " * max(0, (min(term_cols, 80) - art_width) // 2)
        rendered_art = [pad_left + line for line in art_lines]
        rendered_status = [pad_left + line for line in status_lines]
        return "\n".join(rendered_art + rendered_status)

    def _run_loop(self) -> None:
        interval = 1.0 / self.fps
        while not self._stop_event.is_set():
            elapsed = time.monotonic() - self._start_time
            frame = self.render_frame(elapsed)
            sys.stdout.write(f"\033[H\033[J{frame}")
            sys.stdout.flush()
            self._stop_event.wait(interval)

    def __enter__(self) -> _RocketDisplay:
        if not self.enabled:
            return self
        if rocket_animation is not None:
            rocket_animation._enable_windows_vt()
        self._start_time = time.monotonic()
        self._stop_event.clear()
        sys.stdout.write("\033[?1049h\033[?25l\033[2J")
        sys.stdout.flush()
        self._active = True
        self._thread = threading.Thread(target=self._run_loop, name="rocket-display", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if not self._active:
            return
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        sys.stdout.write("\033[?25h\033[?1049l")
        sys.stdout.flush()
        self._active = False


def _format_bytes(num_bytes: float | None) -> str:
    if not num_bytes:
        return "?"
    units = ("B", "KB", "MB", "GB", "TB")
    size = float(num_bytes)
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _format_eta(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "--:--"
    total = int(seconds)
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours:d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _make_progress_hook(
    display: _RocketDisplay | None = None,
    base_title: str = "",
    on_video_finished: Any = None,
) -> Any:
    """Create a progress hook that renders a single-line download status."""
    last_filename = ""

    def hook(data: dict[str, Any]) -> None:
        nonlocal last_filename
        status = data.get("status")
        filename = Path(data.get("filename", "")).name
        info = data.get("info_dict") or {}
        pl_idx = info.get("playlist_index")
        pl_total = info.get("n_entries")

        if status == "finished" and on_video_finished is not None:
            try:
                on_video_finished(info)
            except Exception:
                pass

        if display is not None and display.enabled:
            if pl_idx and pl_total and base_title:
                display.set_header(f"Playlist: {base_title} [{pl_idx}/{pl_total}]")
            if status == "downloading":
                downloaded = data.get("downloaded_bytes") or 0
                total = data.get("total_bytes") or data.get("total_bytes_estimate")
                speed = data.get("speed")
                eta = data.get("eta")
                if total:
                    pct = downloaded / total * 100
                    display.set_stage("downloading", pct)
                    line = (
                        f"{pct:5.1f}%  "
                        f"{_format_bytes(downloaded)} / {_format_bytes(total)}  "
                        f"@ {_format_bytes(speed)}/s  ETA {_format_eta(eta)}"
                    )
                else:
                    display.set_stage("downloading", None)
                    line = (
                        f"{_format_bytes(downloaded)}  "
                        f"@ {_format_bytes(speed)}/s  ETA {_format_eta(eta)}"
                    )
                display.set_status(current_file=filename or None, progress=line)
            elif status == "finished":
                display.set_stage("landing")
                display.set_status(current_file=filename or None, progress="100.0%  Finished downloading")
                display.set_message(f"Done: {filename}")
            elif status == "error":
                display.set_message(f"[ERROR] Failed: {filename}")
            return

        if status == "downloading":
            if filename and filename != last_filename:
                print(f"\nDownloading: {filename}")
                last_filename = filename

            downloaded = data.get("downloaded_bytes") or 0
            total = data.get("total_bytes") or data.get("total_bytes_estimate")
            speed = data.get("speed")
            eta = data.get("eta")

            if total:
                pct = downloaded / total * 100
                line = (
                    f"  {pct:5.1f}%  "
                    f"{_format_bytes(downloaded)} / {_format_bytes(total)}  "
                    f"@ {_format_bytes(speed)}/s  ETA {_format_eta(eta)}"
                )
            else:
                line = (
                    f"  {_format_bytes(downloaded)}  "
                    f"@ {_format_bytes(speed)}/s  ETA {_format_eta(eta)}"
                )
            print(f"\r{line:<78}", end="", flush=True)

        elif status == "finished":
            print(f"\r  100.0%  Finished: {filename:<60}")

        elif status == "error":
            print(f"\n  [ERROR] Failed: {filename}", file=sys.stderr)

    return hook


def _make_postprocessor_hook(
    display: _RocketDisplay | None = None,
    on_video_finished: Any = None,
) -> Any:
    """Update the rocket status line when ffmpeg merges/converts streams."""

    def hook(data: dict[str, Any]) -> None:
        status = data.get("status")
        pp_name = data.get("postprocessor") or "post-processing"
        if status == "finished" and on_video_finished is not None:
            try:
                on_video_finished(data.get("info_dict") or {})
            except Exception:
                pass
        if display is None or not display.enabled:
            return
        if status == "started":
            display.set_stage("landing")
            display.set_status(progress=f"Processing ({pp_name})...")
        elif status == "finished":
            display.set_status(progress="Processing complete.")

    return hook


def _detect_browsers() -> list[tuple[str, list[str]]]:
    """Detect installed browsers and profile folder names without reading cookie data."""
    found: list[tuple[str, list[str]]] = []

    if sys.platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA", ""))
        roaming = Path(os.environ.get("APPDATA", ""))
        candidates = (
            ("firefox", roaming / "Mozilla" / "Firefox" / "Profiles", False),
            ("edge", local / "Microsoft" / "Edge" / "User Data", True),
            ("chrome", local / "Google" / "Chrome" / "User Data", True),
            ("brave", local / "BraveSoftware" / "Brave-Browser" / "User Data", True),
            ("vivaldi", local / "Vivaldi" / "User Data", True),
            ("opera", roaming / "Opera Software" / "Opera Stable", False),
        )
    elif sys.platform == "darwin":
        home = Path.home()
        support = home / "Library" / "Application Support"
        candidates = (
            ("firefox", support / "Firefox" / "Profiles", False),
            ("chrome", support / "Google" / "Chrome", True),
            ("edge", support / "Microsoft Edge", True),
            ("brave", support / "BraveSoftware" / "Brave-Browser", True),
            ("vivaldi", support / "Vivaldi", True),
            ("opera", support / "com.operasoftware.Opera", False),
        )
    else:
        home = Path.home()
        config = home / ".config"
        candidates = (
            ("firefox", home / ".mozilla" / "firefox", False),
            ("chrome", config / "google-chrome", True),
            ("chromium", config / "chromium", True),
            ("edge", config / "microsoft-edge", True),
            ("brave", config / "BraveSoftware" / "Brave-Browser", True),
            ("vivaldi", config / "vivaldi", True),
            ("opera", config / "opera", False),
        )

    for name, path, is_chromium in candidates:
        if not path.is_dir():
            continue
        if is_chromium:
            profiles = sorted(
                d.name
                for d in path.iterdir()
                if d.is_dir() and (d.name == "Default" or d.name.startswith("Profile "))
            )
        elif name == "firefox":
            profiles = sorted(
                d.name for d in path.iterdir() if d.is_dir() and not d.name.startswith(".")
            )
        else:
            profiles = []
        found.append((name, profiles))

    return found


def _print_detected_browsers() -> int:
    browsers = _detect_browsers()
    if not browsers:
        print("No supported browsers were detected in standard locations.")
        print("You can still pass a browser manually (e.g. --cookies-from-browser firefox) or export cookies.txt.")
        return 1

    print("Detected browsers for --cookies-from-browser:")
    for name, profiles in browsers:
        note = "  [recommended - works while open on Windows]" if (sys.platform == "win32" and name == "firefox") else (
            "  [close browser before running on Windows]" if (sys.platform == "win32" and name in ("chrome", "edge", "brave", "vivaldi", "opera")) else ""
        )
        print(f"  - {name}{note}")
        if profiles:
            print(f"      profiles: {', '.join(profiles)}")
    print("\nExamples:")
    first = browsers[0][0]
    print(f'  python youtube_downloader.py --cookies-from-browser {first} "<URL>"')
    print('  python youtube_downloader.py --cookies-from-browser auto "<URL>"')
    return 0


def _is_cookie_db_error(message: str) -> bool:
    """Return True if yt-dlp failed to read or decrypt a browser's cookie database."""
    lowered = message.lower()
    keywords = (
        "could not copy chrome cookie database",
        "cookie database",
        "failed to decrypt",
        "dpapi",
        "database is locked",
        "could not find chrome cookies",
        "could not find firefox cookies",
        "permission denied",
        "app-bound",
    )
    return any(word in lowered for word in keywords)


def _is_rotated_cookies_error(message: str) -> bool:
    """Return True if YouTube invalidated/rotated the supplied account cookies."""
    lowered = message.lower()
    return "cookies are no longer valid" in lowered or "rotated in the browser" in lowered


def _dedupe_messages(messages: list[str]) -> list[str]:
    """Collapse identical log messages while preserving order and occurrence counts."""
    counts: dict[str, int] = {}
    order: list[str] = []
    for msg in messages:
        if msg not in counts:
            order.append(msg)
            counts[msg] = 1
        else:
            counts[msg] += 1
    return [f"{msg} (repeated {counts[msg]}x)" if counts[msg] > 1 else msg for msg in order]


def _parse_cookies_from_browser(spec: str | None) -> tuple[str, ...] | None:
    """Parse 'auto', 'browser', or 'browser:profile' into yt-dlp's cookiesfrombrowser tuple."""
    if not spec:
        return None
    cleaned = spec.strip()
    if cleaned.lower() == "auto":
        browsers = _detect_browsers()
        if not browsers:
            raise FileNotFoundError(
                "No supported browser detected for '--cookies-from-browser auto'. "
                "Specify a browser manually or pass --cookies cookies.txt."
            )
        return (browsers[0][0],)
    if ":" in cleaned:
        browser, profile = cleaned.split(":", 1)
        browser = browser.strip()
        profile = profile.strip()
        if browser and profile:
            return (browser, profile)
        return (browser,) if browser else None
    return (cleaned,)


def _resolve_cookies(
    cookies_file: str | None,
    cookies_from_browser: str | None,
) -> tuple[Path | None, tuple[str, ...] | None]:
    """Validate and normalize cookie configuration for yt-dlp."""
    if cookies_file and cookies_from_browser:
        raise ValueError(
            "Specify only one cookie source: either cookies_file (--cookies) "
            "or cookies_from_browser (--cookies-from-browser)."
        )
    if cookies_file:
        path = Path(cookies_file).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(
                f"Cookies file not found: {path}\n"
                "Export YouTube cookies in Netscape format to this path, "
                "or use --cookies-from-browser firefox/chrome/edge instead."
            )
        return path, None
    return None, _parse_cookies_from_browser(cookies_from_browser)


def _is_auth_error(message: str) -> bool:
    """Return True if a yt-dlp error likely requires YouTube account cookies."""
    lowered = message.lower()
    keywords = (
        "sign in",
        "premium",
        "members-only",
        "join this channel",
        "age-restricted",
        "confirm your age",
        "private video",
        "login",
        "not a bot",
    )
    return any(word in lowered for word in keywords)


def _play_chime() -> None:
    if sys.platform == "win32":
        try:
            import winsound

            winsound.MessageBeep(winsound.MB_ICONASTERISK)
            return
        except Exception:
            pass
    sys.stdout.write("\a")
    sys.stdout.flush()


def _show_desktop_toast(title: str, message: str) -> bool:
    """Display a native desktop toast notification without third-party dependencies."""
    if sys.platform == "win32":
        safe_title = xml_escape(title)
        safe_msg = xml_escape(message)
        ps_script = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
            "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null; "
            "$template = '<toast><visual><binding template=\"ToastGeneric\">"
            f"<text>{safe_title}</text><text>{safe_msg}</text>"
            "</binding></visual></toast>'; "
            "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
            "$xml.LoadXml($template); "
            "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
            "$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'; "
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)"
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            result = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                capture_output=True,
                timeout=6,
                creationflags=creationflags,
                check=False,
            )
            return result.returncode == 0
        except Exception:
            return False

    notify_send = shutil.which("notify-send")
    if notify_send:
        try:
            result = subprocess.run([notify_send, title, message], timeout=5, check=False)
            return result.returncode == 0
        except Exception:
            return False
    return False


def _notify_completion(*, title: str, message: str, notify: bool, sound: bool) -> None:
    if sound:
        _play_chime()
    if notify:
        _show_desktop_toast(title, message)


def _load_config(config_path: str | None) -> tuple[dict[str, Any], Path | None]:
    """Load TOML settings from --config or default config.toml next to the script."""
    if config_path is not None:
        path = Path(config_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Config file not found: {path}")
    else:
        path = DEFAULT_CONFIG_PATH
        if not path.is_file():
            return {}, None

    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {}, path

    unknown = [key for key in raw if key not in CONFIG_KEY_MAP]
    if unknown:
        print(
            f"[WARN] Ignoring unknown config key(s) in {path.name}: {', '.join(unknown)}",
            file=sys.stderr,
        )
    return {k: v for k, v in raw.items() if k in CONFIG_KEY_MAP}, path


def _apply_config_defaults(args: argparse.Namespace, config: dict[str, Any]) -> None:
    """Resolve final settings with precedence: CLI flag > config.toml > DEFAULT_SETTINGS."""
    for key, default_val in DEFAULT_SETTINGS.items():
        cli_val = getattr(args, key, None)
        if cli_val is None:
            setattr(args, key, config.get(key, default_val))

    if args.quality not in VALID_QUALITIES:
        raise ValueError(f"Invalid quality '{args.quality}'. Choose from: {', '.join(VALID_QUALITIES)}")
    if args.audio_format not in VALID_AUDIO_FORMATS:
        raise ValueError(
            f"Invalid audio_format '{args.audio_format}'. Choose from: {', '.join(VALID_AUDIO_FORMATS)}"
        )


def _has_both_video_and_playlist(url: str) -> bool:
    """Return True if a YouTube URL references both a video and a playlist."""
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    return "v" in params and "list" in params


def _build_format_selector(quality: str, audio_only: bool, has_ffmpeg: bool) -> str:
    if audio_only:
        return "bestaudio/best"

    if quality == "best":
        if has_ffmpeg:
            return "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best"
        return "best[ext=mp4]/best"

    height = int(quality)
    if has_ffmpeg:
        return (
            f"bestvideo[height<={height}][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={height}]+bestaudio/"
            f"best[height<={height}]/best"
        )
    return f"best[height<={height}][ext=mp4]/best[height<={height}]/best"


def _build_postprocessors(
    *,
    audio_only: bool,
    audio_format: str,
    subs: bool,
    embed_metadata: bool,
    embed_thumbnail: bool,
    has_ffmpeg: bool,
) -> list[dict[str, Any]]:
    if not has_ffmpeg:
        return []

    postprocessors: list[dict[str, Any]] = []
    if audio_only:
        quality = "0" if audio_format in ("flac", "wav") else "192"
        postprocessors.append(
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": audio_format,
                "preferredquality": quality,
            }
        )
    if subs and not audio_only:
        postprocessors.append({"key": "FFmpegEmbedSubtitle"})
    if embed_metadata:
        postprocessors.append({"key": "FFmpegMetadata", "add_metadata": True})
    if embed_thumbnail and not (audio_only and audio_format == "wav"):
        postprocessors.append({"key": "EmbedThumbnail"})
    return postprocessors


def _detect_js_runtimes() -> dict[str, dict[str, Any]]:
    """Auto-detect available JavaScript runtimes for yt-dlp's YouTube challenge solver."""
    runtimes: dict[str, dict[str, Any]] = {}
    for name in ("deno", "node", "bun", "quickjs"):
        exe = shutil.which(name)
        if exe:
            runtimes[name] = {}
    return runtimes


def _parse_player_clients(value: str | list[str] | None) -> list[str] | None:
    if not value:
        return None
    if isinstance(value, list):
        clients = [str(item).strip() for item in value if str(item).strip()]
    else:
        clients = [item.strip() for item in str(value).split(",") if item.strip()]
    return clients or None


def _is_forbidden_error(message: str) -> bool:
    lowered = message.lower()
    return "403" in lowered or "forbidden" in lowered


def _is_bot_check_error(message: str) -> bool:
    lowered = message.lower().replace("\u2019", "'")
    return "not a bot" in lowered or "confirm you're not a bot" in lowered


def _apply_pacing_opts(
    opts: dict[str, Any],
    *,
    sleep_interval: float,
    max_sleep_interval: float,
    sleep_interval_requests: float,
    include_item_sleep: bool = True,
) -> None:
    if sleep_interval_requests and sleep_interval_requests > 0:
        opts["sleep_interval_requests"] = float(sleep_interval_requests)
    if include_item_sleep and sleep_interval and sleep_interval > 0:
        opts["sleep_interval"] = float(sleep_interval)
        if max_sleep_interval and max_sleep_interval > sleep_interval:
            opts["max_sleep_interval"] = float(max_sleep_interval)


def _retry_sleep(attempt: int) -> float:
    return min(10.0, 1.5 * attempt)


def _detect_bgutil_server_home(override: str | None = None) -> Path | None:
    """Locate a compiled bgutil-ytdlp-pot-provider/server directory (for script-node mode)."""
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override).expanduser().resolve())
    else:
        candidates.append(Path(__file__).resolve().parent / "bgutil-ytdlp-pot-provider" / "server")
        candidates.append(Path.home() / "bgutil-ytdlp-pot-provider" / "server")
    for candidate in candidates:
        if (candidate / "build" / "generate_once.js").is_file():
            return candidate
    return None


def _apply_extractor_args(
    opts: dict[str, Any],
    *,
    player_client: str | list[str] | None,
    pot_server_home: Path | None,
) -> None:
    extractor_args: dict[str, dict[str, list[str]]] = {}
    clients = _parse_player_clients(player_client)
    if clients:
        extractor_args["youtube"] = {"player_client": clients}
    if pot_server_home is not None:
        extractor_args["youtubepot-bgutilscript"] = {"server_home": [str(pot_server_home)]}
    if extractor_args:
        opts["extractor_args"] = extractor_args


def _inspect_url(
    url: str,
    *,
    single: bool,
    cookies_file: Path | None,
    cookies_from_browser: tuple[str, ...] | None,
    player_client: str | list[str] | None = None,
    pot_server_home: Path | None = None,
    sleep_interval_requests: float = 0.0,
    verbose: bool,
    display: _RocketDisplay | None = None,
) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "extract_flat": "in_playlist",
        "noplaylist": single,
        "quiet": not verbose,
        "no_warnings": not verbose,
        "ignoreerrors": True,
        "logger": _Logger(verbose=verbose, display=display),
    }
    _apply_pacing_opts(
        opts,
        sleep_interval=0.0,
        max_sleep_interval=0.0,
        sleep_interval_requests=sleep_interval_requests,
        include_item_sleep=False,
    )
    js_runtimes = _detect_js_runtimes()
    if js_runtimes:
        opts["js_runtimes"] = js_runtimes
    _apply_extractor_args(opts, player_client=player_client, pot_server_home=pot_server_home)
    if cookies_file is not None:
        opts["cookiefile"] = str(cookies_file)
    elif cookies_from_browser is not None:
        opts["cookiesfrombrowser"] = cookies_from_browser

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if not info:
        raise DownloadError(f"Could not retrieve info for URL: {url}")
    return info


def _build_download_opts(
    *,
    is_playlist: bool,
    index_width: int,
    output_dir: Path,
    quality: str,
    audio_only: bool,
    audio_format: str,
    single: bool,
    subs: bool,
    sub_langs: str,
    embed_metadata: bool,
    embed_thumbnail: bool,
    archive_path: Path | None,
    playlist_items: str | None,
    rate_limit: int | None,
    cookies_file: Path | None,
    cookies_from_browser: tuple[str, ...] | None,
    player_client: str | list[str] | None = None,
    pot_server_home: Path | None = None,
    sleep_interval: float = 3.0,
    max_sleep_interval: float = 8.0,
    sleep_interval_requests: float = 1.0,
    verbose: bool,
    has_ffmpeg: bool,
    display: _RocketDisplay | None = None,
    logger: _Logger | None = None,
    base_title: str = "",
    on_video_finished: Any = None,
) -> dict[str, Any]:
    if is_playlist:
        outtmpl = str(
            output_dir
            / "%(playlist_title)s"
            / f"%(playlist_index)0{index_width}d - %(title)s.%(ext)s"
        )
    else:
        outtmpl = str(output_dir / "%(title)s" / "%(title)s.%(ext)s")

    opts: dict[str, Any] = {
        "format": _build_format_selector(quality, audio_only, has_ffmpeg),
        "outtmpl": outtmpl,
        "noplaylist": single,
        "continuedl": True,
        "overwrites": False,
        "ignoreerrors": is_playlist,
        "retries": 10,
        "fragment_retries": 10,
        "file_access_retries": 5,
        "retry_sleep_functions": {
            "http": _retry_sleep,
            "fragment": _retry_sleep,
        },
        "http_chunk_size": 10 * 1024 * 1024,
        "windowsfilenames": sys.platform == "win32",
        "noprogress": True,
        "quiet": not verbose,
        "logger": logger if logger is not None else _Logger(verbose=verbose, display=display),
        "progress_hooks": [_make_progress_hook(display=display, base_title=base_title, on_video_finished=on_video_finished)],
        "postprocessor_hooks": [_make_postprocessor_hook(display=display, on_video_finished=on_video_finished)],
    }
    js_runtimes = _detect_js_runtimes()
    if js_runtimes:
        opts["js_runtimes"] = js_runtimes
    _apply_pacing_opts(
        opts,
        sleep_interval=sleep_interval,
        max_sleep_interval=max_sleep_interval,
        sleep_interval_requests=sleep_interval_requests,
        include_item_sleep=is_playlist,
    )
    _apply_extractor_args(opts, player_client=player_client, pot_server_home=pot_server_home)

    if not audio_only and has_ffmpeg:
        opts["merge_output_format"] = "mp4"

    postprocessors = _build_postprocessors(
        audio_only=audio_only,
        audio_format=audio_format,
        subs=subs,
        embed_metadata=embed_metadata,
        embed_thumbnail=embed_thumbnail,
        has_ffmpeg=has_ffmpeg,
    )
    if postprocessors:
        opts["postprocessors"] = postprocessors

    if subs and not audio_only:
        opts["writesubtitles"] = True
        opts["writeautomaticsub"] = True
        opts["subtitleslangs"] = [lang.strip() for lang in sub_langs.split(",") if lang.strip()]

    if embed_thumbnail and has_ffmpeg and not (audio_only and audio_format == "wav"):
        opts["writethumbnail"] = True

    if archive_path is not None:
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        opts["download_archive"] = str(archive_path)

    if playlist_items:
        opts["playlist_items"] = playlist_items

    if rate_limit:
        opts["ratelimit"] = rate_limit

    if cookies_file is not None:
        opts["cookiefile"] = str(cookies_file)
    elif cookies_from_browser is not None:
        opts["cookiesfrombrowser"] = cookies_from_browser

    return opts


def _parse_rate_limit(value: str | None) -> int | None:
    if not value:
        return None
    text = value.strip().upper()
    multipliers = {"K": 1024, "M": 1024**2, "G": 1024**3}
    if text[-1] in multipliers:
        return int(float(text[:-1]) * multipliers[text[-1]])
    return int(float(text))


def _load_batch_urls(batch_file: Path) -> list[str]:
    if not batch_file.is_file():
        raise FileNotFoundError(f"Batch file not found: {batch_file}")
    urls: list[str] = []
    for line in batch_file.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            urls.append(stripped)
    return urls


def _merge_new_batch_urls(batch_file: Path, queue: list[str], seen: set[str]) -> list[str]:
    """Reload batch_file from disk and append any unseen URLs to queue."""
    try:
        disk_urls = _load_batch_urls(batch_file)
    except OSError:
        return []
    added: list[str] = []
    for url in disk_urls:
        if url not in seen:
            seen.add(url)
            queue.append(url)
            added.append(url)
    return added


def _format_playlist_items(start: int | None, end: int | None) -> str | None:
    if start is None and end is None:
        return None
    start_str = str(start) if start is not None else "1"
    end_str = str(end) if end is not None else ""
    return f"{start_str}-{end_str}"


def _resolve_playlist_dir(
    output_dir: Path,
    title: str,
    result_entries: list[Any],
) -> Path:
    """Determine the exact folder yt-dlp created for a playlist download."""
    for entry in result_entries:
        if not isinstance(entry, dict):
            continue
        req_downloads = entry.get("requested_downloads") or []
        for req in req_downloads:
            filepath = req.get("filepath") if isinstance(req, dict) else None
            if filepath:
                return Path(filepath).resolve().parent
        for key in ("filepath", "_filename"):
            filepath = entry.get(key)
            if filepath:
                return Path(filepath).resolve().parent
    safe_title = sanitize_filename(title)
    return output_dir / (safe_title or "Playlist")


def _resolve_playlist_archive(
    *,
    output_dir: Path,
    title: str,
    explicit_archive: str | None,
    auto_resume: bool,
    fresh: bool,
) -> Path | None:
    """Resolve the archive file used to resume playlist downloads across interruptions."""
    if fresh:
        return None
    if explicit_archive:
        return Path(explicit_archive).expanduser().resolve()
    if not auto_resume:
        return None
    safe_title = sanitize_filename(title)
    return output_dir / (safe_title or "Playlist") / "archive.txt"


def _read_archive_ids(archive_path: Path | None) -> set[str]:
    """Read video IDs already recorded in a yt-dlp download archive file."""
    if archive_path is None or not archive_path.is_file():
        return set()
    ids: set[str] = set()
    for line in archive_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2:
            ids.add(parts[1])
        elif len(parts) == 1:
            ids.add(parts[0])
    return ids


def _collect_playlist_titles(
    result_entries: list[Any],
    initial_entries: list[Any],
    archived_ids: set[str] | None = None,
) -> tuple[list[str], int, int, int]:
    """Collect ordered titles and (downloaded, skipped, failed) counts for a playlist."""
    titles: list[str] = []
    downloaded = 0
    skipped = 0
    failed = 0
    known_archived = archived_ids or set()
    source = result_entries if result_entries else initial_entries
    same_len = bool(result_entries) and len(result_entries) == len(initial_entries)

    for idx, item in enumerate(source):
        init_entry = initial_entries[idx] if same_len and isinstance(initial_entries[idx], dict) else (
            item if (not result_entries and isinstance(item, dict)) else None
        )
        entry_id = str(init_entry.get("id")) if (init_entry and init_entry.get("id")) else None
        if isinstance(item, dict) and item.get("title"):
            titles.append(str(item["title"]))
            downloaded += 1
        elif entry_id and entry_id in known_archived:
            label = str(init_entry.get("title") or entry_id)
            titles.append(label)
            skipped += 1
        else:
            fallback_title = init_entry.get("title") if init_entry else None
            label = str(fallback_title) if fallback_title else "Unavailable video"
            titles.append(f"{label} [Unavailable / Failed]")
            failed += 1

    return titles, downloaded, skipped, failed


def _read_existing_sources_titles(sources_path: Path, source_url: str) -> list[str]:
    """Read numbered titles from an existing sources.txt if it matches source_url."""
    if not sources_path.is_file():
        return []
    try:
        text = sources_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    if f"Source URL: {source_url}" not in text:
        return []
    titles: list[str] = []
    in_content = False
    for line in text.splitlines():
        if line.strip() == "Content:":
            in_content = True
            continue
        if in_content:
            match = re.match(r"^\d+\.\s+(.*)$", line.strip())
            if match:
                titles.append(match.group(1))
    return titles


def _write_sources_file(
    *,
    target_dir: Path,
    source_url: str,
    title: str,
    video_titles: list[str],
    is_playlist: bool,
) -> Path:
    """Atomically write sources.txt containing the YouTube URL and numbered video titles."""
    target_dir.mkdir(parents=True, exist_ok=True)
    sources_path = target_dir / "sources.txt"

    final_titles = list(video_titles)
    if is_playlist and sources_path.exists():
        existing_titles = _read_existing_sources_titles(sources_path, source_url)
        if existing_titles:
            merged: list[str] = []
            max_len = max(len(existing_titles), len(final_titles))
            for i in range(max_len):
                old_t = existing_titles[i] if i < len(existing_titles) else None
                new_t = final_titles[i] if i < len(final_titles) else None
                if new_t and "[Unavailable / Failed]" not in new_t:
                    merged.append(new_t)
                elif old_t and "[Unavailable / Failed]" not in old_t:
                    merged.append(old_t)
                elif new_t:
                    merged.append(new_t)
                elif old_t:
                    merged.append(old_t)
            final_titles = merged

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    numbered_lines = "\n".join(
        f"{idx}. {vid_title}" for idx, vid_title in enumerate(final_titles, start=1)
    )
    block = (
        f"Source URL: {source_url}\n"
        f"Title: {title}\n"
        f"Downloaded: {timestamp}\n"
        f"Total Videos: {len(final_titles)}\n"
        "\n"
        "Content:\n"
        f"{numbered_lines}\n"
    )

    tmp_path = sources_path.with_suffix(".txt.tmp")
    if is_playlist or not sources_path.exists():
        tmp_path.write_text(block, encoding="utf-8")
        os.replace(tmp_path, sources_path)
    else:
        existing = sources_path.read_text(encoding="utf-8")
        if f"Source URL: {source_url}" not in existing:
            separator = "" if existing.endswith("\n\n") else ("\n" if existing.endswith("\n") else "\n\n")
            tmp_path.write_text(f"{existing}{separator}{block}", encoding="utf-8")
            os.replace(tmp_path, sources_path)

    return sources_path


class _PlaylistSourcesTracker:
    """Incrementally keeps <playlist_dir>/sources.txt updated as each video finishes."""

    def __init__(
        self,
        *,
        target_dir: Path,
        source_url: str,
        title: str,
        expected_entries: list[Any],
        archive_path: Path | None,
        initial_archived: set[str],
    ) -> None:
        self.target_dir = target_dir
        self.source_url = source_url
        self.title = title
        self.expected_entries = expected_entries
        self.archive_path = archive_path
        self.seen_ids: set[str] = set(initial_archived)
        self.titles_by_id: dict[str, str] = {}
        self.extra_titles: list[str] = []
        self._ordered_ids: list[str] = []
        self._lock = threading.Lock()

        for entry in expected_entries:
            if isinstance(entry, dict) and entry.get("id"):
                vid_id = str(entry["id"])
                self._ordered_ids.append(vid_id)
                if entry.get("title"):
                    self.titles_by_id[vid_id] = str(entry["title"])

        # Immediately seed sources.txt on start/restart so already-archived items are persisted.
        self._flush()

    def on_video_finished(self, info: dict[str, Any]) -> None:
        vid_id = str(info.get("id") or "").strip()
        vid_title = str(info.get("title") or "").strip()
        with self._lock:
            changed = False
            if vid_id and vid_title and self.titles_by_id.get(vid_id) != vid_title:
                self.titles_by_id[vid_id] = vid_title
                changed = True
            if vid_id and vid_id not in self.seen_ids:
                self.seen_ids.add(vid_id)
                if vid_id not in self._ordered_ids:
                    self._ordered_ids.append(vid_id)
                changed = True
            elif not vid_id and vid_title and vid_title not in self.extra_titles:
                self.extra_titles.append(vid_title)
                changed = True
            if changed:
                self._flush_locked()

    def _build_titles_locked(self) -> list[str]:
        archived_now = _read_archive_ids(self.archive_path)
        completed_ids = self.seen_ids | archived_now
        if self._ordered_ids:
            titles = [
                self.titles_by_id.get(vid_id, vid_id)
                for vid_id in self._ordered_ids
                if vid_id in completed_ids
            ]
        else:
            titles = []
        for extra in self.extra_titles:
            if extra not in titles:
                titles.append(extra)
        return titles

    def _flush_locked(self) -> None:
        titles = self._build_titles_locked()
        _write_sources_file(
            target_dir=self.target_dir,
            source_url=self.source_url,
            title=self.title,
            video_titles=titles,
            is_playlist=True,
        )

    def _flush(self) -> None:
        with self._lock:
            self._flush_locked()


def download_url(
    url: str,
    args: argparse.Namespace,
    has_ffmpeg: bool,
    *,
    cookies_file: Path | None = None,
    cookies_from_browser: tuple[str, ...] | None = None,
    display: _RocketDisplay | None = None,
) -> bool:
    """Inspect and download a single YouTube video or playlist URL."""
    use_display = display is not None and display.enabled
    if use_display:
        display.set_stage("idle")
        display.set_header(f"Inspecting: {url}")
        display.set_status(current_file="", progress="Fetching metadata...")
    else:
        print(f"\nInspecting: {url}")

    try:
        info = _inspect_url(
            url,
            single=args.single,
            cookies_file=cookies_file,
            cookies_from_browser=cookies_from_browser,
            player_client=args.player_client,
            pot_server_home=_detect_bgutil_server_home(args.pot_server_home),
            sleep_interval_requests=float(args.sleep_interval_requests),
            verbose=args.verbose,
            display=display if use_display else None,
        )
    except DownloadError as exc:
        msg = f"[ERROR] {exc}"
        if _is_cookie_db_error(str(exc)):
            msg += (
                "\n[TIP] Could not read browser cookies. On Windows, close Chromium browsers "
                "(Chrome/Edge/Brave) completely first, or use --cookies-from-browser firefox "
                "(works while open) or --cookies cookies.txt."
            )
        elif _is_bot_check_error(str(exc)):
            msg += (
                "\n[TIP] YouTube triggered a bot-check on this IP. "
                "Wait 15-30 min or switch networks, and pass --cookies cookies.txt or "
                "--cookies-from-browser firefox (or set it in config.toml)."
            )
        elif _is_auth_error(str(exc)) and not (cookies_file or cookies_from_browser):
            msg += (
                "\n[TIP] For YouTube Premium, members-only, or age-restricted videos, "
                "pass --cookies cookies.txt or --cookies-from-browser firefox (or set it in config.toml)."
            )
        if use_display:
            display.set_message(msg.splitlines()[0])
            _DEFERRED_LOGS.append(msg)
        else:
            print(msg, file=sys.stderr)
        return False

    is_playlist = info.get("_type") == "playlist" and "entries" in info
    title = info.get("title") or "Untitled"

    if is_playlist:
        entries = list(info.get("entries") or [])
        total = len(entries)
        if use_display:
            display.set_header(f"Playlist: {title} ({total} items)")
            display.set_status(progress="Launching download...")
        else:
            print(f"Detected playlist: {title} ({total} items)")
        if args.dry_run:
            for idx, entry in enumerate(entries, start=1):
                entry_title = entry.get("title") if isinstance(entry, dict) else "[unavailable]"
                print(f"  {idx:0{max(2, len(str(total)))}d}. {entry_title}")
            return True
        index_width = max(2, len(str(total)))
    else:
        if use_display:
            display.set_header(f"Video: {title}")
            display.set_status(progress="Launching download...")
        else:
            print(f"Detected video: {title}")
        if args.dry_run:
            duration = info.get("duration")
            duration_str = _format_eta(duration) if duration else "unknown"
            print(f"  Duration: {duration_str}")
            return True
        index_width = 2

    output_dir = Path(args.output).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    if is_playlist:
        archive_path = _resolve_playlist_archive(
            output_dir=output_dir,
            title=title,
            explicit_archive=args.archive,
            auto_resume=bool(args.auto_resume),
            fresh=bool(args.fresh),
        )
        archived_before = _read_archive_ids(archive_path)
        slice_start = (args.start - 1) if args.start and args.start > 0 else 0
        slice_end = args.end if args.end and args.end > 0 else None
        expected_entries = entries[slice_start:slice_end]
        already_done = sum(
            1
            for entry in expected_entries
            if isinstance(entry, dict) and entry.get("id") and str(entry["id"]) in archived_before
        )
        if args.fresh:
            note = "Fresh mode (--fresh): ignoring saved playlist archive."
            if use_display:
                display.set_message(note)
            else:
                print(note)
        elif already_done > 0:
            note = f"Resuming playlist: {already_done}/{len(expected_entries)} already downloaded (skipping to remaining videos)."
            if use_display:
                display.set_message(note)
            else:
                print(note)
        playlist_tracker: _PlaylistSourcesTracker | None = _PlaylistSourcesTracker(
            target_dir=output_dir / (sanitize_filename(title) or "Playlist"),
            source_url=url,
            title=title,
            expected_entries=expected_entries,
            archive_path=archive_path,
            initial_archived=archived_before,
        )
    else:
        archive_path = (
            Path(args.archive).expanduser().resolve()
            if (args.archive and not args.fresh)
            else None
        )
        archived_before = _read_archive_ids(archive_path)
        expected_entries = []
        playlist_tracker = None
    logger = _Logger(verbose=args.verbose, display=display if use_display else None)

    opts = _build_download_opts(
        is_playlist=is_playlist,
        index_width=index_width,
        output_dir=output_dir,
        quality=args.quality,
        audio_only=args.audio,
        audio_format=args.audio_format,
        single=args.single,
        subs=args.subs,
        sub_langs=args.sub_langs,
        embed_metadata=args.embed_metadata,
        embed_thumbnail=args.embed_thumbnail,
        archive_path=archive_path,
        playlist_items=_format_playlist_items(args.start, args.end),
        rate_limit=_parse_rate_limit(args.rate_limit),
        cookies_file=cookies_file,
        cookies_from_browser=cookies_from_browser,
        player_client=args.player_client,
        pot_server_home=_detect_bgutil_server_home(args.pot_server_home),
        sleep_interval=float(args.sleep_interval),
        max_sleep_interval=float(args.max_sleep_interval),
        sleep_interval_requests=float(args.sleep_interval_requests),
        verbose=args.verbose,
        has_ffmpeg=has_ffmpeg,
        display=display if use_display else None,
        logger=logger,
        base_title=title,
        on_video_finished=playlist_tracker.on_video_finished if playlist_tracker is not None else None,
    )

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            result = ydl.extract_info(url, download=True)
    except DownloadError as exc:
        msg = f"[ERROR] Download failed: {exc}"
        if _is_cookie_db_error(str(exc)):
            msg += (
                "\n[TIP] Could not read browser cookies. On Windows, close Chromium browsers "
                "(Chrome/Edge/Brave) completely first (including background processes), "
                "or use --cookies-from-browser firefox / --cookies cookies.txt."
            )
        elif _is_bot_check_error(str(exc)):
            msg += (
                "\n[TIP] YouTube triggered a bot-check after repeated requests. "
                "Pass --cookies cookies.txt (or --cookies-from-browser firefox), wait 15-30 min "
                "or switch networks, and keep sleep_interval enabled in config.toml. "
                "Re-running resumes without re-downloading completed files."
            )
        elif _is_forbidden_error(str(exc)):
            msg += (
                "\n[TIP] HTTP 403 Forbidden: ensure yt-dlp is up to date (pip install -U \"yt-dlp[default]\"), "
                "clear cache (yt-dlp --rm-cache-dir), or try --player-client android / --player-client tv,mweb."
            )
        elif _is_auth_error(str(exc)) and not (cookies_file or cookies_from_browser):
            msg += (
                "\n[TIP] For YouTube Premium, members-only, or age-restricted videos, "
                "pass --cookies cookies.txt or --cookies-from-browser firefox (or set it in config.toml)."
            )
        if use_display:
            display.set_message(msg.splitlines()[0])
            _DEFERRED_LOGS.append(msg)
        else:
            print(f"\n{msg}", file=sys.stderr)
        return False

    if use_display:
        display.set_stage("landing")

    if is_playlist and isinstance(result, dict):
        result_entries = list(result.get("entries") or [])
        playlist_dir = _resolve_playlist_dir(output_dir, title, result_entries)
        archived_after = _read_archive_ids(archive_path)
        video_titles, succeeded, skipped, failed = _collect_playlist_titles(
            result_entries,
            expected_entries,
            archived_ids=archived_before | archived_after,
        )
        sources_path = _write_sources_file(
            target_dir=playlist_dir,
            source_url=url,
            title=title,
            video_titles=video_titles,
            is_playlist=True,
        )
        summary_lines = [
            f"Summary for '{title}': {succeeded} downloaded, {skipped} skipped (already done), {failed} unavailable/failed.",
            f"Saved under: {playlist_dir}",
            f"Sources file: {sources_path}",
        ]
        if archive_path is not None:
            summary_lines.append(f"Resume archive: {archive_path}")
        summary = "\n".join(summary_lines)
        has_rotated = any(_is_rotated_cookies_error(m) for m in logger.messages)
        has_bot_check = any(_is_bot_check_error(m) for m in logger.messages)
        using_cookies = bool(cookies_file or cookies_from_browser)
        if has_rotated:
            summary += (
                "\n[TIP] Your YouTube cookies expired/rotated mid-run (common when YouTube is open in the same browser).\n"
                "      Fix: open a Private/Incognito window, sign in to youtube.com, go to youtube.com/robots.txt,\n"
                "      export cookies.txt (Netscape format), close that Private window immediately, and re-run with\n"
                "      --cookies cookies.txt (already-downloaded videos in archive.txt will be skipped automatically)."
            )
        elif has_bot_check:
            if using_cookies:
                summary += (
                    "\n[TIP] YouTube still triggered a bot-check with your current cookies. "
                    "Refresh cookies from a fresh Private/Incognito export (or try another profile/browser), "
                    "wait 15-30 min or switch networks, and re-run to resume from archive.txt."
                )
            else:
                summary += (
                    "\n[TIP] YouTube triggered a bot-check ('Sign in to confirm you're not a bot'). "
                    "Pass --cookies cookies.txt or --cookies-from-browser firefox (or set it in config.toml), "
                    "and pause 15-30 min if your IP is temporarily flagged."
                )
        if any(_is_forbidden_error(m) for m in logger.messages):
            summary += (
                "\n[TIP] Some items hit HTTP 403 Forbidden. Try re-running (partial files resume) "
                "or pass --player-client tv,mweb (or update yt-dlp with: pip install -U \"yt-dlp[default]\")."
            )
        if use_display:
            display.set_message(summary.splitlines()[0])
            _DEFERRED_LOGS.extend(_dedupe_messages(logger.messages))
            _DEFERRED_LOGS.append(summary)
        else:
            print(f"\n{summary}")
        return failed == 0

    final_title = str(result.get("title") or title) if isinstance(result, dict) else title
    video_dir = _resolve_playlist_dir(output_dir, final_title, [result] if isinstance(result, dict) else [])
    sources_path = _write_sources_file(
        target_dir=video_dir,
        source_url=url,
        title=final_title,
        video_titles=[final_title],
        is_playlist=True,
    )
    summary = f"Done! '{final_title}' saved under: {video_dir}\nSources file: {sources_path}"
    if use_display:
        _DEFERRED_LOGS.extend(_dedupe_messages(logger.messages))
        _DEFERRED_LOGS.append(summary)
    else:
        print(f"\n{summary}")
    return True


def _prompt_interactive(args: argparse.Namespace) -> list[str]:
    print("=== YouTube Downloader (yt-dlp) ===")
    url = input("Enter YouTube video or playlist URL: ").strip()
    if not url:
        print("No URL provided. Exiting.")
        sys.exit(1)

    if _has_both_video_and_playlist(url) and not args.single:
        choice = input("This URL contains both a video and a playlist. Download [p]laylist or [s]ingle video? [p/s] (default: p): ").strip().lower()
        if choice == "s":
            args.single = True

    default_mode = "a" if args.audio else "v"
    mode = input(f"Download as [v]ideo or [a]udio only? [v/a] (default: {default_mode}): ").strip().lower()
    if mode == "a" or (mode == "" and args.audio):
        args.audio = True
        fmt = input(f"Audio format ({'/'.join(VALID_AUDIO_FORMATS)}) [default: {args.audio_format}]: ").strip().lower()
        if fmt in VALID_AUDIO_FORMATS:
            args.audio_format = fmt
    else:
        args.audio = False
        q = input(f"Max video quality ({'/'.join(VALID_QUALITIES)}) [default: {args.quality}]: ").strip().lower()
        if q in VALID_QUALITIES:
            args.quality = q

    out = input(f"Output directory [default: {args.output}]: ").strip()
    if out:
        args.output = out

    if not args.cookies_file and not args.cookies_from_browser:
        browsers = _detect_browsers()
        if browsers:
            print("Cookies for Premium / private / bot-checked videos (optional):")
            for idx, (name, _profiles) in enumerate(browsers, start=1):
                hint = (
                    " (recommended - works while open)"
                    if (sys.platform == "win32" and name == "firefox")
                    else (" (close browser first)" if (sys.platform == "win32" and name in ("chrome", "edge", "brave", "vivaldi", "opera")) else "")
                )
                print(f"  [{idx}] {name}{hint}")
            cookie_input = input(
                "Pick browser number, enter browser name or cookies.txt path [Enter to skip]: "
            ).strip()
            if cookie_input.isdigit():
                choice_idx = int(cookie_input)
                if 1 <= choice_idx <= len(browsers):
                    args.cookies_from_browser = browsers[choice_idx - 1][0]
            elif cookie_input:
                candidate = Path(cookie_input).expanduser()
                if candidate.is_file() or cookie_input.lower().endswith(".txt") or "\\" in cookie_input or "/" in cookie_input:
                    args.cookies_file = cookie_input
                else:
                    args.cookies_from_browser = cookie_input
        else:
            cookie_input = input(
                "Cookies for Premium/private videos (path to cookies.txt or browser like firefox/chrome) [Enter to skip]: "
            ).strip()
            if cookie_input:
                candidate = Path(cookie_input).expanduser()
                if candidate.is_file() or cookie_input.lower().endswith(".txt") or "\\" in cookie_input or "/" in cookie_input:
                    args.cookies_file = cookie_input
                else:
                    args.cookies_from_browser = cookie_input

    return [url]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Download a single YouTube video or an entire playlist using yt-dlp. "
            "Settings load from config.toml (if present) and can be overridden with CLI flags."
        ),
    )
    parser.add_argument(
        "urls",
        nargs="*",
        help="One or more YouTube video or playlist URLs. Omit to run interactively.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to a custom TOML config file (default: config.toml next to the script).",
    )
    parser.add_argument(
        "--init-config",
        nargs="?",
        const=str(DEFAULT_CONFIG_PATH),
        default=None,
        help="Create a starter config.toml file and exit.",
    )
    parser.add_argument(
        "-o", "--output", "--path",
        dest="output",
        default=None,
        help="Destination directory for downloaded files (default: ./downloads).",
    )
    parser.add_argument(
        "-q", "--quality",
        choices=VALID_QUALITIES,
        default=None,
        help="Maximum video resolution (height in pixels) or 'best' (default: best).",
    )
    parser.add_argument(
        "-a", "--audio",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Extract audio only (use --no-audio to override config.toml).",
    )
    parser.add_argument(
        "--audio-format",
        choices=VALID_AUDIO_FORMATS,
        default=None,
        help="Audio output format when --audio is used (default: mp3).",
    )
    parser.add_argument(
        "--single",
        action="store_true",
        help="Download only the single video even if the URL also references a playlist.",
    )
    parser.add_argument(
        "--batch-file",
        default=None,
        help="Path to a text file containing one URL per line (# comments allowed).",
    )
    parser.add_argument(
        "--start",
        type=int,
        default=None,
        help="Playlist start index (1-based).",
    )
    parser.add_argument(
        "--end",
        type=int,
        default=None,
        help="Playlist end index (1-based, inclusive).",
    )
    parser.add_argument(
        "--subs",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Download and embed subtitles (manual or auto-generated).",
    )
    parser.add_argument(
        "--sub-langs",
        default=None,
        help="Comma-separated subtitle language codes (default: en.*).",
    )
    parser.add_argument(
        "--embed-metadata",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Embed title/artist/chapter metadata into output files.",
    )
    parser.add_argument(
        "--embed-thumbnail",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Embed thumbnail artwork into output files (requires ffmpeg).",
    )
    parser.add_argument(
        "--archive",
        default=None,
        help="Path to a shared download archive file (overrides automatic per-playlist archive.txt).",
    )
    parser.add_argument(
        "--resume",
        dest="auto_resume",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Automatically resume playlists using <playlist_folder>/archive.txt (default: enabled).",
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Ignore the saved resume archive and re-check all playlist videos from the start.",
    )
    parser.add_argument(
        "--rate-limit",
        default=None,
        help="Maximum download speed (e.g. 500K, 5M).",
    )
    parser.add_argument(
        "--cookies", "--cookies-file",
        dest="cookies_file",
        default=None,
        help="Path to a Netscape-format cookies.txt file (for Premium, members-only, or age-restricted videos).",
    )
    parser.add_argument(
        "--cookies-from-browser",
        default=None,
        help="Read cookies directly from a browser: 'auto' (prefers firefox), browser name, or 'browser:profile' (e.g. chrome:Profile 1).",
    )
    parser.add_argument(
        "--list-browsers",
        action="store_true",
        help="List detected browsers and profiles available for --cookies-from-browser, then exit.",
    )
    parser.add_argument(
        "--player-client",
        default=None,
        help="Comma-separated YouTube player clients (e.g. tv,mweb or android) if hitting HTTP 403 errors.",
    )
    parser.add_argument(
        "--pot-server-home",
        default=None,
        help="Path to bgutil-ytdlp-pot-provider/server directory (auto-detected if present).",
    )
    parser.add_argument(
        "--sleep-interval",
        type=float,
        default=None,
        help="Minimum seconds to sleep between playlist videos to avoid bot-checks (default: 3, 0 to disable).",
    )
    parser.add_argument(
        "--max-sleep-interval",
        type=float,
        default=None,
        help="Maximum randomized seconds to sleep between playlist videos (default: 8).",
    )
    parser.add_argument(
        "--sleep-requests",
        dest="sleep_interval_requests",
        type=float,
        default=None,
        help="Seconds to sleep between HTTP metadata requests (default: 1, 0 to disable).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List video/playlist information without downloading.",
    )
    parser.add_argument(
        "--animation",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable/disable the live animated ASCII rocket dashboard (default: enabled).",
    )
    parser.add_argument(
        "--paper",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Invert rocket shading for light-background terminals.",
    )
    parser.add_argument(
        "--sync-rocket",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Sync rocket launch/climb/landing animation to real download progress (default: enabled).",
    )
    parser.add_argument(
        "--notify",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Show a desktop toast notification when downloads finish (default: enabled).",
    )
    parser.add_argument(
        "--sound",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Play a subtle audio chime when downloads finish (default: enabled).",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Show detailed yt-dlp log output.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    args = parse_args(argv)

    if args.list_browsers:
        return _print_detected_browsers()

    if args.init_config is not None:
        target = Path(args.init_config).expanduser().resolve()
        if target.exists():
            print(f"[ERROR] Config file already exists: {target}", file=sys.stderr)
            return 1
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(STARTER_CONFIG_TOML, encoding="utf-8")
        print(f"Created starter config file: {target}")
        return 0

    try:
        config, config_path = _load_config(args.config)
        _apply_config_defaults(args, config)
    except (FileNotFoundError, ValueError, tomllib.TOMLDecodeError) as exc:
        print(f"[ERROR] Config error: {exc}", file=sys.stderr)
        return 1

    has_ffmpeg = shutil.which("ffmpeg") is not None

    if not has_ffmpeg:
        print(
            "[WARN] ffmpeg not found on PATH. "
            "Falling back to single-stream downloads; audio conversion, merging HD streams, "
            "and embedding metadata/thumbnails/subtitles require ffmpeg.",
            file=sys.stderr,
        )
        if args.audio:
            print(
                "[ERROR] Audio-only conversion requires ffmpeg. Install ffmpeg and add it to PATH.",
                file=sys.stderr,
            )
            return 1

    batch_path = Path(args.batch_file).expanduser().resolve() if args.batch_file else None
    urls: list[str] = []
    seen_urls: set[str] = set()
    for raw_url in args.urls:
        cleaned = raw_url.strip()
        if cleaned and cleaned not in seen_urls:
            seen_urls.add(cleaned)
            urls.append(cleaned)
    if batch_path is not None:
        try:
            for batch_url in _load_batch_urls(batch_path):
                if batch_url not in seen_urls:
                    seen_urls.add(batch_url)
                    urls.append(batch_url)
        except FileNotFoundError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

    if not urls:
        urls = _prompt_interactive(args)
        seen_urls.update(urls)

    try:
        cookies_file, cookies_from_browser = _resolve_cookies(
            args.cookies_file,
            args.cookies_from_browser,
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    if config_path is not None and not args.dry_run:
        print(f"Loaded config: {config_path}")
    if cookies_file is not None:
        print(f"Using cookies file: {cookies_file}")
    elif cookies_from_browser is not None:
        print(f"Using browser cookies: {':'.join(cookies_from_browser)}")
    pot_server_home = _detect_bgutil_server_home(args.pot_server_home)
    if pot_server_home is not None and not args.dry_run:
        print(f"Using PO Token provider: bgutil ({pot_server_home})")

    use_animation = (
        bool(args.animation)
        and not args.dry_run
        and not args.verbose
        and sys.stdout.isatty()
        and rocket_animation is not None
    )

    _DEFERRED_LOGS.clear()
    all_ok = True
    idx = 0
    try:
        with _RocketDisplay(
            enabled=use_animation,
            paper=bool(args.paper),
            sync_progress=bool(args.sync_rocket),
        ) as display:
            while idx < len(urls):
                url = urls[idx]
                idx += 1
                if batch_path is not None and not args.dry_run:
                    if use_animation:
                        display.set_message(f"Queue {idx}/{len(urls)}")
                    elif len(urls) > 1 or idx > 1:
                        print(f"\n=== Queue {idx}/{len(urls)} ===")
                if not download_url(
                    url,
                    args,
                    has_ffmpeg,
                    cookies_file=cookies_file,
                    cookies_from_browser=cookies_from_browser,
                    display=display,
                ):
                    all_ok = False
                if batch_path is not None:
                    added = _merge_new_batch_urls(batch_path, urls, seen_urls)
                    if added:
                        note = f"Reloaded {batch_path.name}: queued {len(added)} new URL(s) (total: {len(urls)})."
                        if use_animation:
                            display.set_message(note)
                        _DEFERRED_LOGS.append(note) if use_animation else print(f"\n{note}")
    except KeyboardInterrupt:
        print("\nDownload cancelled by user. Partial downloads can be resumed by re-running the same command.")
        return 130

    if _DEFERRED_LOGS:
        print("\n".join(_DEFERRED_LOGS))

    if not args.dry_run:
        count = len(urls)
        label = "video/playlist" if count == 1 else f"{count} URLs"
        if all_ok:
            _notify_completion(
                title="YouTube Download Complete",
                message=f"Finished downloading {label} to {Path(args.output).expanduser()}",
                notify=bool(args.notify),
                sound=bool(args.sound),
            )
        else:
            _notify_completion(
                title="YouTube Download Finished with Errors",
                message=f"Completed {label}, but some items failed. Check the terminal.",
                notify=bool(args.notify),
                sound=bool(args.sound),
            )

    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
