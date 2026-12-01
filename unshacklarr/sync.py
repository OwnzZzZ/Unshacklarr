"""Download Sonarr's missing episodes with Unshackle, then have Sonarr import them.

config.yaml, written by the web page or by hand, maps a series' TVDB id (shown in
Sonarr) to what Unshackle needs. Options are keyed by their long flag, as on Unshackle's
command line; a flag set to true is on, false or empty is left out:

    defaults:                    # Unshackle options for every series
      --quality: "1080"
    service_defaults:            # then per service, before the series' own
      ATV: {options: {--profile: alt}, service_options: {}, backend: vpn, ladder: 1080p}  # its serve, its ladder
    series:
      123456:
        service: M6
        title: https://www.m6.fr/...
        options: {--a-lang: fr}  # override the defaults for this series
        service_options: {}      # options of the service itself
        season_map: {34: 29}     # Sonarr season -> the service's numbering of it
        episode_offset: -1       # added to Sonarr's episode number on the service
        season_offset: 3         # added to Sonarr's season number on the service,
        season_offset_from: 8    # from this season on (default 1); season_map wins over it
        episode_map:             # exceptions, ahead of both: a part can be picked with .N
          S34E06: S29E05.2
        file_name: Koh-Lanta     # show name in file names and MKV titles; defaults to Sonarr's
        since: 2026-09-24T10:00:00+00:00  # set by the web page when the series gets a service
        release_time: "23:30"    # the service publishes then (local time): the web page tries
        broadcast:               # its own airing dates, in place of Sonarr's (a channel ahead of TVDB):
          from: S01E01           #   the first episode it dates, then every one after it
          start: 2026-09-30      #   that episode's evening,
          time: "20:39"          #   at that time (local),
          every: weekly          #   then weekly on `days` (0 Monday … 6 Sunday), or daily,
          days: [1]
          per_evening: 1         #   so many episodes an evening,
          evenings: {2026-10-07: 2, 2026-10-21: 0}  # but so many on these (0: no broadcast)
          gap: 43                #   the next one of an evening 43 min later (else all at `time`)
        release_gap: 50          # two the same evening: the next one tried 50 min later (its airing)
        release_day: 0           # from then on, every 30 s for 10 min; 1 = the day after airing,
                                 # -3 = three days before it airs (a platform ahead of the channel)
        join_parts: true         # join an episode's parts into one file (default)
        parts: 2                 # each episode comes in 2 parts: wait for all of them (default: any)
        episode_name: joined     # drop it from file names: keep, always, or joined (default)
        ladder: 1080p            # its quality ladder (off: none); else its service's, else the settings'
        download_only: true      # never imported: it waits for an import by hand; else the settings'
    quality_ladders:             # steps tried in order against the episode's tracks (BUILTIN_LADDERS until set)
      - {name: 1080p, steps: [{codec: AVC, range: SDR, min: 1080, max: 1080}]}
    notifications:
      urls: [discord://…, tgram://…]  # Apprise URLs: https://github.com/caronc/apprise#supported-notifications
      success: true              # episode downloaded and handed to Sonarr
      warning: true              # still unavailable a while after airing (once per episode)
      error: true                # Unshackle or Sonarr failed

The automatic sync only goes after new episodes: aired since the series was handed to
Unshackle (`since`), within AUTO_DAYS of airing. Older ones are downloaded by hand,
from the series' episode list in the web page.

Each episode downloads into its own folder of the downloads folder, named after the
TVDB id and SxxEyy. That folder only survives when a file landed in it, so it doubles as
the "already downloaded" marker: an episode Sonarr has not imported yet is not
downloaded twice, and one the service does not offer yet is retried next run.

Before Sonarr imports it, an episode the service split into parts (Unshackle names
them SxxEyy.Part.N) is joined back into one file, and the file and its MKV title get
Sonarr's show name and numbering. The import names the series and episode by id, so
it works whatever the service calls the show.
"""

import bisect
import contextlib
import copy
import errno
import hashlib
import itertools
import json
import queue
import os
import re
import shutil
import subprocess
import sys
import threading
import unicodedata
import uuid
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import apprise
import requests
import yaml

from unshacklarr import i18n, jobs, options
from unshacklarr.backend import (
    TERMINAL,
    TERMINAL_AUTHENTICATION_STATES,
    Unshackle,
    UnshackleError,
    authentication_observation,
)
from unshacklarr.cdm import NO_CDM
from unshacklarr.files import no_credentials, read_json, write_atomic
from unshacklarr.push import Push


def default_data_dir() -> Path:
    """DownStream's folder for this system, or the one an install from before the rename already has."""
    if os.name == "nt":
        base, new, old = Path(os.environ.get("APPDATA", Path.home())), "DownStream", "Unshacklarr"
    elif sys.platform == "darwin":
        base, new, old = Path.home() / "Library" / "Application Support", "DownStream", "Unshacklarr"
    else:
        base, new, old = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"), "downstream", "unshacklarr"
    return base / old if (base / old).is_dir() and not (base / new).exists() else base / new


def env(name: str, default: str = "") -> str:
    """DOWNSTREAM_<name>, or UNSHACKLARR_<name> as it was called before: an install that set the old one keeps it."""
    return os.environ.get(f"DOWNSTREAM_{name}") or os.environ.get(f"UNSHACKLARR_{name}") or default


# Everything DownStream keeps: config.yaml, the download history, caches.
DATA = Path(env("DATA") or default_data_dir())
CONFIG_FILE = DATA / "config.yaml"
WARNED_FILE = DATA / "warned.json"
SEEN_FILE = DATA / "availability.json"  # per episode: last try it was not out yet, first try it was
RUNS_DIR = DATA / "runs"
AUTHENTICATION_FILE = DATA / "authentication.json"
AUTHENTICATION_SESSIONS_FILE = DATA / "authentication-sessions.json"
AUTHENTICATION_CLEARS_FILE = DATA / "authentication-cleared.json"  # when Unshackle's saved sign-ins were last cleared
ALL_SERVICES = "*"
authentication_lock = threading.Lock()
authentication_sessions_lock = threading.Lock()
authentication_session_locks: dict[str, tuple[threading.Lock, int]] = {}
AUTHENTICATION_SERVICE_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
AUTHENTICATION_BACKEND_RE = re.compile(r"[\w][\w .-]{0,39}")
AUTHENTICATION_SESSION_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
AUTHENTICATION_BACKEND_IDENTITY_RE = re.compile(r"[0-9a-f]{64}")
AUTHENTICATION_CLEANUP_ID_RE = re.compile(r"[0-9a-f]{32}")
AUTHENTICATION_CLEANUPS_KEY = ".cleanup"
AUTHENTICATION_CLEANUP_RETRY_SECONDS = 30
authentication_cleanup_retry_at = 0.0
authentication_cleanup_retry_index = 0
authentication_cleanup_retry_owners: tuple[str, ...] = ()
INBOX_FILE = DATA / "inbox.json"  # every notification, for the page's bell: {"read_at": iso, "items": [...]}
INBOX_KEEP, INBOX_DAYS = 200, 60
inbox_lock = threading.Lock()
SERVICE_CHECKS_FILE = DATA / "service_checks.json"  # the daily check of each service: when it last ran, and its results
SENT_FILE = DATA / "notifications_sent.json"  # the last messages sent out, and whether each address took them
HELD_FILE = DATA / "notifications_held.json"  # what came in the quiet hours, sent together once they end
SENT_KEEP = 20
sent_lock = threading.Lock()

# Everything a user sets, from the web page's Settings (the `settings:` section of
# config.yaml). The environment fills in only what that section leaves empty: a Docker
# setup can start from it.
SETTINGS_DEFAULTS = {
    "unshackle_mode": "",        # local: start unshackle serve here; remote: use one at unshackle_url
    "unshackle_command": "",     # local: the Unshackle command, when it is not on the PATH
    "unshackle_url": "",
    "unshackle_api_key": "",
    "downloads": "",             # the downloads folder, as DownStream sees it
    "unshackle_downloads": "",   # the same folder, as unshackle serve sees it (empty: the same path)
    "cookies_dir": "",           # Unshackle's Cookies folder, as DownStream sees it (local: asked to unshackle)
    "cache_dir": "",             # Unshackle's Cache folder, as DownStream sees it (local: asked to unshackle)
    "unshackle_config_dir": "",  # the folder of unshackle.yaml, WVDs and PRDs, as DownStream sees it (local: asked)
    "unshackle_temp_dir": "",    # Unshackle's work folder (directories: temp), read only: how far a mux is (local: asked)
    "sonarr_name": "",           # the main Sonarr's name where libraries are named (empty: Sonarr)
    "sonarr_url": "",
    "sonarr_public_url": "",     # Sonarr in the browser, for links (empty: sonarr_url, when a browser can reach it)
    "sonarr_api_key": "",
    "sonarr_downloads": "",      # the same folder, as Sonarr sees it (empty: the same path)
    "country": "US",             # where you watch: Schedule shows its services
    "timezone": "UTC",           # release times and the sync clock
    "language": "en",            # what notifications are written in (the page has its own, per browser)
    "tmdb_api_key": "",
    "sync_every_hours": 2,
    "auto_days": 14,             # the automatic sync gives up on an episode this long after airing
    "late_warning_hours": 24,    # a warning when an episode is still missing this long after airing; 0: never
    "burst_every_seconds": 30,   # at a series' release time, a try every…
    "burst_minutes": 10,         # … for this long
    "leftovers_days": 14,        # what waits in the downloads folder goes after this long (0: never)
    "downloads_at_once": 0,      # per Unshackle server: episodes downloading together (0: as many as serve takes)
    "history_keep": 300,
    "history_days": 60,
    "backup_every_days": 0,      # the settings saved in the data folder's backups/ this often, in days (0: never)
    "backup_keep": 14,           # the newest so many automatic backups kept, older ones deleted
    "backup_remote": "",         # each automatic backup also sent, encrypted, to: "webdav" or "s3" ("": nowhere)
    "backup_remote_url": "",     # the WebDAV folder, or the S3 endpoint (https://s3.eu-west-1.amazonaws.com)
    "backup_remote_user": "",    # the WebDAV user name, or the S3 access key
    "backup_remote_secret": "",  # the WebDAV password, or the S3 secret key
    "backup_remote_bucket": "",  # S3: the bucket, a folder in it allowed ("backups/unshacklarr")
    "backup_remote_region": "",  # S3: its region (empty: us-east-1; Cloudflare R2: auto)
    "backup_passphrase": "",     # what encrypts the backups sent away, and decrypts them for a restore
    "proxy_auth_header": "",     # a reverse proxy's login: this header names the user (Remote-User), believed only
    "proxy_auth_from": "",       # from these addresses (172.18.0.0/16, 10.0.0.5): the proxy's own, also whose X-Real-IP is believed
    "min_free_gb": 0,            # nothing is downloaded while the downloads folder has less room (GB); 0: never checked
    "audio_accept": "",          # a download must have one of these audio languages ("fr, en"); empty: the first asked for
    "audio_prefer": "",          # the audio language to upgrade to: an episode without it is got again once it comes
    "upgrade_days": 30,          # for so many days after its download, checked once a day
    "upgrade_recheck_days": 30,  # Upgrades: an episode's last answer is kept this long before it is asked again (0: always ask)
    "upgrade_max_age_years": 0,  # Upgrades: only episodes aired in the last N years (0: all)
    "upgrade_check_days": 7,     # Upgrades: a full check by itself every N days (0: only when Check is clicked)
    "upgrade_recheck_spread": 25,  # Upgrades: each episode's answer kept up to this % less, so they don't all fall due at once
    "upgrade_check_new": False,  # Upgrades: a series set up with files already on disk is checked once at its Save
    "upgrade_other_groups": False,  # Upgrades: a file from another release group than ours is replaced by the same step too
    "upgrade_mode": "redownload",  # once the preferred audio comes: download the episode again, or add_track (its audio only, added)
    "library_sonarr_root": "",   # add_track reads the library's file: its folder as Sonarr sees it (/tv)…
    "library_local_root": "",    # …and as DownStream sees it (/mnt/tv); both empty: the same path
    "add_track_other_source": "ask",  # a file not named as from the series' service: ask in the bell, or "add" anyway
    "release_learn": False,      # set a series' release time from when its episodes come out, once it is clear
    "download_from": "",         # the automatic sync downloads only from…
    "download_to": "",           # …to (local time, "01:00" to "07:00"); empty: any time
    "download_window_bursts": False,  # release-time downloads follow the download window too
    "spoiler_free": False,       # the page blurs episode titles until clicked (a series can say otherwise)
    "subs_accept": "",           # and one of these subtitle languages, forced ones aside ("fr"); empty: not checked
    "debug": False,              # Activity's output says more: every call to Sonarr, the job as serve reports it
    "download_only": False,      # downloaded and tidied, never handed to Sonarr: imported by hand (a series can say otherwise)
    "backends": [],              # other unshackle serve: [{name, url, api_key, downloads (as that serve sees the folder)}]
    "quality_ladder": "",        # the quality ladder every series downloads by (a service or a series can pick another)
    "sonarrs": [],               # other Sonarr instances (a 4K one): [{name, url, api_key, downloads, quality_ladder, download_only}]
    "after_download_url": "",    # each episode downloaded is posted there as JSON, for a script of yours
}
SETTINGS_FROM_ENV = {
    "unshackle_url": "UNSHACKLE_URL", "unshackle_api_key": "UNSHACKLE_API_KEY", "downloads": "DOWNLOADS",
    "unshackle_downloads": "UNSHACKLE_DOWNLOADS", "cookies_dir": "COOKIES_DIR", "cache_dir": "CACHE_DIR", "unshackle_config_dir": "UNSHACKLE_CONFIG_DIR",
    "unshackle_temp_dir": "UNSHACKLE_TEMP_DIR", "sonarr_url": "SONARR_URL", "sonarr_api_key": "SONARR_API_KEY",
    "sonarr_downloads": "SONARR_DOWNLOADS", "timezone": "TZ",
}

UNSHACKLE = Unshackle(DATA)
PUSH = Push(DATA)  # the web app's own notifications, on the devices that allowed them


_READ = {"stamp": None, "config": {}}  # the file parsed once per change: a read per series was 50 ms each


def read_file() -> dict:
    try:
        st = CONFIG_FILE.stat()
    except FileNotFoundError:
        return {}
    stamp = (st.st_mtime_ns, st.st_size)
    if _READ["stamp"] != stamp:
        text = CONFIG_FILE.read_text(encoding="utf8")
        _READ.update(stamp=stamp, config=yaml.load(text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)) or {})
    return copy.deepcopy(_READ["config"])  # the callers' own to change


def load_settings(config: dict | None = None) -> dict:
    config = read_file() if config is None else config
    from_env = {k: os.environ[v] for k, v in SETTINGS_FROM_ENV.items() if os.environ.get(v)}
    own = {k: v for k, v in (config.get("settings") or {}).items() if v not in (None, "")}
    return {**SETTINGS_DEFAULTS, **from_env, **own}


def apply_settings(settings: dict) -> None:
    """Set the module's working values; the web page calls it again after a save."""
    global SETTINGS, SONARR, HEADERS, DOWNLOADS, LOCAL, LATE_AFTER, AUTO_DAYS, RUNS_KEEP, RUNS_MAX_DAYS, DEBUG, BACKENDS, SONARRS
    SETTINGS = settings
    DEBUG = settings.get("debug") in (True, "true", "on", 1)
    SONARR = str(settings["sonarr_url"]).rstrip("/")
    HEADERS = {"X-Api-Key": str(settings["sonarr_api_key"])}
    DOWNLOADS = Path(str(settings["downloads"]) or DATA / "downloads")
    try:
        LOCAL = ZoneInfo(str(settings["timezone"]))
    except (KeyError, ValueError):
        LOCAL = ZoneInfo("UTC")
    LATE_AFTER = timedelta(hours=float(settings["late_warning_hours"]))
    AUTO_DAYS = float(settings["auto_days"])
    RUNS_KEEP, RUNS_MAX_DAYS = int(settings["history_keep"]), int(settings["history_days"])
    UNSHACKLE.configure(settings)
    # built aside, then swapped in at once: a download starting meanwhile finds its server and its Sonarr, never none
    backends: dict[str, Unshackle] = {}
    for b in settings.get("backends") or []:
        other = Unshackle(DATA)
        other.name = b["name"]
        # its downloads folder empty: as the main serve sees it (both mount it alike), not as DownStream does
        other.configure({"unshackle_mode": "remote", "unshackle_url": b.get("url"), "unshackle_api_key": b.get("api_key"),
                         "unshackle_downloads": b.get("downloads") or settings.get("unshackle_downloads")})
        backends[b["name"]] = other
    sonarrs: dict[str, dict] = {}
    for i in settings.get("sonarrs") or []:
        sonarrs[i["name"]] = {"name": i["name"], "url": str(i.get("url") or "").rstrip("/"), "api_key": str(i.get("api_key") or ""),
                              "downloads": str(i.get("downloads") or ""), "quality_ladder": str(i.get("quality_ladder") or ""),
                              "download_only": i.get("download_only"),
                              # its library, for Add audio track; both empty: the main Sonarr's
                              "library_sonarr_root": str(i.get("library_sonarr_root") or ""),
                              "library_local_root": str(i.get("library_local_root") or "")}
    BACKENDS, SONARRS = backends, sonarrs


BACKENDS: dict[str, Unshackle] = {}  # the other unshackle serve, by name
# Other Sonarr instances (a 4K one beside the 1080p one), by name: the series set up here are downloaded for each of
# them too, when it has them, with its own quality ladder and import. While a download is for one, `on_instance`
# says so to everything that talks to Sonarr or names a folder.
SONARRS: dict[str, dict] = {}
_instance = threading.local()


def instance() -> dict | None:
    """The other Sonarr this thread downloads for; None: the main one."""
    return getattr(_instance, "on", None)


@contextlib.contextmanager
def on_instance(inst: dict | None):
    before = instance()
    _instance.on = inst
    try:
        yield
    finally:
        _instance.on = before


def sonarr_url() -> str:
    return instance()["url"] if instance() else SONARR


def sonarr_headers() -> dict:
    return {"X-Api-Key": instance()["api_key"]} if instance() else HEADERS


def backend_named(name: str | None) -> Unshackle:
    return BACKENDS.get(name or "", UNSHACKLE)


def has_service(backend: Unshackle, tag: str) -> bool | None:
    """Whether that serve lists the service; None when it can't be asked (down, a wrong key)."""
    try:
        return any(s["tag"] == tag for s in backend.services())
    except UnshackleError:
        return None


def backend_for(tag: str, config: dict | None = None) -> Unshackle:
    """The unshackle serve a service downloads with: the one Per service picks for it, else the main one, else
    the first other one that has it."""
    config = read_file() if config is None else config
    chosen = ((config.get("service_defaults") or {}).get(tag) or {}).get("backend")
    if chosen in BACKENDS:
        return BACKENDS[chosen]
    if BACKENDS and has_service(UNSHACKLE, tag) is False:  # down, it stays where it is set up: it fails there, saying why
        return next((b for b in BACKENDS.values() if has_service(b, tag)), UNSHACKLE)
    return UNSHACKLE


def all_services() -> list[dict]:
    """Every service a series can pick: the main unshackle serve's, then those only another one has (with its name)."""
    services = list(UNSHACKLE.services())
    have = {s["tag"] for s in services}
    for name, other in BACKENDS.items():
        try:
            extra = other.services()
        except UnshackleError:
            continue
        services += [{**s, "backend": name} for s in extra if s["tag"] not in have]
        have |= {s["tag"] for s in extra}
    return services


apply_settings(load_settings())


def seen_by(setting: str, folder: Path, settings: dict | None = None) -> str:
    """A folder of the downloads folder, as Unshackle (its settings: another serve's) or Sonarr sees it."""
    if setting == "sonarr_downloads" and settings is None and (inst := instance()):  # another Sonarr: as it sees the folder
        settings = {"sonarr_downloads": inst["downloads"] or SETTINGS.get("sonarr_downloads")}  # empty: as the main one
    configured = str((SETTINGS if settings is None else settings).get(setting) or "")
    if not configured:
        return str(folder)
    base = configured.rstrip("/\\")
    target, root = folder.resolve(), DOWNLOADS.resolve()
    if target == root:
        return base or "/"
    suffix = target.relative_to(root).as_posix() if target.is_relative_to(root) else folder.name
    return f"{base}/{suffix}"


LEVELS = {"success": apprise.NotifyType.SUCCESS, "warning": apprise.NotifyType.WARNING, "error": apprise.NotifyType.FAILURE}
# Discord gets a card of its own (colour, poster, fields), not Apprise's plain text under Apprise's logo
DISCORD_WEBHOOK = re.compile(r"^(?:https://(?:[\w-]+\.)?discord(?:app)?\.com/api/webhooks/|discord://)(\d+)/([\w-]+)")
COLOURS = {"success": 0x3FB97A, "warning": 0xE6B94A, "error": 0xE2574C}


def discord_payload(level: str, title: str, message: str, details: dict | None = None) -> dict:
    """A notification as a Discord embed: what happened above, the series and episode as its title, the
    message, then the service, size and time side by side, the series' poster by it."""
    kind, sep, what = re.split(r"(: |：)", title, maxsplit=1) if re.search(r": |：", title) else (title, "", "")  # "：" in Chinese and Japanese
    embed = {"author": {"name": kind if sep else "DownStream"}, "title": (what if sep else title)[:256],
             "description": message[:4000], "color": COLOURS[level], "footer": {"text": "DownStream"},
             "timestamp": datetime.now(timezone.utc).isoformat()}
    details = details or {}
    fields = [(name, details.get(key)) for name, key in (("Service", "service"), ("Size", "size"), ("Took", "took"))]
    if any(v for _, v in fields):
        embed["fields"] = [{"name": i18n.tr(name, SETTINGS.get("language", "en")), "value": str(v), "inline": True} for name, v in fields if v]
    if details.get("poster"):
        embed["thumbnail"] = {"url": details["poster"]}
    return {"username": "DownStream", "embeds": [embed]}


def human_time(seconds: float) -> str:
    seconds = round(seconds)
    return f"{seconds} s" if seconds < 60 else f"{seconds // 60} min {seconds % 60:02} s" if seconds < 3600 else f"{seconds // 3600} h {seconds % 3600 // 60:02} min"


def episode_details(ep: dict, show: dict, run: "EpisodeRun | None" = None) -> dict:
    """What a notification card shows beside its text: the service, and for a download its size and time."""
    card = run.card if run else {}
    took = (parse_time(card["ended"]) - parse_time(card["started"])).total_seconds() if card.get("ended") and card.get("started") else None
    poster = next((i.get("remoteUrl") for i in (ep.get("series") or {}).get("images") or [] if i.get("coverType") == "poster"), None)
    return {"service": show.get("service"), "size": card.get("size") and f"{card['size'] / 2**30:.1f} GB",
            "took": took and human_time(took), "poster": poster}


def notification_urls(settings: dict) -> list[str]:
    """Apprise URLs; a Discord webhook saved before them counts as one (Apprise reads it as is)."""
    urls = [u for u in settings.get("urls") or [] if u]
    return urls or ([settings["discord_webhook"]] if settings.get("discord_webhook") else [])


def read_inbox(strict: bool = False) -> dict:
    return read_json(INBOX_FILE, {"read_at": None, "items": []}, strict)


def change_inbox(change) -> dict:
    """Read, change and write the inbox under its lock; what was written."""
    with inbox_lock:
        inbox = read_inbox(strict=True)
        change(inbox)
        too_old = (datetime.now(timezone.utc) - timedelta(days=INBOX_DAYS)).isoformat()
        inbox["items"] = [i for i in inbox["items"] if i["at"] >= too_old][:INBOX_KEEP]
        write_atomic(INBOX_FILE, json.dumps(inbox))
        return inbox


def inbox_add(level: str, title: str, message: str, action: dict | None = None, batch: str | None = None,
              key: str | None = None, service: str | None = None) -> None:
    title, message = no_credentials(title), no_credentials(message)
    item = {"id": uuid.uuid4().hex[:12], "at": datetime.now(timezone.utc).isoformat(), "level": level, "title": title, "message": message[:4000]}
    if action:
        item["action"] = action
    if batch:
        item["batch"] = batch  # from a job: the bell groups its lines by job
    if key:
        item["key"] = key  # the same problem told again ("expire in 4 days", then 3): its new line replaces the old one
    if service:
        item["service"] = service  # the page opens that service's row in Settings › Services & Devices › Services

    def add(inbox):
        inbox["items"] = [item, *(i for i in inbox["items"] if not key or i.get("key") != key)]
    change_inbox(add)


def inbox_resolve(key: str) -> None:
    """The action with this code (or id) is done: no longer waiting for the person."""
    def done(inbox):
        for i in inbox["items"]:
            action = i.get("action") or {}
            if key and key in (action.get("code"), action.get("id")):
                i["action"]["done"] = True
    change_inbox(done)


def close_question(key: str) -> None:
    """inbox_resolve for a run: the bell lagging behind (full disk) must not stop the run itself."""
    try:
        inbox_resolve(key)
    except OSError as e:
        print(f"Inbox not written: {e}", file=sys.stderr)


ALL_LEVELS = ("success", "warning", "error")
APPS = [(r"discord(app)?\.com/api/webhooks|^discord:", "Discord"), (r"^tgram:", "Telegram"), (r"^ntfys?:", "ntfy"), (r"^pover:", "Pushover"),
        (r"^slack:|hooks\.slack\.com", "Slack"), (r"^mailtos?:", "E-mail"), (r"^gotifys?:", "Gotify"), (r"^matrixs?:", "Matrix"),
        (r"^signals?:", "Signal"), (r"^whatsapp:", "WhatsApp")]


def app_of(url: str) -> str:
    """An address by the app's name only: the address itself holds its secret."""
    return next((name for pattern, name in APPS if re.search(pattern, url)), url.split(":")[0])


def notification_targets(settings: dict) -> list[dict]:
    """Where messages go: [{url, levels}]; addresses saved before levels per address take them all."""
    if settings.get("targets"):
        return [t for t in settings["targets"] if t.get("url")]
    return [{"url": u, "levels": list(ALL_LEVELS)} for u in notification_urls(settings)]


def quiet_time(value) -> str | None:
    """A quiet-hours time as "HH:MM". Typed without quotes in the file, YAML reads 23:00 as the number 1380 (minutes)
    but 08:00 as text: the number is turned back. None for anything else."""
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 24 * 60:
        return f"{value // 60:02}:{value % 60:02}"
    return value if isinstance(value, str) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value) else None


def in_quiet_hours(settings: dict, now: datetime | None = None) -> bool:
    """Within the quiet hours ("23:00" to "08:00", over midnight or not), in the chosen time zone.
    Times that cannot be read: no quiet hours."""
    quiet = settings.get("quiet") or {}
    start, end = quiet_time(quiet.get("from")), quiet_time(quiet.get("to"))
    if not start or not end or start == end:
        return False
    now = (now or datetime.now(timezone.utc)).astimezone(LOCAL).strftime("%H:%M")
    return start <= now < end if start < end else now >= start or now < end


def send_to(url: str, level: str, title: str, message: str, details: dict | None = None) -> str | None:
    """One message to one address; None when it went through, else why not, in a line."""
    try:
        if hook := DISCORD_WEBHOOK.match(url):
            requests.post(f"https://discord.com/api/webhooks/{hook[1]}/{hook[2]}", json=discord_payload(level, title, message, details),
                          timeout=15).raise_for_status()
            return None
        sender = apprise.Apprise()
        if not sender.add(url):
            return "Not an address Apprise knows"
        with apprise.LogCapture(level=apprise.logging.WARNING) as said:
            if sender.notify(title=title, body=message[:4000], notify_type=LEVELS[level]):
                return None
            lines = [line.strip() for line in said.getvalue().splitlines() if line.strip()]
        return (lines[-1] if lines else "The service refused it")[:200]
    except requests.RequestException as e:
        # the error names the URL, or only its path (/api/webhooks/<id>/<token>): its secret either way
        return re.sub(r"/api/webhooks/\S+", "/api/webhooks/…", re.sub(r"https?://\S+", "the webhook", str(e)))[:200]
    except Exception as e:  # never let a notification stop a download
        print(f"Notification delivery failed: {type(e).__name__}: {no_credentials(e)}", file=sys.stderr)
        return "DownStream could not send this notification. Check its log."


def note_sent(level: str, title: str, to: list[dict]) -> None:
    with sent_lock:
        try:
            log = [{"at": datetime.now(timezone.utc).isoformat(), "level": level, "title": title, "to": to},
                   *read_json(SENT_FILE, [], strict=True)][:SENT_KEEP]
            write_atomic(SENT_FILE, json.dumps(log))
        except OSError as e:
            print(f"Sent notifications not written: {e}", file=sys.stderr)


def deliver(settings: dict, level: str, title: str, message: str, details: dict | None = None, push: bool = True,
            device_failed: list | None = None) -> bool:
    """Out to this device (unless it has it already) and to each address that takes this level; what each said is kept.
    device_failed gets an item when the push to this device raised."""
    to = []
    try:
        if push and PUSH.send(title, message):
            to.append({"app": "This device", "ok": True})
    except Exception as e:
        print(f"Push notification not sent: {e}", file=sys.stderr)
        if device_failed is not None:
            device_failed.append(True)
        to.append({"app": "This device", "ok": False, "error": no_credentials(e)[:200]})
    for target in notification_targets(settings):
        if level not in (ALL_LEVELS if target.get("levels") is None else target["levels"]):  # [] is every box unticked: nothing
            continue
        error = send_to(target["url"], level, title, message, details)
        if error:
            print(f"A notification could not be sent ({app_of(target['url'])}): {title}: {error}", file=sys.stderr)
        to.append({"app": app_of(target["url"]), "ok": not error, **({"error": error} if error else {})})
    if to:
        note_sent(level, title, to)
    return any(t["ok"] for t in to if t["app"] != "This device")


def notify_series(show: dict | None, settings: dict, level: str, title: str, message: str, *args, **kwargs) -> bool:
    """An episode's notification, as its series asks (notify: all, failures or none): the bell keeps them all, only
    what the series lets through goes out."""
    mode = (show or {}).get("notify") or "all"
    if mode == "none" or (mode == "failures" and level != "error"):
        try:
            inbox_add(level, title, message, kwargs.get("action"), kwargs.get("batch"))
        except OSError as e:
            print(f"Inbox not written: {e}", file=sys.stderr)
        return False
    return notify(settings, level, title, message, *args, **kwargs)


def after_download(ep: dict, show: dict, run, files: list[str], imported: bool) -> None:  # run: an EpisodeRun
    """Settings, Notifications, After download: the episode just downloaded, posted as JSON for a script of yours (it
    moves, uploads or files it). Its file as Sonarr sees it: in the library once imported, else in the downloads."""
    url = str(SETTINGS.get("after_download_url") or "")
    if not url:
        return
    if imported:  # where Sonarr put it
        try:
            got = sonarr_get(f"episode/{ep['id']}")
            files = [sonarr_get(f"episodefile/{got['episodeFileId']}")["path"]] if got.get("episodeFileId") else files
        except (requests.RequestException, KeyError, ValueError) as e:
            trace(f"After download: Sonarr's file not read ({type(e).__name__})")
    payload = {"event": "downloaded", "imported": imported, "sonarr": (instance() or {}).get("name", ""),
               "series": {"tvdbId": ep["series"].get("tvdbId"), "title": ep["series"].get("title"), "sonarrId": ep["series"].get("id")},
               "episode": {"id": ep.get("id"), "season": ep.get("seasonNumber"), "number": ep.get("episodeNumber"),
                           "code": run.card.get("sxxeyy"), "title": ep.get("title")},
               "service": show.get("service"), "run": run.id,
               "files": [{"path": f, "name": Path(f.replace("\\", "/")).name} for f in files]}

    def post() -> None:
        try:
            requests.post(url, json=payload, timeout=30).raise_for_status()
        except requests.RequestException as e:  # never its URL: it may hold a token
            print(f"After download: the webhook failed ({type(e).__name__}"
                  f"{f' {e.response.status_code}' if getattr(e, 'response', None) is not None else ''})", file=sys.stderr)
    threading.Thread(target=post, name="after-download", daemon=True).start()


def notify(settings: dict, level: str, title: str, message: str, action: dict | None = None, batch: str | None = None,
           details: dict | None = None, key: str | None = None, service: str | None = None) -> bool:
    if action and action.get("url"):
        message = "Open the action in DownStream to continue."
    title, message = no_credentials(title), no_credentials(message)
    try:
        inbox_add(level, title, message, action, batch, key, service)  # the page's bell keeps them all, whatever goes out
    except OSError as e:
        print(f"Inbox not written: {e}", file=sys.stderr)
    if not settings.get(level, True):
        return False
    lang = SETTINGS.get("language", "en")  # the bell above keeps English: the page translates it itself
    title, message = i18n.tr_lines(title, lang), i18n.tr_lines(message, lang)
    if in_quiet_hours(settings):  # kept for the end of the quiet hours; a question waiting for you goes at once
        if not action:
            try:
                with sent_lock:
                    write_atomic(HELD_FILE, json.dumps([*read_json(HELD_FILE, [], strict=True), {"level": level, "title": title}]))
                return False
            except OSError as e:  # a full disk: sent now rather than lost, and never the job stopped for it
                print(f"Quiet hours: could not hold a message, sending it now: {no_credentials(e)}", file=sys.stderr)
    return deliver(settings, level, title, message, details)


held_pushed: list | None = None  # the summary the devices already have, while an address still fails to take it
HELD_TRIES = 60  # tried each minute: an hour, then a summary no address takes is given up
held_failures, held_tried = 0, None  # the failed tries of this very summary: new messages held start it afresh


def send_held(settings: dict) -> bool:
    """The quiet hours are over: what came meanwhile, in one message."""
    global held_pushed, held_failures, held_tried
    if in_quiet_hours(settings):
        return False
    held = read_json(HELD_FILE, [])
    if not held:
        return False
    if held != held_tried:
        held_failures, held_tried = 0, held
    worst = "error" if any(h["level"] == "error" for h in held) else "warning" if any(h["level"] == "warning" for h in held) else "success"
    lines = [f"{'✓' if h['level'] == 'success' else '!' if h['level'] == 'warning' else '✗'} {h['title']}" for h in held[:30]]
    more = f"\n…and {len(held) - 30} more" if len(held) > 30 else ""
    title = f"During the quiet hours: {len(held)} message{'s' if len(held) > 1 else ''}"
    device_failed: list = []
    delivered = deliver(settings, worst, i18n.tr_lines(title, SETTINGS.get("language", "en")), "\n".join(lines) + more,
                        push=held != held_pushed, device_failed=device_failed)
    if not device_failed:  # a push that raised is tried again with the next attempt
        held_pushed = held
    takes = any(worst in (ALL_LEVELS if t.get("levels") is None else t["levels"]) for t in notification_targets(settings))
    held_failures = 0 if delivered else held_failures + 1
    given_up = takes and held_failures >= HELD_TRIES
    if given_up:  # an address gone for good (a deleted webhook) must not be asked every minute forever
        print(f"Quiet hours: gave up sending the summary of {len(held)} held messages after {HELD_TRIES} tries", file=sys.stderr)
    if delivered or not takes or given_up:  # sent, or no address takes it: else kept, tried again next minute
        with sent_lock:
            try:
                current = read_json(HELD_FILE, [], strict=True)
            except OSError as e:  # unreadable for a moment: kept, and the devices not pushed it again next minute
                print(f"Quiet hours: could not read the held messages back: {no_credentials(e)}", file=sys.stderr)
                return delivered
            held_pushed, held_failures = None, 0
            rest = current[len(held):] if current[:len(held)] == held else current  # what came while it was going out stays
            if rest:
                write_atomic(HELD_FILE, json.dumps(rest))
            else:
                HELD_FILE.unlink(missing_ok=True)
    return delivered


def missing_episodes(now: datetime | None = None) -> list[dict]:
    """Monitored episodes without a file that aired within the automatic sync's reach (AUTO_DAYS): Sonarr's
    calendar for those days, not its whole wanted list, which runs to the library's every gap."""
    now = now or datetime.now(timezone.utc)
    episodes = sonarr_get("calendar", start=(now - timedelta(days=AUTO_DAYS + 1)).isoformat(), end=now.isoformat(),
                          includeSubresources="series", includeUnmonitored="false")
    return [ep for ep in episodes if not ep.get("hasFile") and ep.get("monitored", True) and ep["series"].get("monitored", True)]


SONARR_IDS_PER_REQUEST = 200  # every id sits in the URL: a few hundred would make one a web server refuses


def chosen_episodes(ids: list[int]):
    """Episodes picked by hand in the web page, shaped like /wanted/missing records."""
    ids = list(dict.fromkeys(ids))  # one id twice, in two groups, would come back twice
    episodes = [ep for start in range(0, len(ids), SONARR_IDS_PER_REQUEST)
                for ep in sonarr_get("episode", episodeIds=ids[start:start + SONARR_IDS_PER_REQUEST], includeSubresources="series")]
    return sorted(episodes, key=lambda e: (e["seriesId"], e["seasonNumber"], e["episodeNumber"]))


current = threading.local()  # the download attempt this thread works on: what trace() writes to
# Episodes picked together wait for the one before them: episode id -> a card for Activity, meanwhile
waiting: dict[int, dict] = {}
unqueued: set[tuple[str | None, int]] = set()  # (job, episode) taken out of that job's queue from Activity: skipped when its turn comes


# A job's episode list, while it runs: an episode queued again is added to it, until the last is taken
running_jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()
capacity_lock = threading.Lock()
reserved_starts: set[str] = set()


def reserve_start(batch: str, limit: int) -> bool:
    with capacity_lock:
        if batch in reserved_starts or len(running_jobs) + len(reserved_starts) >= limit:
            return False
        reserved_starts.add(batch)
        return True


def release_reserved_start(batch: str) -> None:
    with capacity_lock:
        reserved_starts.discard(batch)

paused_jobs: set[str] = set()  # jobs paused from Activity: the download going on ends, the next waits
batch_jobs: dict[str, list[dict]] = {}  # every sync running under a batch, oldest first: a retry with another Replace runs beside its job


job_options: dict[str, dict] = {}  # job -> {"options", "service_options"} set in Activity for its episodes still to come


def with_job_options(show: dict, batch: str | None) -> dict:
    """The series as this job downloads it: the options set for the job over the series' own (false turns one off)."""
    return with_options(show, job_options.get(batch) if batch else None)


def with_options(show: dict, extra: dict | None) -> dict:
    """The series with these options over its own: {"options", "service_options"} (false or "" turns one off)."""
    if not extra:
        return show
    return {**show, "options": {**(show.get("options") or {}), **(extra.get("options") or {})},
            "service_options": {**(show.get("service_options") or {}), **(extra.get("service_options") or {})}}


QUEUE_FILE = DATA / "queue.json"
JOBS_FILE = DATA / "jobs.json"
_DEFAULT_JOBS_FILE = JOBS_FILE
pause_all_active = False


def job_store() -> jobs.JobStore:
    path = JOBS_FILE if JOBS_FILE != _DEFAULT_JOBS_FILE or JOBS_FILE.parent == QUEUE_FILE.parent else QUEUE_FILE.with_name("jobs.json")
    return jobs.JobStore(path)


def ensure_durable_store_migrated(store: jobs.JobStore) -> tuple[jobs.DownstreamJob, ...]:
    return store.migrate_legacy_queue(QUEUE_FILE)


def save_queue(last: str | None = None) -> str:
    store = job_store()
    records = ensure_durable_store_migrated(store)
    with jobs_lock:
        for job in records:
            if job.state not in jobs.ACTIVE_JOB_STATES:
                continue
            if not pause_all_active and job.id in paused_jobs and job.state == "waiting":
                store.set_job_paused(job.id, True)
            if job.id in job_options:
                override = job_options[job.id]
                if job.request.runtime_options().get("options") != override:
                    store.set_job_options(job.id, override)
    try:
        return store.path.read_text()
    except FileNotFoundError:
        return last or ""


def set_durable_pause_all(paused: bool) -> tuple[jobs.DownstreamJob, ...]:
    store = job_store()
    try:
        ensure_durable_store_migrated(store)
    except jobs.LegacyQueueConversionError:
        if store.path.exists():
            raise
        return ()
    return store.pause_all() if paused else store.resume_all()


def pause_all() -> None:
    global pause_all_active
    with jobs_lock, slots:
        held = set_durable_pause_all(True)
        pause_all_active = True
        paused_jobs.update(running_jobs)
        paused_jobs.update(job.id for job in held)
        for card in waiting.values():
            card["paused"] = True
        for batch in job_order:
            if batch not in slot_active:
                release_job(batch, keep_place=True)
        slots.notify_all()


def resume_all() -> None:
    global pause_all_active
    with jobs_lock, slots:
        resumed = set_durable_pause_all(False)
        pause_all_active = False
        paused_jobs.difference_update(running_jobs)
        paused_jobs.difference_update(job.id for job in resumed)
        for card in waiting.values():
            card["paused"] = False
        for job in resumed:
            if job.id not in job_order:
                number_job(job.id, job.request.effective_options.get("kind") == "retry")
        for line in slot_line.values():
            line.sort(key=lambda batch: job_order.get(batch, float("inf")))
        slots.notify_all()


def durable_child(batch: str | None, episode_id: int | None, sonarr: str | None = None) -> jobs.JobChild | None:
    if not batch or episode_id is None:
        return None
    job = job_store().get_job(batch)
    if job is None:
        return None
    item_id = jobs.episode_item(sonarr or None, episode_id).id
    return next((child for child in job.children if child.request.id == item_id), None)


def observe_attempt(record: dict, attempt_id: str) -> jobs.AttemptObservation:
    status: object = record.get("status")
    match status:
        case "failed":
            reason = job_cause({**record, "error_message": str(record.get("error_message") or record.get("error") or "")})
            code = "FILES_REFUSED" if FILES_REFUSED.search(reason) else str(record.get("error_code") or "")
            failure = jobs.classify_failure(reason, error_code=code,
                                            phase=str(record.get("phase") or ""), stage=str(record.get("stage") or ""))
            return jobs.AttemptObservation(status, failure, attempt_id)
        case "queued" | "downloading" | "completed" | "cancelled":
            return jobs.AttemptObservation(status, attempt_id=attempt_id)
        case _:
            return jobs.AttemptObservation("unreachable")


SUBMISSION_CLOCK_SKEW = timedelta(seconds=60)


def recover_submission(submission: jobs.Submission, child: jobs.JobChild | None = None) -> jobs.AttemptObservation:
    try:
        backend = backend_named(submission.backend)
        records = job_store().load()
        claimed = {identifier for job in records for other in job.children for identifier in other.attempt_history}
        if child:
            claimed.update(child.attempt_history)
            if any(other.id == child.id and other.submission != submission for job in records for other in job.children):
                return jobs.AttemptObservation("unreachable")
        siblings = [other.submission for job in records for other in job.children if other.submission
                    and child and other.id != child.id and other.state in jobs.ACTIVE_CHILD_STATES]
        for path in RUNS_DIR.glob("*.json"):
            try:
                card = read_json(path, {}, strict=True, invalid_raises=True)
            except (OSError, UnshackleError, ValueError):
                continue
            if not isinstance(card, dict):
                continue
            if isinstance(identifier := card.get("job_id"), str) and identifier:
                claimed.add(identifier)
            unconfirmed = card.get("unconfirmed_job")
            unconfirmed_id = unconfirmed.get("job_id") if isinstance(unconfirmed, dict) else None
            if not isinstance(unconfirmed_id, str) or not unconfirmed_id:
                continue
            owner = card.get("childId") if isinstance(card.get("childId"), str) else ""
            if not owner and isinstance(card.get("batch"), str) and card.get("batch") and type(card.get("episodeId")) is int:
                inst = card.get("instance")
                try:
                    item = jobs.episode_item(inst if isinstance(inst, str) and inst else None, card["episodeId"])
                    owner = f"{card['batch']}:{item.id}"
                except (TypeError, ValueError, OverflowError):
                    owner = ""
            if not child or owner != child.id:
                claimed.add(unconfirmed_id)
        matches: list[jobs.AttemptObservation] = []
        for record in backend.jobs():
            if record.get("service") != submission.service or record.get("title_id") != submission.title_id:
                continue
            created = parse_time(record["created_time"])
            if created < submission.started_at - SUBMISSION_CLOCK_SKEW:
                continue
            attempt_id = str(record["job_id"])
            if attempt_id in claimed:
                continue
            detail = backend.job(attempt_id)
            parameters = detail.get("parameters")
            if not isinstance(parameters, dict):
                return jobs.AttemptObservation("unreachable")
            wanted = parameters.get("wanted") or []
            if parameters.get("output_dir") == submission.output_dir and tuple(wanted) == submission.wanted:
                if any(other.backend == submission.backend and other.service == submission.service
                       and other.title_id == submission.title_id and other.output_dir == submission.output_dir
                       and other.wanted == submission.wanted and created >= other.started_at - SUBMISSION_CLOCK_SKEW
                       for other in siblings):
                    return jobs.AttemptObservation("unreachable")
                matches.append(observe_attempt(detail, attempt_id))
    except (OSError, UnshackleError, KeyError, TypeError, ValueError):
        return jobs.AttemptObservation("unreachable")
    if len(matches) == 1:
        return matches[0]
    return jobs.AttemptObservation("unreachable" if matches else "missing")


def probe_attempt(child: jobs.JobChild, backend_name: str | None = None) -> jobs.AttemptObservation:
    if child.submission is not None:
        return recover_submission(child.submission, child)
    if not child.attempt_job_id:
        return jobs.AttemptObservation("missing")
    try:
        record = backend_named(child.attempt_backend if child.attempt_backend is not None else backend_name).job(child.attempt_job_id)
    except UnshackleError as error:
        return jobs.AttemptObservation("missing" if error.status == 404 else "unreachable")
    return observe_attempt(record, child.attempt_job_id)


def pause_job(batch: str, pause: bool) -> None:
    """Pause a job (its next episode waits) or let it go on; its queued episodes say so in Activity."""
    with jobs_lock:
        store = job_store()
        job = store.get_job(batch)
        if job and job.state in jobs.ACTIVE_JOB_STATES:
            store.set_job_paused(batch, pause)
        (paused_jobs.add if pause or pause_all_active else paused_jobs.discard)(batch)
        for card in list(waiting.values()):
            if card.get("batch") == batch:
                card["paused"] = pause or pause_all_active
    with slots:  # checked and let go in one step: an episode of it starting in between keeps its slot
        if pause and batch not in slot_active:  # paused between episodes: its slot goes to the next in line now (else
            release_job(batch, keep_place=True)
        slots.notify_all()


def job_episodes(episodes: list, batch: str | None):
    """The episodes one after the other, ones added meanwhile included; closed under the lock at the end,
    so an episode queued again after that starts on its own instead of being lost."""
    i = 0
    while True:
        with jobs_lock:
            # the sync these episodes are of: another sync of the job (a retry with another Replace) may be the running one
            job = next((j for j in batch_jobs.get(batch or "", []) if j["episodes"] is episodes), None)
            if i >= len(episodes):  # nothing left, paused or not: the job ends
                if job:
                    job["closed"] = True
                return
            ep = episodes[i]
            if batch in paused_jobs or pause_all_active:
                child = durable_child(batch, ep.get("id"), (instance() or {}).get("name"))
                if not (child and (child.attempt_job_id or child.submission or child.state in jobs.TERMINAL_CHILD_STATES)):
                    ep = None
            if ep is not None and job:
                next_episode_index = i + 1
                job["at"] = next_episode_index
        if ep is None:  # paused: the one before is done, this one waits
            time.sleep(1)
            continue
        i += 1
        yield ep


def queued_card(ep: dict, show: dict, kind: str, batch: str | None, replace: bool = False, proxy: str = "",
                video: dict | None = None, audio: str = "") -> dict:
    """An episode waiting its turn, as Activity shows it until its download starts."""
    return {"id": f"waiting-{ep['id']}", "series": ep["series"]["title"], "tvdbId": ep["series"]["tvdbId"],
            "sxxeyy": f"S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}", "service": season_page(show, ep["seasonNumber"])["service"], "kind": kind,
            "started": datetime.now(timezone.utc).isoformat(), "ended": None, "outcome": "running", "episodeId": ep["id"],
            "step": "queued", "live": {}, "tracks": [], "waiting": True, **({"batch": batch} if batch else {}),
            **({"instance": instance()["name"]} if instance() else {}),
            **({"replace": True} if replace else {}),  # cancelled then queued again, it keeps Replace anyway
            **({"proxy_override": proxy} if proxy else {}),  # and the proxy asked for this download
            **({"video_override": video} if video else {}),  # and its codec and height
            **({"audio_override": audio} if audio else {})}  # and its audio language


def add_to_job(batch: str, ep: dict, show: dict, replace: bool = False, first: bool = False) -> bool:
    """An episode into a running job's queue (queued again, retried): in its place if it was cancelled
    before its turn, else at the end, one download at a time; first: next, before the episodes still to come (a retry). False when the job took its last episode, or
    replaces files and this one doesn't (or the other way round): then it starts on its own."""
    with jobs_lock:
        job = running_jobs.get(batch)
        if not job or job["closed"] or bool(job.get("replace")) != replace or job.get("extra") is not None:
            return False
        if (batch, ep["id"]) in unqueued:
            unqueued.discard((batch, ep["id"]))  # its turn has not come: it keeps its place
        elif first:
            job["episodes"].insert(job.get("at", 0), ep)
        else:
            job["episodes"].append(ep)
        waiting[ep["id"]] = job["stubs"][ep["id"]] = {**queued_card(ep, show, "manual", batch, replace, audio=job.get("audio") or ""),
                                                      "paused": batch in paused_jobs}
        return True


def take_out(episode_id: int) -> dict | None:
    """A queued episode out of its job's queue, its card returned (None: it has started). One step under the lock:
    the job loop, taking its turn, sees it still queued or taken out, never the card gone without the mark."""
    with jobs_lock:
        card = waiting.get(episode_id)
        if card is not None:
            batch = card.get("batch")
            child = durable_child(batch, episode_id, card.get("instance"))
            if child and (child.attempt_job_id or child.submission):
                return None
            if batch and child and child.state in jobs.ACTIVE_CHILD_STATES:
                job_store().cancel_child(batch, child.id, paused=batch in paused_jobs or pause_all_active)
            waiting.pop(episode_id)
            unqueued.add((batch, episode_id))
    return card


def cancel_queued(card: dict) -> None:
    """A queued episode that won't start: kept in its job and the history as "cancelled", not dropped."""
    now = datetime.now(timezone.utc)
    run_id = f"{now:%Y%m%d-%H%M%S-%f}-{card['tvdbId']}-{card['sxxeyy']}"
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    done = {k: v for k, v in card.items() if k != "waiting"}
    write_atomic(RUNS_DIR / f"{run_id}.json", json.dumps({**done, "id": run_id, "outcome": "cancelled", "ended": now.isoformat()}))


def trace(text: str, debug: bool = False) -> None:
    """A line in the current attempt's output (in Activity), in grey; debug ones only in debug mode."""
    run = getattr(current, "run", None)
    if run and (DEBUG or not debug):
        text = no_credentials(text)
        run.raw(f"\r\x1b[2K\x1b[90m{'debug · ' if debug else '· '}{text}\x1b[0m\r\n".replace("\n", "\r\n").replace("\r\r", "\r").encode())


FINALES = {"season": "season finale", "series": "series finale", "midseason": "mid-season finale"}  # Sonarr's finaleType
AUTOMATIC = ("auto", "burst")  # tries nobody asked for by hand


def authentication_failures(card: dict) -> dict[str, str]:
    """Classified login failures by service, including cards written by the first Phase 1 schema."""
    stored = card.get("auth_failures")
    failures = {service: observed for service, observed in stored.items() if service and observed} if isinstance(stored, dict) else {}
    if card.get("auth_failure"):
        service = card.get("auth_failure_service") or card.get("service")
        observed = card.get("auth_failure_at") or card.get("ended")
        if service and observed:
            failures.setdefault(service, observed)
    return failures


def authentication_failure_backends(card: dict, failures: dict[str, str] | None = None) -> dict[str, str]:
    """The backend that produced each classified authentication failure."""
    stored = card.get("auth_failure_backends")
    backends = {service: str(backend or "") for service, backend in stored.items()} if isinstance(stored, dict) else {}
    for service in failures if failures is not None else authentication_failures(card):
        backends.setdefault(service, str(card.get("backend") or ""))
    return backends


def authentication_validations(
    card: dict,
    failures: dict[str, str] | None = None,
) -> dict[str, dict[str, str]]:
    """Successful provider operations by service, with legacy completed cards as evidence."""
    stored = card.get("auth_validations")
    validations = {
        service: {"backend": str(result.get("backend") or ""), "observed_at": result["observed_at"]}
        for service, result in stored.items()
        if service and isinstance(result, dict) and isinstance(result.get("observed_at"), str)
    } if isinstance(stored, dict) else {}
    if (
        not validations
        and not (failures if failures is not None else authentication_failures(card))
        and card.get("outcome") in ("downloaded", "kept", "import")
        and card.get("ended")
        and card.get("service")
    ):
        validations[card["service"]] = {
            "backend": str(card.get("backend") or ""),
            "observed_at": card["ended"],
        }
    return validations


def carry_authentication_failures(target: dict, source: dict) -> None:
    inherited = authentication_failures(source)
    if not inherited:
        return
    failures = target.setdefault("auth_failures", {})
    target_backends = target.setdefault("auth_failure_backends", {})
    source_backends = authentication_failure_backends(source)
    for service, observed in inherited.items():
        if observed >= failures.get(service, ""):
            failures[service] = observed
            target_backends[service] = source_backends.get(service, "")


def read_authentication_observations(strict: bool = False) -> dict[str, dict[str, dict]]:
    """Latest redacted authentication result by backend and service."""
    stored = read_json(AUTHENTICATION_FILE, {}, strict)
    if not isinstance(stored, dict):
        return {}
    observations = {}
    for backend, services in stored.items():
        if not isinstance(services, dict):
            continue
        valid = {}
        for service, observation in services.items():
            if not (
                isinstance(service, str)
                and isinstance(observation, dict)
                and observation.get("state") in ("validated", "needs_user_action")
                and isinstance(observation.get("observed_at"), str)
                and (observation.get("validated_at") is None or isinstance(observation.get("validated_at"), str))
            ):
                continue
            safe = {
                "state": observation["state"],
                "observed_at": observation["observed_at"],
                "validated_at": observation.get("validated_at"),
            }
            lifecycle = authentication_observation(observation.get("authentication"))
            fallback = authentication_observation(observation.get("fallback"))
            if lifecycle and lifecycle["state"] in TERMINAL_AUTHENTICATION_STATES:
                safe["authentication"] = lifecycle
            if fallback and fallback["state"] == "fallback":
                safe["fallback"] = fallback
            valid[service] = safe
        if valid:
            observations[str(backend)] = valid
    return observations


def read_authentication_clears() -> dict[str, dict[str, str]]:
    """When each backend's saved sign-ins were cleared: by backend, then by service (ALL_SERVICES for all of them)."""
    stored = read_json(AUTHENTICATION_CLEARS_FILE, {})
    if not isinstance(stored, dict):
        return {}
    return {
        str(backend): {service: at for service, at in services.items() if isinstance(service, str) and isinstance(at, str)}
        for backend, services in stored.items()
        if isinstance(services, dict)
    }


def record_authentication_clear(service: str | None = None, backend: str = "") -> None:
    """Unshackle's saved sign-ins were cleared, for one service or for all of a backend's: what was confirmed
    before is no longer evidence, and the services read "not checked yet" until a check or download confirms them."""
    with authentication_lock:
        clears = read_authentication_clears()
        clears.setdefault(backend, {})[service or ALL_SERVICES] = datetime.now(timezone.utc).isoformat()
        write_atomic(AUTHENTICATION_CLEARS_FILE, json.dumps(clears))


def record_authentication_observations(observations_to_record: list[tuple[str, str, str, str]]) -> None:
    """Keep a batch of authentication evidence after Activity history is pruned."""
    if not observations_to_record:
        return
    with authentication_lock:
        observations = read_authentication_observations(strict=True)
        changed = False
        for service, backend, state, observed_at in observations_to_record:
            backend_observations = observations.setdefault(backend, {})
            previous = backend_observations.get(service) or {}
            previous_validation = previous.get("validated_at")
            if previous.get("observed_at", "") > observed_at:
                if state == "validated" and (previous_validation is None or observed_at > previous_validation):
                    previous["validated_at"] = observed_at
                    changed = True
                continue
            backend_observations[service] = {
                "state": state,
                "observed_at": observed_at,
                "validated_at": observed_at if state == "validated" else previous_validation,
            }
            changed = True
        if changed:
            write_atomic(AUTHENTICATION_FILE, json.dumps(observations))


def record_authentication_observation(
    service: str,
    backend: str,
    state: str,
    observed_at: str,
    *,
    authentication: dict | None = None,
    fallback: dict | None = None,
) -> None:
    """Keep one authentication result outside a batch operation."""
    record_authentication_observations([(service, backend, state, observed_at)])
    lifecycle = authentication_observation(authentication)
    fallback = authentication_observation(fallback)
    if not (
        lifecycle
        and lifecycle["state"] in TERMINAL_AUTHENTICATION_STATES
        or fallback
        and fallback["state"] == "fallback"
    ):
        return
    with authentication_lock:
        observations = read_authentication_observations(strict=True)
        current = (observations.get(backend) or {}).get(service)
        if not current or current.get("observed_at") != observed_at:
            return
        if lifecycle and lifecycle["state"] in TERMINAL_AUTHENTICATION_STATES:
            current["authentication"] = lifecycle
        if fallback and fallback["state"] == "fallback":
            current["fallback"] = fallback
        write_atomic(AUTHENTICATION_FILE, json.dumps(observations))


def _authentication_setup_key(service: str, backend: str) -> str:
    return f"{service}@{backend}" if backend else service


@contextlib.contextmanager
def _authentication_setup_lock(key: str) -> Iterator[None]:
    with authentication_sessions_lock:
        lock, users = authentication_session_locks.get(key, (threading.Lock(), 0))
        authentication_session_locks[key] = (lock, users + 1)
    try:
        lock.acquire()
        try:
            yield
        finally:
            lock.release()
    finally:
        with authentication_sessions_lock:
            current_lock, users = authentication_session_locks[key]
            if users == 1:
                authentication_session_locks.pop(key)
            else:
                authentication_session_locks[key] = (current_lock, users - 1)


def _authentication_backend(name: str) -> Unshackle:
    if not name:
        return UNSHACKLE
    try:
        return BACKENDS[name]
    except KeyError:
        raise ValueError("Authentication backend is no longer configured") from None


def _authentication_backend_identity(backend: Unshackle) -> str:
    settings = getattr(backend, "settings", {})
    url = str(settings.get("unshackle_url") or "").rstrip("/")
    mode = str(settings.get("unshackle_mode") or ("remote" if url else "local"))
    # A server replaced in place at the same transport location is indistinguishable without a core-issued ID.
    location = url if mode == "remote" else str(settings.get("unshackle_command") or "")
    material = json.dumps([mode, location], separators=(",", ":"))
    return hashlib.sha256(material.encode()).hexdigest()


def _legacy_authentication_backend_identity(backend: Unshackle, session_id: str) -> str:
    settings = getattr(backend, "settings", {})
    url = str(settings.get("unshackle_url") or "").rstrip("/")
    mode = str(settings.get("unshackle_mode") or ("remote" if url else "local"))
    material = json.dumps(
        [
            session_id,
            mode,
            url,
            str(settings.get("unshackle_api_key") or ""),
            str(settings.get("unshackle_command") or ""),
        ],
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode()).hexdigest()


def _valid_authentication_session_id(value) -> bool:
    return isinstance(value, str) and AUTHENTICATION_SESSION_ID_RE.fullmatch(value) is not None


def _safe_authentication_record(session, *, active: bool) -> dict | None:
    if not isinstance(session, dict):
        return None
    service = session.get("service")
    backend = session.get("backend")
    session_id = session.get("session_id")
    if not all(isinstance(value, str) for value in (service, backend, session_id)):
        return None
    if not (
        AUTHENTICATION_SERVICE_RE.fullmatch(service)
        and (not backend or AUTHENTICATION_BACKEND_RE.fullmatch(backend))
        and _valid_authentication_session_id(session_id)
    ):
        return None
    safe = {
        "service": service,
        "backend": backend,
        "session_id": session_id,
    }
    backend_identity = session.get("backend_identity")
    if backend_identity is not None:
        if not isinstance(backend_identity, str) or not AUTHENTICATION_BACKEND_IDENTITY_RE.fullmatch(backend_identity):
            return None
        safe["backend_identity"] = backend_identity
    if not active:
        return safe
    fallback = authentication_observation(session.get("fallback"))
    if fallback and fallback["state"] == "fallback":
        safe["fallback"] = fallback
    terminal = authentication_observation(session.get("terminal"))
    terminal_at = session.get("terminal_at")
    if terminal and terminal["state"] in TERMINAL_AUTHENTICATION_STATES and isinstance(terminal_at, str):
        safe["terminal"] = terminal
        safe["terminal_at"] = terminal_at
    if session.get("error") is True:
        safe["error"] = True
    return safe


def _read_authentication_checkpoint(strict: bool = False) -> tuple[dict[str, dict], dict[str, dict]]:
    stored = read_json(AUTHENTICATION_SESSIONS_FILE, {}, strict)
    if not isinstance(stored, dict):
        return {}, {}
    sessions = {}
    for key, session in stored.items():
        if key == AUTHENTICATION_CLEANUPS_KEY or not isinstance(key, str):
            continue
        safe = _safe_authentication_record(session, active=True)
        if safe is None or key != _authentication_setup_key(safe["service"], safe["backend"]):
            continue
        sessions[key] = safe
    cleanups = {}
    stored_cleanups = stored.get(AUTHENTICATION_CLEANUPS_KEY)
    if isinstance(stored_cleanups, dict):
        for cleanup_id, cleanup in stored_cleanups.items():
            if not isinstance(cleanup_id, str) or not AUTHENTICATION_CLEANUP_ID_RE.fullmatch(cleanup_id):
                continue
            safe = _safe_authentication_record(cleanup, active=False)
            if safe is not None:
                cleanups[cleanup_id] = safe
    return sessions, cleanups


def _read_authentication_setups() -> dict[str, dict[str, str | dict | bool]]:
    return _read_authentication_checkpoint()[0]


def _read_authentication_cleanups() -> dict[str, dict[str, str]]:
    return _read_authentication_checkpoint()[1]


def _write_authentication_checkpoint(sessions: dict[str, dict], cleanups: dict[str, dict]) -> None:
    stored = {**sessions}
    if cleanups:
        stored[AUTHENTICATION_CLEANUPS_KEY] = cleanups
    write_atomic(AUTHENTICATION_SESSIONS_FILE, json.dumps(stored), mode=0o600)


def _authentication_setup_session(key: str) -> dict | None:
    with authentication_sessions_lock:
        return _read_authentication_setups().get(key)


def _checkpoint_authentication_setup(key: str, session: dict) -> bool:
    with authentication_sessions_lock:
        sessions, cleanups = _read_authentication_checkpoint(strict=True)
        current = sessions.get(key)
        if not current or current["session_id"] != session["session_id"]:
            return False
        if current != session:
            sessions[key] = session
            _write_authentication_checkpoint(sessions, cleanups)
        return True


def _retain_authentication_setup_error(key: str, session: dict) -> None:
    try:
        _checkpoint_authentication_setup(key, {**session, "error": True})
    except OSError:
        pass


def _remove_authentication_setup(key: str, session_id: str) -> None:
    with authentication_sessions_lock:
        sessions, cleanups = _read_authentication_checkpoint(strict=True)
        current = sessions.get(key)
        if current and current["session_id"] == session_id:
            sessions.pop(key)
            _write_authentication_checkpoint(sessions, cleanups)


def _orphan_authentication_setup(key: str, session: dict) -> bool:
    with authentication_sessions_lock:
        sessions, cleanups = _read_authentication_checkpoint(strict=True)
        current = sessions.get(key)
        if not current or current["session_id"] != session["session_id"]:
            return False
        cleanup_id = uuid.uuid4().hex
        while cleanup_id in cleanups:
            cleanup_id = uuid.uuid4().hex
        cleanup = {
            "service": current["service"],
            "backend": current["backend"],
            "session_id": current["session_id"],
        }
        if current.get("backend_identity"):
            cleanup["backend_identity"] = current["backend_identity"]
        cleanups[cleanup_id] = cleanup
        sessions.pop(key)
        _write_authentication_checkpoint(sessions, cleanups)
        return True


def _checkpoint_authentication_cleanup(cleanup_id: str, cleanup: dict) -> bool:
    with authentication_sessions_lock:
        sessions, cleanups = _read_authentication_checkpoint(strict=True)
        current = cleanups.get(cleanup_id)
        if not current or current["session_id"] != cleanup["session_id"]:
            return False
        if current != cleanup:
            cleanups[cleanup_id] = cleanup
            _write_authentication_checkpoint(sessions, cleanups)
        return True


def _remove_authentication_cleanup(cleanup_id: str, session_id: str) -> None:
    with authentication_sessions_lock:
        sessions, cleanups = _read_authentication_checkpoint(strict=True)
        current = cleanups.get(cleanup_id)
        if current and current["session_id"] == session_id:
            cleanups.pop(cleanup_id)
            _write_authentication_checkpoint(sessions, cleanups)


def _authentication_setup_backend(session: dict) -> Unshackle:
    backend_identity = session.get("backend_identity")
    if not backend_identity:
        raise ValueError("Authentication backend identity is unavailable")
    try:
        requested = _authentication_backend(session["backend"])
    except ValueError:
        requested = None
    candidates = [
        candidate
        for candidate in [requested, UNSHACKLE, *BACKENDS.values()]
        if candidate is not None
    ]
    for backend in candidates:
        current_identity = _authentication_backend_identity(backend)
        if current_identity == backend_identity:
            return backend
        if (
            _legacy_authentication_backend_identity(backend, session["session_id"])
            == backend_identity
        ):
            session["backend_identity"] = current_identity
            return backend
    raise ValueError("Authentication backend is no longer configured")


def _authentication_setup_prompt(key: str, session: dict) -> tuple[Unshackle, dict]:
    previous_identity = session.get("backend_identity")
    try:
        backend = (
            _authentication_setup_backend(session)
            if previous_identity
            else _authentication_backend(session["backend"])
        )
    except ValueError:
        backend = _authentication_backend(session["backend"])
        try:
            payload = backend.call(
                "GET", f"/api/session/{session['session_id']}/prompt", timeout=(2, 4)
            )
        except UnshackleError as error:
            if error.status == 404:
                raise ValueError(
                    "Authentication session is not on the configured backend"
                ) from error
            raise
        bound = {
            **session,
            "backend_identity": _authentication_backend_identity(backend),
        }
        if not _checkpoint_authentication_setup(key, bound):
            raise ValueError("Authentication session is no longer available") from None
        session.update(bound)
        return backend, payload if isinstance(payload, dict) else {}
    if previous_identity and session["backend_identity"] != previous_identity:
        if not _checkpoint_authentication_setup(key, session):
            raise ValueError("Authentication session is no longer available")
    payload = backend.call("GET", f"/api/session/{session['session_id']}/prompt", timeout=(2, 4))
    payload = payload if isinstance(payload, dict) else {}
    if previous_identity:
        return backend, payload

    bound = {
        **session,
        "backend_identity": _authentication_backend_identity(backend),
    }
    if not _checkpoint_authentication_setup(key, bound):
        raise ValueError("Authentication session is no longer available")
    session.update(bound)
    return backend, payload


def _authentication_setup_owner(key: str, session: dict) -> Unshackle:
    if session.get("backend_identity"):
        previous_identity = session["backend_identity"]
        try:
            backend = _authentication_setup_backend(session)
        except ValueError:
            backend, _ = _authentication_setup_prompt(key, session)
            return backend
        if session[
            "backend_identity"
        ] != previous_identity and not _checkpoint_authentication_setup(key, session):
            raise ValueError("Authentication session is no longer available")
        return backend
    backend, _ = _authentication_setup_prompt(key, session)
    return backend


def _authentication_cleanup_owner(cleanup_id: str, cleanup: dict) -> Unshackle:
    if cleanup.get("backend_identity"):
        previous_identity = cleanup["backend_identity"]
        try:
            backend = _authentication_setup_backend(cleanup)
        except ValueError:
            pass
        else:
            if cleanup[
                "backend_identity"
            ] != previous_identity and not _checkpoint_authentication_cleanup(
                cleanup_id, cleanup
            ):
                raise ValueError("Authentication cleanup is no longer available")
            return backend
    backend = _authentication_backend(cleanup["backend"])
    try:
        backend.call("GET", f"/api/session/{cleanup['session_id']}/prompt", timeout=(2, 4))
    except UnshackleError as error:
        if error.status == 404:
            raise ValueError(
                "Authentication session is not on the configured backend"
            ) from error
        raise
    bound = {**cleanup, "backend_identity": _authentication_backend_identity(backend)}
    if not _checkpoint_authentication_cleanup(cleanup_id, bound):
        raise ValueError("Authentication cleanup is no longer available")
    cleanup.update(bound)
    return backend


def _retry_authentication_cleanups() -> None:
    global authentication_cleanup_retry_at
    global authentication_cleanup_retry_index
    global authentication_cleanup_retry_owners
    now = time.monotonic()
    owners = tuple(
        sorted(
            {
                _authentication_backend_identity(backend)
                for backend in [UNSHACKLE, *BACKENDS.values()]
            }
        )
    )
    with authentication_sessions_lock:
        cleanup_ids = list(_read_authentication_cleanups())
        if not cleanup_ids:
            authentication_cleanup_retry_at = 0.0
            authentication_cleanup_retry_index = 0
            authentication_cleanup_retry_owners = ()
            return
        if (
            owners == authentication_cleanup_retry_owners
            and now < authentication_cleanup_retry_at
        ):
            return
        cleanup_id = cleanup_ids[authentication_cleanup_retry_index % len(cleanup_ids)]
        authentication_cleanup_retry_index += 1
        authentication_cleanup_retry_at = now + AUTHENTICATION_CLEANUP_RETRY_SECONDS
        authentication_cleanup_retry_owners = owners
    with _authentication_setup_lock(f"{AUTHENTICATION_CLEANUPS_KEY}:{cleanup_id}"):
        cleanup = _read_authentication_cleanups().get(cleanup_id)
        if not cleanup:
            return
        try:
            owner = _authentication_cleanup_owner(cleanup_id, cleanup)
            owner.call(
                "DELETE", f"/api/session/{cleanup['session_id']}", timeout=(2, 4)
            )
        except (OSError, ValueError):
            return
        except UnshackleError as error:
            if error.status != 404 or not cleanup.get("backend_identity"):
                return
        try:
            _remove_authentication_cleanup(cleanup_id, cleanup["session_id"])
        except OSError:
            pass


def _authentication_setup_error(session: dict, error: UnshackleError | None = None) -> dict:
    return {
        "service": session["service"],
        "backend": session["backend"],
        "state": "error",
        "failure": "network" if error is not None and not error.status else "application",
    }


def _terminal_authentication_setup(session: dict) -> dict:
    result = {"service": session["service"], "backend": session["backend"], **session["terminal"]}
    if session.get("fallback"):
        result["fallback"] = session["fallback"]
    return result


def _pending_authentication_cleanup(session: dict) -> dict:
    return {
        "service": session["service"],
        "backend": session["backend"],
        "state": "cancelled",
        "cleanup_pending": True,
    }


def _record_terminal_authentication_setup(session: dict) -> None:
    terminal = session["terminal"]
    record_authentication_observation(
        session["service"],
        session["backend"],
        "validated" if terminal["state"] == "authenticated" else "needs_user_action",
        session["terminal_at"],
        authentication=terminal,
        fallback=session.get("fallback"),
    )


def _finish_authentication_setup(key: str, session: dict) -> dict:
    try:
        backend = _authentication_setup_owner(key, session)
    except (UnshackleError, ValueError) as error:
        if session["terminal"]["state"] == "cancelled":
            return _pending_authentication_cleanup(session)
        return _authentication_setup_error(session, error if isinstance(error, UnshackleError) else None)
    try:
        backend.call("DELETE", f"/api/session/{session['session_id']}", timeout=(2, 4))
    except UnshackleError as error:
        if error.status != 404:
            failed = {**session, "error": True}
            _checkpoint_authentication_setup(key, failed)
            return _authentication_setup_error(session, error)
    try:
        _record_terminal_authentication_setup(session)
        _remove_authentication_setup(key, session["session_id"])
    except OSError:
        failed = {**session, "error": True}
        _checkpoint_authentication_setup(key, failed)
        return _authentication_setup_error(session)
    return _terminal_authentication_setup(session)


def configured_controls(config: dict):
    """(TVDB id, the series as one title of one service) for each title the series config names, in order: the
    series' page, its fallback's, each season page's, and each programme a programmes series maps."""
    series = config.get("series") or {}
    for tvdb, show in series.items() if isinstance(series, dict) else []:
        if not isinstance(show, dict):
            continue
        candidates = [show, fallback_show(show)]
        pages = show.get("season_pages")
        if isinstance(pages, dict):
            candidates.extend(season_page(show, season) for season in pages)
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            title = candidate.get("title") or candidate.get("url")
            if isinstance(title, str) and title.strip():
                yield tvdb, {**candidate, "title": title.strip()}
        if show.get("programmes") is True:
            programme_map = show.get("programme_map") or {}
            if isinstance(programme_map, dict):
                for title in programme_map.values():
                    if isinstance(title, str) and title.strip():
                        yield tvdb, {**show, "title": title.strip()}


def _authentication_setup_control(service: str) -> tuple[dict, dict]:
    config = read_file()
    for _, control in configured_controls(config):
        if control.get("service") == service:
            return control, config
    raise ValueError(f"Configure a {service} series before signing in")


def start_authentication_setup(service: str, backend: str = "") -> dict:
    """Start or reuse one provider authentication session for a configured control title."""
    if not AUTHENTICATION_SERVICE_RE.fullmatch(service) or (
        backend and not AUTHENTICATION_BACKEND_RE.fullmatch(backend)
    ):
        raise ValueError("Invalid service or backend")
    if backend and backend not in BACKENDS:
        raise ValueError("Unknown backend")
    key = _authentication_setup_key(service, backend)
    with _authentication_setup_lock(key):
        session = _authentication_setup_session(key)
        if session and session.get("terminal"):
            if session["terminal"]["state"] == "cancelled":
                _orphan_authentication_setup(key, session)
                session = None
            else:
                result = _finish_authentication_setup(key, session)
                if result["state"] != "error" or not _authentication_setup_session(key):
                    return result
                current_owner = _authentication_backend(backend)
                same_owner = session.get("backend_identity") == _authentication_backend_identity(
                    current_owner
                )
                if same_owner:
                    try:
                        _record_terminal_authentication_setup(session)
                    except OSError:
                        return result
                if not _orphan_authentication_setup(key, session):
                    return result
                if same_owner and session["terminal"]["state"] == "authenticated":
                    return _terminal_authentication_setup(session)
                session = None
        if session and not session.get("error"):
            return {"service": service, "backend": backend, "state": "authenticating"}
        if session:
            try:
                old_owner = _authentication_setup_owner(key, session)
                old_owner.call("DELETE", f"/api/session/{session['session_id']}", timeout=(2, 4))
            except ValueError:
                _orphan_authentication_setup(key, session)
            except UnshackleError as error:
                if error.status == 404 and session.get("backend_identity"):
                    _remove_authentication_setup(key, session["session_id"])
                else:
                    _orphan_authentication_setup(key, session)
            else:
                _remove_authentication_setup(key, session["session_id"])
        owner = _authentication_backend(backend)
        control, config = _authentication_setup_control(service)
        response = owner.call(
            "POST",
            "/api/session/create",
            json={"service": service, "title_id": control["title"], **serve_params(control, config, owner)},
        )
        session_id = response.get("session_id") if isinstance(response, dict) else None
        if not _valid_authentication_session_id(session_id):
            raise UnshackleError("Unshackle did not create an authentication session")
        session = {
            "service": service,
            "backend": backend,
            "session_id": session_id,
            "backend_identity": _authentication_backend_identity(owner),
        }
        try:
            with authentication_sessions_lock:
                sessions, cleanups = _read_authentication_checkpoint(strict=True)
                sessions[key] = session
                _write_authentication_checkpoint(sessions, cleanups)
        except BaseException:
            try:
                owner.call("DELETE", f"/api/session/{session_id}", timeout=(2, 4))
            except UnshackleError:
                pass
            raise
    return {"service": service, "backend": backend, "state": "authenticating"}


def _transient_authentication_setup(session: dict, payload: dict) -> tuple[dict, dict | None]:
    observation = authentication_observation(payload.get("authentication"))
    result = {"service": session["service"], "backend": session["backend"]}
    if observation:
        result.update(observation)
    else:
        result["state"] = "authenticating"
    approval = payload.get("approval")
    message = approval.get("message") if isinstance(approval, dict) else None
    if isinstance(message, str) and message:
        result["approval"] = {"message": message[:2000]}
    prompt = payload.get("prompt")
    if isinstance(prompt, str) and prompt:
        result["prompt"] = prompt[:500]
    return result, observation


def authentication_setups() -> list[dict]:
    """Poll active setups and retry private orphan cleanup while keeping prompts transient."""
    results = []
    with authentication_sessions_lock:
        keys = list(_read_authentication_setups())
    for key in keys:
        with _authentication_setup_lock(key):
            session = _authentication_setup_session(key)
            if not session:
                continue
            if session.get("terminal"):
                if session["terminal"]["state"] == "cancelled":
                    _orphan_authentication_setup(key, session)
                    continue
                results.append(_finish_authentication_setup(key, session))
                continue
            established_owner = bool(session.get("backend_identity"))
            try:
                _, payload = _authentication_setup_prompt(key, session)
            except ValueError:
                _retain_authentication_setup_error(key, session)
                results.append(_authentication_setup_error(session))
                continue
            except UnshackleError as error:
                result = _authentication_setup_error(session, error)
                if error.status == 404 and established_owner:
                    try:
                        observed_at = datetime.now(timezone.utc).isoformat()
                        record_authentication_observation(
                            session["service"],
                            session["backend"],
                            "needs_user_action",
                            observed_at,
                            authentication={"state": "error", "failure": "application"},
                            fallback=session.get("fallback"),
                        )
                        _remove_authentication_setup(key, session["session_id"])
                    except OSError:
                        _retain_authentication_setup_error(key, session)
                else:
                    _retain_authentication_setup_error(key, session)
                results.append(result)
                continue
            result, observation = _transient_authentication_setup(session, payload)
            if observation and observation["state"] == "fallback":
                session = {**session, "fallback": observation}
            session.pop("error", None)
            if observation and observation["state"] in TERMINAL_AUTHENTICATION_STATES:
                try:
                    terminal = {
                        **session,
                        "terminal": observation,
                        "terminal_at": datetime.now(timezone.utc).isoformat(),
                    }
                    _checkpoint_authentication_setup(key, terminal)
                except OSError:
                    results.append(_authentication_setup_error(session))
                    continue
                results.append(_finish_authentication_setup(key, terminal))
                continue
            _checkpoint_authentication_setup(key, session)
            results.append(result)
    _retry_authentication_cleanups()
    return results


def answer_authentication_setup(service: str, response: str, backend: str = "") -> dict:
    """Send one transient prompt answer to the owning core session."""
    if not isinstance(response, str) or not response.strip() or len(response) > 512:
        raise ValueError("Enter the requested response")
    key = _authentication_setup_key(service, backend)
    with _authentication_setup_lock(key):
        session = _authentication_setup_session(key)
        if not session:
            raise ValueError("No authentication session is waiting")
        _authentication_setup_owner(key, session).call(
            "POST",
            f"/api/session/{session['session_id']}/prompt",
            json={"response": response},
        )
    return {"status": "accepted"}


def cancel_authentication_setup(service: str, backend: str = "") -> dict:
    """Free one setup slot while retaining any unfinished remote cleanup privately."""
    key = _authentication_setup_key(service, backend)
    with _authentication_setup_lock(key):
        session = _authentication_setup_session(key)
        if session:
            try:
                owner = _authentication_setup_owner(key, session)
            except (UnshackleError, ValueError):
                _orphan_authentication_setup(key, session)
                return _pending_authentication_cleanup(session)
            try:
                owner.call("DELETE", f"/api/session/{session['session_id']}")
            except UnshackleError as error:
                if error.status != 404:
                    _orphan_authentication_setup(key, session)
                    return _pending_authentication_cleanup(session)
            _remove_authentication_setup(key, session["session_id"])
    return {"service": service, "backend": backend, "state": "cancelled"}


class EpisodeRun:
    """One download attempt's log and card, for the web page's terminal and its history.

    <id>.log holds what the terminal shows; <id>.json the series, episode, times and
    outcome (downloaded, failed, kept, unavailable). An episode's checks that found nothing
    (a release burst makes one every 30 s) fold into its next attempt: one line in the
    history, their logs one after the other in its terminal.
    """

    active: set[str] = set()  # ids of the runs going on now; any other without an end was cut off
    _approvals: dict[str, dict[str, str]] = {}
    _approval_lock = threading.Lock()
    _authentications: dict[str, dict] = {}
    _authentication_lock = threading.Lock()
    ended_attempt: str | None = None
    failure_stage = ""
    failure_code = ""
    direct_output_dir: Path | None = None

    def __init__(self, ep: dict, show: dict, kind: str, service_sxxeyy: str = "", batch: str | None = None,
                 *, direct_child: jobs.JobChild | None = None):
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)
        if direct_child:
            series, tvdb = direct_child.request.label, None
            sxxeyy = direct_child.request.selector or ""
            suffix = f"direct-{uuid.uuid4().hex}"
        else:
            series, tvdb = ep["series"]["title"], ep["series"]["tvdbId"]
            sxxeyy = f"S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}"
            suffix = f"{tvdb}-{sxxeyy}"
        self.id = f"{now:%Y%m%d-%H%M%S-%f}-{suffix}"
        self.card = {
            "id": self.id, "series": series + (f" · {instance()['name']}" if instance() else ""),
            "tvdbId": tvdb, "sxxeyy": sxxeyy,
            **({"childId": direct_child.id, "selector": direct_child.request.selector} if direct_child else {}),
            "service": show["service"], "kind": kind, "started": now.isoformat(), "ended": None, "outcome": None,
            "episodeId": ep.get("id"), "serviceEpisode": service_sxxeyy or sxxeyy,
            # For Activity's detail: where it stands (queued, downloading, finishing, importing),
            # the job's live figures, every track seen so far, and why it ended as it did.
            "step": "queued", "live": {}, "tracks": [], "parts": None, "cause": "", "detail": "",
            **({"batch": batch} if batch else {}),  # picked with others: one job in Activity
            **({"instance": instance()["name"]} if instance() else {}),  # for another Sonarr: its name
        }
        if kind == "retry" or batch:  # in a job: one card per episode, whatever its tries
            self.take_over_failures(batch)
        elif kind in AUTOMATIC:  # a sync or a release burst trying again: one card for its failures in a row
            self.take_over_failures(automatic=True)
        self.log = (RUNS_DIR / f"{self.id}.log").open("ab")
        self.raw(f"\x1b[90m── {now.astimezone(LOCAL):%a %d %b %H:%M:%S} · {kind} ──\x1b[0m\r\n".encode())
        EpisodeRun.active.add(self.id)  # before its first card is saved: the history never offers a card being born for deletion
        try:
            self.save()
        except BaseException:
            EpisodeRun.active.discard(self.id)  # no card, no run
            self.log.close()
            raise
        current.run = self

    def say(self, text: str) -> None:
        text = no_credentials(text)
        print(text, flush=True)
        self.raw(f"{text}\r\n".encode())

    def raw(self, chunk: bytes) -> None:
        self.log.write(chunk)
        self.log.flush()

    def step(self, name: str) -> None:
        self.card["step"] = name
        self.save()

    def set_approval(self, approval: dict | None) -> None:
        """Publish one approval only in memory for this run, or clear it."""
        message = approval.get("message") if isinstance(approval, dict) else None
        with EpisodeRun._approval_lock:
            if isinstance(message, str) and message:
                EpisodeRun._approvals[self.id] = {
                    "run": self.id,
                    "service": str(self.card.get("service") or ""),
                    "message": message[:2000],
                }
            else:
                EpisodeRun._approvals.pop(self.id, None)

    @classmethod
    def approvals(cls) -> list[dict[str, str]]:
        with cls._approval_lock:
            return [dict(approval) for approval in cls._approvals.values()]

    def set_authentication(self, value: dict | None) -> None:
        """Publish one redacted lifecycle state for this run; keep only terminal states on disk."""
        observation = authentication_observation(value)
        with EpisodeRun._authentication_lock:
            if observation and observation["state"] not in TERMINAL_AUTHENTICATION_STATES:
                EpisodeRun._authentications[self.id] = {
                    "run": self.id,
                    "service": str(self.card.get("service") or ""),
                    "observation": observation,
                    **({"backend": self.card["backend"]} if self.card.get("backend") else {}),
                }
                return
            EpisodeRun._authentications.pop(self.id, None)
        if observation and observation["state"] in TERMINAL_AUTHENTICATION_STATES:
            if self.card.get("authentication") != observation:
                self.card["authentication"] = observation
                self.save()

    @classmethod
    def authentications(cls) -> list[dict]:
        with cls._authentication_lock:
            return [
                {**item, "observation": dict(item["observation"])}
                for item in cls._authentications.values()
            ]

    def observe_authentication(self, service: str, backend: str, state: str) -> None:
        """Persist a classified provider result when that provider attempt completes."""
        observed_at = datetime.now(timezone.utc).isoformat()
        failures = authentication_failures(self.card)
        failure_backends = authentication_failure_backends(self.card)
        attempt_failures = self.card.setdefault("auth_attempt_failures", {})
        if state == "validated":
            validations = self.card.setdefault("auth_validations", {})
            previous = validations.get(service) if isinstance(validations.get(service), dict) else {}
            if observed_at >= previous.get("observed_at", ""):
                validations[service] = {"backend": backend, "observed_at": observed_at}
            if failure_backends.get(service, "") == backend and failures.get(service, "") <= observed_at:
                failures.pop(service, None)
                failure_backends.pop(service, None)
                attempt_failures.pop(service, None)
        else:
            failures[service] = observed_at
            failure_backends[service] = backend
            attempt_failures[service] = {"backend": backend, "observed_at": observed_at}
        if failures:
            self.card["auth_failures"] = failures
            self.card["auth_failure_backends"] = failure_backends
        else:
            self.card.pop("auth_failures", None)
            self.card.pop("auth_failure_backends", None)
        self.save()
        try:
            record_authentication_observation(service, backend, state, observed_at)
        except OSError as error:
            print(f"Could not persist authentication observation: {no_credentials(error)}", flush=True)

    def durable_child(self) -> jobs.JobChild | None:
        if identifier := self.card.get("childId"):
            job = job_store().get_job(self.card["batch"])
            return next((c for c in job.children if c.id == identifier), None) if job else None
        return durable_child(self.card.get("batch"), self.card.get("episodeId"), self.card.get("instance"))

    def finish_durable(self, outcome: str, cause: str, auth_failed: bool) -> None:
        batch = self.card.get("batch")
        child = self.durable_child()
        if not batch or not child or child.state not in jobs.ACTIVE_CHILD_STATES:
            return
        store = job_store()
        held = batch in paused_jobs or pause_all_active
        if outcome in ("downloaded", "kept", "import"):
            store.complete_child(batch, child.id, paused=held)
        elif outcome == "stopped":
            store.stop_child(batch, child.id, paused=held)
        elif outcome == "cancelled":
            store.cancel_child(batch, child.id, paused=held)
        elif outcome in ("failed", "unavailable"):
            if self.card.get("unconfirmed_job"):
                if getattr(current, "audio_batch", None) != batch or not (child.attempt_job_id or child.submission):
                    pause_job(batch, True)
                return
            failure = jobs.classify_failure(
                cause, error_code=self.failure_code, phase=(self.card.get("live") or {}).get("phase") or "",
                stage=self.failure_stage, auth_failed=auth_failed,
            )
            with jobs_lock:
                job = store.fail_child(batch, child.id, failure, paused=held)
                hold_siblings = failure.scope == "shared" and job.state in jobs.ACTIVE_JOB_STATES
                if hold_siblings:
                    paused_jobs.add(batch)
            if hold_siblings:
                pause_job(batch, True)

    def finish(self, outcome: str, cause: str = "", detail: str = "", *, auth_failed: bool = False) -> None:
        if asked := self.card.pop("prompt", None):  # failed or stopped mid-question: nobody can answer it now
            close_question(asked["id"])
        self.set_approval(None)
        self.set_authentication(None)
        if getattr(current, "run", None) is self:
            current.run = None
        try:
            self.finish_durable(outcome, cause, auth_failed)
        except jobs.JobStoreError as error:
            print(no_credentials(error), flush=True)
            if batch := self.card.get("batch"):
                with jobs_lock:
                    paused_jobs.add(batch)
        self.card.update(cause=no_credentials(cause), detail=no_credentials(detail))
        self.log.close()
        ended = datetime.now(timezone.utc).isoformat()
        self.card.update(ended=ended, outcome=outcome)
        failures = authentication_failures(self.card)
        failure_backends = authentication_failure_backends(self.card)
        validations = authentication_validations(self.card)
        stored_attempt_failures = self.card.get("auth_attempt_failures")
        attempt_failures = {
            failed_service: {
                "backend": str(result.get("backend") or ""),
                "observed_at": result["observed_at"],
            }
            for failed_service, result in stored_attempt_failures.items()
            if failed_service and isinstance(result, dict) and isinstance(result.get("observed_at"), str)
        } if isinstance(stored_attempt_failures, dict) else {}
        service = self.card.get("service")
        backend = str(self.card.get("backend") or "")
        if outcome in ("downloaded", "kept", "import"):  # a later try of this attempt got through: nothing left unconfirmed (#10)
            self.card.pop("unconfirmed_job", None)
            for validated_service, result in validations.items():
                if failure_backends.get(validated_service, "") == result["backend"] and failures.get(
                    validated_service, ""
                ) <= result["observed_at"]:
                    failures.pop(validated_service, None)
                    failure_backends.pop(validated_service, None)
            self.card["auth_validations"] = validations
        elif auth_failed and not attempt_failures:
            failures[service] = ended
            failure_backends[service] = backend
            attempt_failures[service] = {"backend": backend, "observed_at": ended}
        for key in ("auth_failure", "auth_failure_at", "auth_failure_service"):
            self.card.pop(key, None)
        if failures:
            self.card["auth_failures"] = failures
            self.card["auth_failure_backends"] = failure_backends
        else:
            self.card.pop("auth_failures", None)
            self.card.pop("auth_failure_backends", None)
        self.card.pop("auth_attempt_failures", None)
        if outcome in ("downloaded", "import", "kept"):  # a new file: the release watch must not see it missing
            _broadcast_episodes.clear()
        if outcome == "downloaded" and not self.card.get("childId"):
            drop_upgrade_find(self.card.get("instance", ""), self.card.get("tvdbId"), self.card.get("sxxeyy"))
        self.fold_checks()
        try:
            self.save()
            try:
                for validated_service, result in validations.items():
                    record_authentication_observation(
                        validated_service, result["backend"], "validated", result["observed_at"]
                    )
                for failed_service, result in attempt_failures.items():
                    record_authentication_observation(
                        failed_service, result["backend"], "needs_user_action", result["observed_at"]
                    )
            except OSError as error:
                print(f"Could not persist authentication observation: {no_credentials(error)}", flush=True)
        finally:
            # Only once its end is on disk: the page, told a run ended, reads the history at once; read between the two, a
            # card without an end that no run follows was "interrupted", and stayed so on the page (by mj23au, #17).
            # Its end not written (a full disk): no longer running all the same, or it stays so until a restart
            EpisodeRun.active.discard(self.id)
            with slots:
                stop_waiting.discard(self.id)
        prune_runs()

    def take_over_failures(self, batch: str | None = None, automatic: bool = False) -> None:
        """A retry takes the place of this episode's failed, stopped, cancelled or cut-off attempts (in a job,
        that job's): one line in the history, their logs before its own, and how many attempts it makes in all.
        An automatic try (the sync, a release burst) takes only the automatic tries that failed before it: what
        was stopped or picked by hand keeps its own card. The failure last told carries over: told once."""
        if self.card.get("childId"):
            return
        attempts = 1
        for path in sorted(RUNS_DIR.glob(f"*-{self.card['tvdbId']}-{self.card['sxxeyy']}.json")):
            try:
                c = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            cut_off = not c.get("ended") and c["id"] not in EpisodeRun.active
            if c["id"] == self.id or not (cut_off or c.get("outcome") in ("failed", "stopped", "cancelled")):
                continue
            if c.get("instance", "") != self.card.get("instance", ""):
                continue  # the same episode, for another Sonarr
            if batch and c.get("batch") != batch:
                continue  # another job's: its own card there
            if automatic and (c.get("kind") not in AUTOMATIC or c.get("outcome") != "failed"):
                continue
            if c.get("told"):
                self.card["told"] = c["told"]
            carry_authentication_failures(self.card, c)
            pending = c.get("unconfirmed_job") or ({"backend": c.get("backend"), "job_id": c.get("job_id")} if cut_off else {})
            if pending.get("job_id") and (child := self.durable_child()) and child.attempt_job_id == pending["job_id"]:
                self.card.setdefault("unconfirmed_job", pending)
            log = RUNS_DIR / f"{c['id']}.log"
            if log.exists():
                with (RUNS_DIR / f"{self.id}.log").open("ab") as mine:
                    mine.write(log.read_bytes())
            attempts += c.get("attempts", 1)
            for old in RUNS_DIR.glob(f"{c['id']}.*"):
                old.unlink(missing_ok=True)
        self.card["attempts"] = attempts

    def fold_checks(self) -> None:
        """This episode's earlier "not out yet" cards, taken into this one: their count, and their logs before its own."""
        if self.card.get("childId"):
            return
        earlier = []
        for path in sorted(RUNS_DIR.glob(f"*-{self.card['tvdbId']}-{self.card['sxxeyy']}.json")):
            try:
                c = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if c["id"] != self.id and c.get("outcome") == "unavailable" and c.get("ended") and c.get("instance", "") == self.card.get("instance", ""):
                earlier.append(c)
        if not earlier:
            self.card.setdefault("checks", 1)
            return
        log = RUNS_DIR / f"{self.id}.log"
        mine = log.read_bytes() if log.exists() else b""
        before = b"".join((RUNS_DIR / f"{c['id']}.log").read_bytes() for c in earlier if (RUNS_DIR / f"{c['id']}.log").exists())
        write_atomic(log, before + mine)
        for c in earlier:
            carry_authentication_failures(self.card, c)
        self.card["checks"] = sum(c.get("checks", 1) for c in earlier) + 1
        self.card["first_check"] = earlier[0].get("first_check") or earlier[0]["started"]
        for c in earlier:
            for path in RUNS_DIR.glob(f"{c['id']}.*"):
                path.unlink(missing_ok=True)

    def save(self) -> None:
        write_atomic(RUNS_DIR / f"{self.id}.json", json.dumps(self.card))


def tell_failure(run: EpisodeRun, cause: str, send) -> None:
    """A failure notified once: the same cause again (the next sync, the next try of a burst) says nothing new."""
    if run.card.get("told") != cause:
        send()
        run.card["told"] = cause


def prune_runs() -> None:
    cards = sorted(RUNS_DIR.glob("*.json"), reverse=True)  # ids start with the time: newest first
    too_old = (datetime.now(timezone.utc) - timedelta(days=RUNS_MAX_DAYS)).strftime("%Y%m%d")
    for card in cards[RUNS_KEEP:] + [c for c in cards[:RUNS_KEEP] if c.name[:8] < too_old]:
        if card.stem in EpisodeRun.active:  # still running: its card and log are written to yet
            continue
        for path in RUNS_DIR.glob(f"{card.stem}.*"):
            path.unlink(missing_ok=True)


class JobFailed(Exception):
    """unshackle ran the download and it failed (or was stopped). The message is all it
    said, for the terminal; `cause` the one line that matters, for notifications."""

    def __init__(self, message: str, status: str = "failed", cause: str = "", error_code: str = ""):
        super().__init__(message)
        self.status = status
        self.cause = cause or message
        self.error_code = error_code


FILE_CODEC = re.compile(r"\.(H\.?264|H\.?265|H\.?266|x264|x265|AVC|HEVC|AV1|VP9)\.", re.IGNORECASE)
CODEC_NAMES = {"h264": "H.264", "x264": "H.264", "avc": "H.264", "h265": "H.265", "x265": "H.265", "hevc": "H.265",
               "h266": "H.266", "av1": "AV1", "vp9": "VP9"}


def codec_in(name: str) -> str:
    """The video codec a file name says (Show.S01E01.WEB.H265.DDP5.1-TiNA.mkv: H.265); "" when none."""
    m = FILE_CODEC.search(name)
    return CODEC_NAMES.get(m.group(1).replace(".", "").lower(), "") if m else ""


def with_codec(label: str, codec: str) -> str:
    """A video track's label with its codec (video 1080p SDR H.265); any other track as it is."""
    return f"{label} {codec}" if codec and re.match(r"(Part \d+ · )?video\b", label) else label


def job_cause(job: dict) -> str:
    """Why a job failed, concisely: Unshackle's own error (what it printed on stderr),
    else serve's message without its "Worker exited with code 1:" wrapping."""
    stderr = (job.get("worker_stderr") or "")[-20_000:]  # its end: a service may put a whole page in it
    if (m := re.search(r"^Stderr:[ \t]*(.+?)\s*(?:^Worker failed|\Z)", stderr, re.M | re.S)) and m.group(1).strip():
        message = m.group(1).strip()
    else:
        message = job.get("error_message") or job.get("status") or "failed"
    message = re.sub(r"^(?:Worker exited with code \d+:\s*)+", "", message).strip()
    if GENERIC_CAUSE.fullmatch(message):  # says nothing ("Download failed with exit code 1"): the last error it logged
        log = job.get("log")
        text = "\n".join([job.get("error_details") or "", stderr, "\n".join(map(str, log)) if isinstance(log, list) else str(log or "")])
        if found := ERROR_LINE.findall(re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text[-50_000:])):
            message = found[-1].strip()[:500]
    if "Traceback (most recent call last):" in message:
        final_traceback = message.rsplit("Traceback (most recent call last):", 1)[-1]
        final_traceback = re.split(r"^Worker failed with error:", final_traceback, maxsplit=1, flags=re.M)[0]
        match = re.search(r"^[\w.]+:[ \t]*(.*)$", final_traceback, re.M)
        if match:
            reason = "\n".join(filter(None, [match[1].strip(), final_traceback[match.end():].strip()]))
        else:
            reason = next((line.strip() for line in reversed(final_traceback.splitlines()) if line.strip()), "failed")
        message = reason or "failed"
    return no_credentials(message)


GENERIC_CAUSE = re.compile(r"(?:Download failed with exit code \d+|failed|error|unknown error)\.?", re.IGNORECASE)
# a line that names the error: "ProxyError: …", "PermissionError: [Errno 13] Permission denied: '…/titles.json'"
ERROR_LINE = re.compile(r"\b[A-Z]\w*(?:Error|Exception)\b: [^\n]+|Permission denied[^\n]*")


def approval_from_job(job: dict, terminal: bool = False) -> dict | None:
    """The current or legacy core's approval, normalised without logging or retaining it."""
    if terminal:
        return None
    approval = job.get("approval")
    if isinstance(approval, dict) and isinstance(approval.get("message"), str) and approval["message"]:
        return {"message": approval["message"]}
    action = job.get("action_needed")
    if isinstance(action, dict) and action.get("code"):
        lines = [str(action.get("message") or "Approve this device")]
        if action.get("url"):
            lines.append(f"Open: {action['url']}")
        lines.append(f"Code: {action['code']}")
        return {"message": "\n".join(lines)}
    notice = job.get("notice")
    return {"message": str(notice)} if notice else None


def approval_fragments(job: dict, approval: dict | None) -> set[str]:
    """Known secret-bearing approval text to exclude from legacy core output."""
    message = str((approval or {}).get("message") or "")
    fragments = {line.strip() for line in message.splitlines() if len(line.strip()) >= 4}
    fragments.update(re.findall(r"https?://[^\s\"<>]+", message))
    # Only what looks like a code: "enter your code ABCD-1234" must not take "your" with it
    for match in (*re.finditer(
        r"\b(?:code(?:\s+is)?|(?:enter|use)(?:\s+the)?(?:\s+code)?)\s*(:?)\s*([A-Za-z0-9-]{4,32})",
        message,
        re.IGNORECASE,
    ), *re.finditer(r"\bapprove\s*(:?)\s*([A-Za-z0-9-]{4,32})", message, re.IGNORECASE)):
        labelled, candidate = match.groups()  # "code: abcd" is a code in any case; "code expires" is a sentence
        if labelled or candidate.isupper() or any(character.isdigit() or character == "-" for character in candidate):
            fragments.add(candidate)
    action = job.get("action_needed")
    if isinstance(action, dict):
        fragments.update(str(action[key]) for key in ("message", "url", "code") if action.get(key))
    return fragments


def without_approval(text: str, fragments: set[str]) -> str:
    for fragment in sorted(fragments, key=len, reverse=True):
        text = text.replace(fragment, "[approval removed]")
    return text


LEGACY_OPEN_APPROVAL = re.compile(
    r"\bopen\s+(https?://[^\s\"<>]+)\s+and\s+enter\s+([A-Za-z0-9-]{4,32})",
    re.IGNORECASE,
)
LEGACY_GOTO_APPROVAL = re.compile(
    r"\bgo to:\s*(https?://[^\s\"<>]+)[^\n]*\n[^\n]*(?:enter|use)(?:\s+the)?\s+code\s*:\s*([A-Za-z0-9-]{4,32})",
    re.IGNORECASE,
)
LEGACY_CODE_ONLY_APPROVAL = re.compile(
    r"^\s*(?:enter|use)\s+the\s+code\s+:\s*([A-Za-z0-9-]{4,32})\s*$",
    re.IGNORECASE | re.MULTILINE,
)
def legacy_approval_fragments(text: str) -> set[str]:
    """Codes and URLs from recognizable legacy approval instructions."""
    fragments = set()
    for match in LEGACY_OPEN_APPROVAL.finditer(text):
        fragments.update(match.groups())
    for match in LEGACY_GOTO_APPROVAL.finditer(text):
        fragments.update(match.groups())
    fragments.update(match.group(1) for match in LEGACY_CODE_ONLY_APPROVAL.finditer(text))
    return fragments


def legacy_approval_source_lines(text: str) -> dict[int, set[str]]:
    """Approval values owned by each line of a recognizable instruction."""
    lines: dict[int, set[str]] = {}
    newlines = [index for index, character in enumerate(text) if character == "\n"]
    for pattern in (LEGACY_OPEN_APPROVAL, LEGACY_GOTO_APPROVAL, LEGACY_CODE_ONLY_APPROVAL):
        for match in pattern.finditer(text):
            first = bisect.bisect_left(newlines, match.start())
            last = bisect.bisect_left(newlines, match.end())
            owned = set(match.groups())
            for line in range(first, last + 1):
                lines.setdefault(line, set()).update(owned)
    return lines


def _redact_approval_lines(path: Path, values: set[str], preserve_sources: bool = False) -> bool:
    """Remove approval lines, optionally keeping recognizable source instructions for a second pass."""
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return False
    lines = text.splitlines(keepends=True)
    source_lines = legacy_approval_source_lines(text) if preserve_sources else {}
    cleaned = []
    changed = False
    for index, line in enumerate(lines):
        legacy_approval = LEGACY_OPEN_APPROVAL.search(line)
        if owned := source_lines.get(index):
            source_line = line
            placeholders = {}
            for position, fragment in enumerate(sorted(owned, key=len, reverse=True)):
                placeholder = f"\0approval-source-{position}\0"
                source_line = source_line.replace(fragment, placeholder)
                placeholders[placeholder] = fragment
            source_line = without_approval(source_line, values)
            for placeholder, fragment in placeholders.items():
                source_line = source_line.replace(placeholder, fragment)
            changed |= source_line != line
            cleaned.append(source_line)
            continue
        if legacy_approval or any(value in line for value in values):
            if not cleaned or cleaned[-1] != "[approval removed]\n":
                cleaned.append("[approval removed]\n")
            changed = True
        else:
            cleaned.append(line)
    if changed:
        write_atomic(path, "".join(cleaned))
    return changed


def clean_approval_history() -> dict[str, int]:
    """Remove legacy retained approvals while preserving unrelated history."""
    counts = {"cards": 0, "logs": 0, "inbox": 0, "sent": 0}
    known_values: set[str] = set()
    inbox = None
    kept_inbox = []
    inbox_changed = False
    if INBOX_FILE.exists():
        inbox = read_inbox()
        for item in inbox.get("items") or []:
            action = item.get("action") if isinstance(item, dict) else None
            if isinstance(action, dict) and action.get("code") and action.get("url") and not action.get("kind"):
                known_values.update(str(action[key]) for key in ("code", "url") if action.get(key))
                counts["inbox"] += 1
            else:
                kept_inbox.append(item)

    local_log = UNSHACKLE.local.log_file
    log_paths = list(RUNS_DIR.glob("*.log")) if RUNS_DIR.exists() else []
    log_paths.extend((local_log, local_log.with_suffix(".log.1")))
    log_paths = list(dict.fromkeys(log_paths))
    for path in log_paths:
        try:
            known_values.update(legacy_approval_fragments(path.read_text(errors="replace")))
        except OSError:
            continue

    cards = []
    for path in RUNS_DIR.glob("*.json") if RUNS_DIR.exists() else []:
        try:
            card = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        notice, action = card.get("notice"), card.get("action")
        legacy_job = {"action_needed": action} if isinstance(action, dict) else {}
        legacy_approval = {"message": str(notice)} if notice else approval_from_job(legacy_job)
        values = approval_fragments(legacy_job, legacy_approval)
        known_values.update(values)
        cards.append((path, card, values))

    for item in kept_inbox:
        if not isinstance(item, dict):
            continue
        for key in ("title", "message"):
            if item.get(key):
                cleaned = without_approval(str(item[key]), known_values)
                inbox_changed |= cleaned != item[key]
                item[key] = cleaned

    changed_cards = set()
    for path, card, own_values in cards:
        retained = "\n".join(str(card.get(key) or "") for key in ("cause", "detail", "told"))
        values = own_values | {value for value in known_values if value in retained}
        if not values:
            continue
        changed = False
        for key in ("cause", "detail", "told"):
            if card.get(key):
                cleaned = without_approval(str(card[key]), values)
                changed |= cleaned != card[key]
                card[key] = cleaned
        if changed:
            write_atomic(path, json.dumps(card))
            changed_cards.add(path)

    if SENT_FILE.exists():
        sent = read_json(SENT_FILE, [])
        def retained_approval(item: dict) -> bool:
            title = str(item.get("title") or "")
            legacy_title = re.search(r"\bneeds you:\s*[A-Za-z0-9-]{4,32}\s*$", title, re.IGNORECASE)
            return bool(legacy_title or any(value in title for value in known_values))

        kept = [item for item in sent if not retained_approval(item)]
        counts["sent"] = len(sent) - len(kept)
        if counts["sent"]:
            write_atomic(SENT_FILE, json.dumps(kept))

    if inbox is not None and inbox_changed:
        write_atomic(INBOX_FILE, json.dumps(inbox))

    changed_logs = set()
    for path in log_paths:
        if _redact_approval_lines(path, known_values, preserve_sources=True):
            changed_logs.add(path)
    for path in log_paths:
        if _redact_approval_lines(path, known_values):
            changed_logs.add(path)
    counts["logs"] = len(changed_logs)
    for path, card, own_values in cards:
        if not own_values or not ("notice" in card or "action" in card):
            continue
        card.pop("notice", None)
        card.pop("action", None)
        write_atomic(path, json.dumps(card))
        changed_cards.add(path)
    if inbox is not None and counts["inbox"]:
        inbox["items"] = kept_inbox
        write_atomic(INBOX_FILE, json.dumps(inbox))
    counts["cards"] = len(changed_cards)
    return counts


def ask_for_input(run: EpisodeRun, prompt: str | None) -> None:
    """A question the service asks while downloading (an OTP code sent by e-mail, a profile PIN):
    on the run's card and in the bell, with a field to answer; sent once per question."""
    had = run.card.get("prompt")
    if prompt and prompt != (had or {}).get("text"):
        if had:
            close_question(had["id"])  # replaced ("wrong code, try again"): the old question no longer waits
        service = run.card["service"]
        run.card["prompt"] = {"id": uuid.uuid4().hex[:12], "text": prompt, "service": service, "run": run.id}
        run.say(f"\r\n\x1b[33m{service} asks: {prompt}\x1b[0m")
        notify((read_file().get("notifications") or {}), "warning", f"{service} asks you something",
               f"{prompt}\nAnswer in DownStream, for {run.card['series']} {run.card['sxxeyy']}.",
               action={"kind": "input", **run.card["prompt"]})
    elif not prompt and had:
        del run.card["prompt"]
        close_question(had["id"])
        run.say(f"\r\n\x1b[32m{had['service']}: answered, going on\x1b[0m")


slots = threading.Condition()
slot_jobs: dict[str, list[str]] = {}  # by server name ("" the main one): the jobs holding its download slots
slot_line: dict[str, list[str]] = {}  # by server name: the jobs waiting for one, in the order they asked
stop_waiting: set[str] = set()  # runs stopped from Activity while they waited for a slot
slot_active: dict[str, int] = {}  # jobs with an episode downloading now: how many (a retry with another Replace runs beside its job)
lent: dict[str, str] = {}  # jobs that lent their slot to a retry between two episodes: the server whose line keeps their place
job_order: dict[str, int] = {}  # job -> its place: numbered when picked, so the line keeps the order picks were made
job_numbers = itertools.count()
RETRY_FIRST = 10**9  # a retry's number: below every pick's, so it is first in line (in the order retries were asked)


def number_job(job: str, retry: bool = False) -> None:
    """A job's place in the line for download slots, taken when it is picked (sync), not when its first episode is
    ready to download: an episode checks the service first, and a later pick's may be ready sooner (#10). A retry
    goes before the picks waiting."""
    with slots:
        job_order.setdefault(job, next(job_numbers) - (RETRY_FIRST if retry else 0))


def slot_job(run: EpisodeRun | None) -> str:
    """Who holds a download slot: an episode's job (its batch: episodes picked together), else the episode itself."""
    return (run.card.get("batch") if run else None) or (run.id if run else uuid.uuid4().hex)


def stop_waiting_runs(run_ids: list[str]) -> None:
    with slots:
        stop_waiting.update(run_ids)
        slots.notify_all()


def waiting_for_slot(job: str, holders: list[str], line: list[str], run: EpisodeRun | None) -> tuple[bool, int]:
    held = (pause_all_active or (isinstance(run, EpisodeRun) and job in paused_jobs)) and not (
        run and run.card.get("job_id")
    )
    limit = int(SETTINGS.get("downloads_at_once") or 0)
    full = limit and job not in holders and (
        len(holders) >= limit or next((j for j in line if j not in paused_jobs), job) != job
    )
    return bool(held or full), 0 if held else limit


@contextlib.contextmanager
def download_slot(server: str, run: EpisodeRun | None = None):
    """Settings › Connections › Unshackle, Downloads at once: past that many on a server, a download waits for one to end
    (a small NAS kept to one; by mj23au, #10). 0: as many as serve takes, which queues the rest itself.
    A slot is a job's, not an episode's: a job keeps it from one episode to its next until it ends (release_job), so
    picks run whole, in the order they were made: Season 1 picked before Season 2 is done first (#10, by mj23au)."""
    job = slot_job(run)
    with slots:
        holders = slot_jobs.setdefault(server, [])
        if job not in holders:  # its job doesn't hold a slot yet: in line, first asked, first served
            line = slot_line.setdefault(server, [])
            # an episode on its own: numbered as it comes, a retry first
            job_order.setdefault(job, next(job_numbers) - (RETRY_FIRST if run and run.card.get("kind") == "retry" else 0))
            told = False
            try:
                if lent.get(job) == server:  # a job that lent its slot to a retry is in line already, at its place
                    del lent[job]
                else:
                    if (kept := lent.pop(job, None)) is not None:  # its place was kept on another server: no longer
                        if job in slot_line.get(kept, []):  # that one place only: another sync of the job may wait there
                            slot_line[kept].remove(job)
                    line.append(job)
                # in the order picked, whenever each got here; a job paused while it waited lost its number: last
                line.sort(key=lambda j: job_order.get(j, float("inf")))
                # another sync of its batch may take the slot while it waits: it shares that one (#114)
                while (wait := waiting_for_slot(job, holders, line, run))[0]:
                    limit = wait[1]
                    if run and run.id in stop_waiting:
                        stop_waiting.discard(run.id)
                        raise JobFailed("Stopped before it started", "cancelled")
                    if limit and run and not told:
                        run.say(f"\r\n\x1b[90mWaiting: {limit} download{'s' if limit > 1 else ''} at once on this server\x1b[0m")
                        told = True
                    # waiting here, it keeps no idle slot elsewhere: two jobs holding each other's server would never
                    # end (#45); checked on every wake, as its last download elsewhere may end while it waits
                    for other, held in slot_jobs.items():
                        if other != server and job not in slot_active and job in held:
                            held.remove(job)
                            slots.notify_all()
                    slots.wait(2)
                if run and run.id in stop_waiting:  # stopped, then its batch got in before it woke: still stopped
                    stop_waiting.discard(run.id)
                    raise JobFailed("Stopped before it started", "cancelled")
            finally:
                line.remove(job)
                slots.notify_all()
            if job not in holders:
                holders.append(job)
        slot_active[job] = slot_active.get(job, 0) + 1
    try:
        yield
    finally:
        batch = run.card.get("batch") if run else None
        with slots:  # one step: another episode of the job starting in between keeps the slot it takes
            if slot_active.get(job, 0) > 1:
                slot_active[job] -= 1
            else:
                slot_active.pop(job, None)
                slots.notify_all()  # its slots are idle now: a wait of its own elsewhere gives them back
            # on its own (or the sync's), or its job paused: the slot goes with it; held around it (a run between its
            # tries, run_job_retrying): kept till that ends
            if job not in slot_active and (not batch or batch in paused_jobs):
                release_job(job, keep_place=bool(batch))
            elif job not in slot_active:  # held around it still (between tries): nothing to lend yet
                # a retry waits: the job lends its slot between two episodes, and keeps its place in line
                line = slot_line.setdefault(server, [])
                if any(job_order.get(j, 0) < 0 for j in line):
                    release_job(job, keep_place=True)
                    line.append(job)  # its place kept: after the retry, before the jobs picked after it
                    lent[job] = server
                    line.sort(key=lambda j: job_order.get(j, float("inf")))


def release_job(job: str | None, keep_place: bool = False) -> None:
    """A job's download slots, back for the next in line: when it ends, or is paused (#10), or lent to a retry."""
    if not job:
        return
    with slots:
        for holders in slot_jobs.values():
            while job in holders:
                holders.remove(job)
        if not keep_place:
            job_order.pop(job, None)
            if lent.pop(job, None) is not None:  # and the place it kept after lending its slot, gone
                for line in slot_line.values():
                    while job in line:
                        line.remove(job)
        slots.notify_all()


def run_job(payload: dict, run: EpisodeRun | None = None, poll: float = 0.5, job_id: str | None = None) -> list[str]:
    """Hand the download to unshackle serve (the run's own, when another one has its service) and follow it to
    the end, drawing its progress in the run's log (the web page's terminal). Returns the files it made. With a
    job_id: that job, already on serve, followed again instead of a new download."""
    backend = backend_named(run.card.get("backend") if run else None)
    with download_slot(backend.name or "", run):
        try:
            return follow_job(backend, payload, run, poll, job_id)
        finally:
            if run:
                run.set_approval(None)
                run.set_authentication(None)


def unconfirmed_still_on(run: EpisodeRun | None) -> str | None:
    """Before a retry: the run's earlier job that serve never confirmed stopped (it didn't answer the cancel), when it
    is still there, queued, downloading or completed: followed again rather than a second download into the same
    folder. None when serve answers it has gone (404 no such job, failed, cancelled). Any other refusal, unreachable
    or busy (429, 500, 401...) included, says nothing of it: the UnshackleError goes on, and the retry waits again (#10)."""
    pending = (run.card.get("unconfirmed_job") if run else None) or {}
    if not pending.get("job_id"):
        return None
    try:
        status = backend_named(pending.get("backend") or None).job(pending["job_id"]).get("status")
    except UnshackleError as e:
        if e.status != 404:
            raise
        status = None  # serve answered 404: nothing of it runs any more
    if status in ("queued", "downloading", "completed"):
        return pending["job_id"]
    run.card.pop("unconfirmed_job", None)
    return None


def work_root() -> Path | None:
    """Unshackle's work folder (unshackle.yaml's directories: temp) as DownStream sees it, where serve muxes the
    file: UNSHACKLE_TEMP_DIR (with Docker, that folder mounted read only), else the local Unshackle's own. None when
    unknown: the mux is then shown without how far it is."""
    if SETTINGS.get("unshackle_temp_dir"):
        return Path(SETTINGS["unshackle_temp_dir"])
    if UNSHACKLE.mode == "local":
        try:
            return UNSHACKLE.local.paths(str(SETTINGS.get("unshackle_command") or "")).get("temp")
        except (UnshackleError, OSError, subprocess.SubprocessError):
            return None
    return None


def task_folders(root: Path | None) -> set[Path]:
    """serve's work folders, one per download running (task_<id>)."""
    try:
        return {p for p in root.iterdir() if p.name.startswith("task_") and p.is_dir()} if root else set()
    except OSError:
        return set()


work_claimed: dict[Path, str] = {}  # a work folder -> the run it is the download of


def mux_progress(folder: Path) -> dict | None:
    """How far serve's mux is: the .muxed file it writes, against what goes in it, the video (the largest other file:
    a DV one is rebuilt next to its source) with every audio and subtitle track. None before the mux starts."""
    def size(p: Path) -> int:
        try:
            return p.stat().st_size
        except OSError:  # gone meanwhile
            return 0
    try:
        files = [p for p in folder.iterdir() if p.is_file()]
    except OSError:
        return None
    muxed = [p for p in files if ".muxed." in p.name]
    if not muxed:
        return None
    rest = [p for p in files if p not in muxed]
    tracks = [p for p in rest if p.name.startswith(("Audio_", "Subtitle_"))]
    video = max((p for p in rest if p not in tracks and not p.name.startswith("Chapters_")), key=size, default=None)
    total = sum(map(size, tracks)) + (size(video) if video else 0)
    done = size(max(muxed, key=lambda p: p.name))  # the one being written: the highest number
    return {"done": done, "total": total} if total else None


def check_stop_before_submit(run: EpisodeRun | None) -> None:
    with slots:
        if run and run.id in stop_waiting:
            raise JobFailed("Stopped before it started", "cancelled")


def submit_job(backend, payload: dict, run: EpisodeRun | None) -> str:
    batch = str(run.card.get("batch") or "") if isinstance(run, EpisodeRun) else ""
    child = run.durable_child() if batch and run is not None else None
    store = job_store() if child else None
    if child and child.state in jobs.TERMINAL_CHILD_STATES:
        raise JobFailed("Stopped before it started", "cancelled")
    if isinstance(run, EpisodeRun) and run.direct_output_dir is not None:
        # The slot or a retry may have waited since this folder was first checked.
        run.failure_stage = "output_path"
        jobs.direct_output_path(str(run.direct_output_dir), DOWNLOADS)
        run.failure_stage = ""
    submission = None
    if store and child and payload.get("output_dir") and payload.get("title_id"):
        submission = jobs.Submission(backend.name or "", str(payload["service"]), str(payload["title_id"]),
                                     str(payload["output_dir"]), tuple(payload.get("wanted") or ()),
                                     datetime.now(timezone.utc))
        store.set_child_submission(batch, child.id, submission)
    check_stop_before_submit(run)
    try:
        job_id = backend.download(payload)
    except (KeyError, UnshackleError) as error:
        if store and child and submission and isinstance(error, UnshackleError) and (
            error.retry_after or (error.status is not None and 400 <= error.status < 500)
        ):
            store.set_child_submission(batch, child.id, None)
        if isinstance(error, KeyError) and error.args == ("job_id",):
            raise UnshackleError("Unshackle did not return a download job ID") from error
        raise
    if not isinstance(job_id, str) or not job_id.strip():
        raise UnshackleError("Unshackle did not return a download job ID")
    job_id = job_id.strip()
    if store and child and run is not None:
        try:
            store.start_child_attempt(batch, child.id, job_id, backend=backend.name or "")
        except jobs.JobStoreError:
            try:
                backend.cancel(job_id)
            except UnshackleError:
                run.card["unconfirmed_job"] = {"backend": backend.name or "", "job_id": job_id}
                run.save()
            raise
    return job_id


def follow_job(backend, payload: dict, run: EpisodeRun | None, poll: float, job_id: str | None = None) -> list[str]:
    root = work_root() if run and not backend.name else None  # another server's work folder is out of reach
    before, work = task_folders(root), None
    asked = payload.get("vcodec") or []  # one codec asked: the video's, until the file says which came
    codec = CODEC_NAMES.get(str(asked[0]).replace(".", "").lower(), str(asked[0])) if len(asked) == 1 else ""
    followed = bool(job_id)  # a job already on serve, followed again: its folder was there before (job_id is set below)
    if job_id:
        trace(f"unshackle serve{f' {backend.name}' if backend.name else ''} still has job {job_id}: followed again")
        if run:
            run.card.pop("unconfirmed_job", None)  # confirmed: it answers again
    else:
        check_stop_before_submit(run)
        job_id = submit_job(backend, payload, run)
        trace(f"unshackle serve{f' {backend.name}' if backend.name else ''} took it as job {job_id}")
    if run:  # what Activity's Stop button cancels; the figures, this job's from now (an ended try's: not cancelled)
        run.card["job_id"], run.card["live"] = job_id, {}
        run.save()
    last_status, line, saved = None, "", ""
    seen: dict[str, float] = {}  # serve lists only the tracks downloading now: keep the others
    timed: dict[str, list] = {}  # each track's [first seen, done]: how long it took
    labels: dict[str, str] = {}  # a track's key (its part and its place, or its label from an older serve): its label
    titles: list[str] = []
    misses, since, hinted, quiet_count, stop_asked, busy_since = 0, time.monotonic(), False, 0, False, None
    secret_approval_fragments: set[str] = set()

    def give_up() -> None:
        try:
            backend.cancel(job_id)  # gone for good: nothing of it may go on behind a retry
        except UnshackleError as refused:
            # serve couldn't be reached, or refused even that: the job may go on there and finish (by mj23au, #10).
            # Only 404 (no such job) means it is gone: nothing to keep
            if run and refused.status != 404:
                run.card["unconfirmed_job"] = {"backend": backend.name or "", "job_id": job_id}
                run.save()

    while True:
        try:
            job = backend.job(job_id)
            misses, busy_since = 0, None
        except UnshackleError as e:
            if e.retry_after:  # serve's limit of requests reached (Unshackle 6): waited for, not counted as a miss
                busy_since = time.monotonic() if busy_since is None else busy_since
                if time.monotonic() - busy_since >= BUSY_GIVE_UP:  # timed, not counted: an hourly limit gets through
                    give_up()
                    # the cause, a retry's test, without the name: a server named "timeout" is no network stumble
                    raise JobFailed(f"unshackle serve{f' {backend.name}' if backend.name else ''} stayed busy for "
                                    f"{BUSY_GIVE_UP // 3600} hours: its limit of "
                                    "requests for this key is still reached, the download is given up",
                                    cause=f"unshackle serve stayed busy for {BUSY_GIVE_UP // 3600} hours: its limit of "
                                    "requests for this key is still reached, the download is given up") from e
                time.sleep(min(e.retry_after, 120))
                continue
            # One status that didn't come is not a failed download: the job still runs on serve, and a
            # retry now would start it a second time into the same folder.
            misses += 1
            if misses >= POLL_MISSES or not (TRANSIENT.search(str(e)) or e.status == 500):
                give_up()
                raise
            time.sleep(max(poll, 5))
            continue
        status = job.get("status")
        if run and not stop_asked and status not in TERMINAL and run.id in stop_waiting:
            # Stop pressed as it was handed to serve, before the card named its job: cancelled from here
            try:
                backend.cancel(job_id)
                stop_asked = True
            except UnshackleError as e:  # asked again at the next look: it ends there if Activity's Stop got in first
                trace(f"cancelling job {job_id}: {no_credentials(e)}")
        if run and "authentication" in job:
            run.set_authentication(job.get("authentication"))
        snapshot_approval = approval_from_job(job)
        active_approval = None if status in TERMINAL else snapshot_approval
        secret_approval_fragments.update(approval_fragments(job, snapshot_approval))
        if run and status == "downloading":
            done = job.get("total_tracks") and int(job.get("completed_tracks") or 0) >= int(job.get("total_tracks") or 0)
            if done and "tracks_in" not in run.card:  # every track in: decrypting, then the mux, from now
                run.card["tracks_in"] = datetime.now(timezone.utc).isoformat()
            if str(job.get("phase") or "").startswith("mux"):
                run.card.setdefault("mux_from", datetime.now(timezone.utc).isoformat())
                if root and work is None:  # the folder that appeared with this download (or the one muxing, followed again)
                    new = [f for f in task_folders(root) - (set() if followed else before) if f not in work_claimed]
                    if followed:
                        new = [f for f in new if mux_progress(f)]
                    if len(new) == 1:
                        work = new[0]
                        work_claimed[work] = run.id
                if work is not None and (now := mux_progress(work)):
                    # at its very end serve deletes the tracks before it moves the file: what goes in never shrinks
                    now["total"] = max(now["total"], (run.card.get("mux") or {}).get("total") or 0)
                    run.card["mux"] = now
        if job.get("track_progress"):  # serve says something: it moves
            since = time.monotonic()
        if run and not hinted and status not in ("queued", *TERMINAL) and time.monotonic() - since > SIGN_IN_HINT:
            # nothing new from serve, no track, for 2 minutes: the service may wait for a sign-in
            hinted = True
            run.say(f"\r\n\x1b[33mNothing downloads yet: {run.card.get('service') or 'the service'} may be waiting for you "
                    f"to sign in. Look at Unshackle's log.\x1b[0m")
        if run:
            title = job.get("current_title") or ""
            if title and title not in titles:
                titles.append(title)
            active = {f"{title}|{t.get('index', t.get('label'))}": t for t in job.get("track_progress") or []}
            labels.update({k: str(t.get("label")) for k, t in active.items()})  # two tracks named alike stay two
            now = {k: float(t.get("progress") or 0) for k, t in active.items()}
            for key in seen:  # started before, not downloading now: done
                if key not in now and seen[key] < 100:
                    seen[key] = 100.0
            seen.update({k: max(v, seen.get(k, 0)) for k, v in now.items()})
            if status in TERMINAL and status == "completed":
                seen.update({k: 100.0 for k in seen})
            for key, value in seen.items():
                clock = timed.setdefault(key, [time.monotonic(), None])
                if value >= 100 and clock[1] is None:
                    clock[1] = time.monotonic()
            part = lambda key: f"Part {titles.index(key.split('|')[0]) + 1} · " if len(titles) > 1 and key.split("|")[0] in titles else ""
            run.card["tracks"] = [{"label": part(k) + with_codec(labels[k], codec), "progress": round(v, 1),
                                   **({"took": round(timed[k][1] - timed[k][0])} if timed[k][1] is not None else {})} for k, v in seen.items()]
            run.card["live"] = {k: job.get(k) for k in ("status", "progress", "speed", "completed_tracks", "total_tracks", "phase")}
            if status == "downloading" and run.card["step"] == "queued":
                if (batch := run.card.get("batch")) and isinstance(run, EpisodeRun) and (child := run.durable_child()) and child.state != "downloading":
                    job_store().mark_child_downloading(batch, child.id)
                run.card["step"] = "downloading"
            run.set_approval(active_approval)
            ask_for_input(run, job.get("input_prompt") if status not in TERMINAL else None)
            if (snapshot := json.dumps(run.card)) != saved:  # unchanged: not written again every half second, which
                run.save()                                   # would make every reader parse the whole history again
                saved = snapshot
        if DEBUG and run and status != last_status:
            snapshot = json.dumps({k: v for k, v in job.items()
                                   if k not in ("log", "track_progress", "parameters", "approval", "action_needed", "notice", "authentication")})
            trace("job: " + without_approval(snapshot, secret_approval_fragments)[:1500], debug=True)
        if status != last_status and run:
            run.raw(f"\r\x1b[2K\x1b[36m{status}\x1b[0m {job.get('current_title') or job.get('title') or ''}\r\n".encode())
            last_status = status
        if status in TERMINAL:
            break
        if run and status == "downloading":
            progress = float(job.get("progress") or 0)
            tracks = f"{job.get('completed_tracks', 0)}/{job.get('total_tracks', 0)} tracks"
            new = f"  \x1b[32m{'█' * int(progress / 5):<20}\x1b[0m {progress:5.1f}%  {tracks}  {job.get('speed') or ''}  {job.get('phase') or ''}"
            if new != line:
                run.raw(f"\r\x1b[2K{new[:118]}".encode())  # within the terminal's 110 columns: redrawn, not wrapped
                line = new
        time.sleep(poll)
    if work is not None:
        work_claimed.pop(work, None)
    if status != "completed":
        if isinstance(run, EpisodeRun):
            run.ended_attempt = job_id
        safe_job = {**job, **{key: without_approval(str(job.get(key) or ""), secret_approval_fragments)
                              for key in ("error_message", "error_details", "worker_stderr")}}
        detail = safe_job.get("error_details") or ""
        stderr = "\n".join((safe_job.get("worker_stderr") or "").strip().splitlines()[-15:])
        raise JobFailed(
            "\n".join(filter(None, [safe_job.get("error_message") or status, detail, stderr])),
            status,
            job_cause(safe_job),
            str(job.get("error_code") or ""),
        )
    if isinstance(run, EpisodeRun):
        run.ended_attempt = job_id
    files = job.get("output_files") or []
    if run and (made := codec_in(" ".join(Path(f).name for f in files))):  # the codec it came in, over the one asked
        run.card["tracks"] = [{**t, "label": with_codec(re.sub(r" (H\.26[456]|AV1|VP9|VC-1|MPEG-2)$", "", t["label"]), made)}
                              for t in run.card.get("tracks") or []]
    trace(f"Unshackle made {len(files)} file{'s' if len(files) != 1 else ''}: " + ", ".join(Path(f).name for f in files))
    return files


# Worth another try in a moment: the network or the service stumbled, nothing is wrong with the request.
TRANSIENT = re.compile(r"timed? ?out|timeout|connection (reset|refused|aborted|error)|remote end closed|temporarily|"
                       r"NETWORK_ERROR|SERVICE_UNAVAILABLE|SERVER_DRAINING|\b424\b|"
                       r"max retries|\b50[234]\b|service unavailable|bad gateway|name resolution|network is unreachable", re.IGNORECASE)
RETRY_AFTER = (30, 120)  # seconds before each retry
# The proxy refused or unreachable: a provider's region (nordvpn:fr) gives another server at each try
PROXY_DOWN = re.compile(r"INVALID_PROXY|proxy check failed|ProxyError|unable to connect to proxy|407 proxy authentication", re.IGNORECASE)
PROXY_RETRIES = 3  # tries again at once, each on the server the provider gives then; past them, its job pauses
SERVE_RETRY_AFTER = (60, 180, 600)  # serve itself too slow to answer (its disks saturated): longer, once more (#10)
UNREACHABLE = "unshackle serve is unreachable"  # Unshackle.call's words when it can't reach serve, not an answer
SIGN_IN_HINT = 120  # seconds with no track before a download says the service may wait for a sign-in
POLL_MISSES = 12  # job statuses missed in a row (5 s apart at least) before the job counts as lost
BUSY_GIVE_UP = 2 * 3600  # seconds of nothing but "busy" (429) from serve before a download is given up
# The service turned Unshackle away: cookies or credentials out of date, most of the time.
LOGIN = re.compile(r"\b40[13]\b|unauthori[sz]ed|forbidden|not logged|\blog ?in(?![a-z])|\bsign ?in(?![a-z])|cookie|expired|session|"
                   r"invalid token|access token|credential|authenticat", re.IGNORECASE)
# the files themselves refused (the login went through): the downloads leave from a country the service blocks
FILES_REFUSED = re.compile(r"download worker failed.*\b40[13]\b", re.IGNORECASE | re.DOTALL)


def login_failure(cause: str) -> bool:
    """A service-login failure, ignoring HTTP context added to an otherwise specific server reason."""
    reason = re.sub(r"^[^:\n]+: HTTP 40[13]:\s*", "", cause, flags=re.IGNORECASE)
    return bool(LOGIN.search(reason))


# Subtitles asked for (--s-lang) that the episode lacks: Unshackle stops ("fr not found in tracks", "… in subtitle
# tracks" in some builds, or "There's no ['fr'] Subtitle Track" when it has none at all) unless --best-available, which
# relaxes the quality too. Audio and video say "audio tracks" / "video tracks": never taken for subtitles.
SUBS_MISSING = re.compile(r"([\w ,'\[\]-]+?) not found in (?:subtitle )?tracks|There's no .{0,80}? Subtitle Track", re.IGNORECASE)


def base_lang(code) -> str:
    return str(code).strip(" '[]").lower().split("-")[0]


def subs_dropped(request: dict, missing: set[str] | None) -> dict | None:
    """The request without the subtitle languages the episode lacks (every one when `missing` is None): a file with
    the subtitles it has, or none, rather than no file. None when there is nothing to drop, or subtitles are
    required (--require-subs: the episode waits for them). With none left and forced subtitles asked for
    (--forced-s-lang), --best-available instead: --no-subs would drop those too, Unshackle keeps them."""
    asked = [str(x) for x in request.get("s_lang") or []]
    if not asked or request.get("require_subs") or request.get("no_subs"):
        return None
    keep = [] if missing is None else [x for x in asked if x.startswith("-") or base_lang(x) not in missing]
    if keep == asked:
        return None
    out = {k: v for k, v in request.items() if k != "s_lang"}
    if any(not x.startswith("-") for x in keep):
        out["s_lang"] = keep
    elif request.get("forced_s_lang"):
        return {**request, "best_available": True}  # ponytail: relaxes the quality too, the price of keeping them
    else:
        out["no_subs"] = True
    return out


def subs_what(fixed: dict) -> str:
    """What a download goes on with once subs_dropped changed it, for the log."""
    if fixed.get("no_subs"):
        return "without subtitles"
    if fixed.get("best_available"):
        return "with the forced subtitles only"
    return f"with subtitles in {', '.join(fixed['s_lang'])}"


class PendingSubmissionUnreachable(Exception):
    def __init__(self, batch: str) -> None:
        super().__init__(batch)
        self.batch = batch


class ResubmitAdoptedAttempt(Exception):
    pass


def reconcile_unconfirmed_pause(run: EpisodeRun, batch: str) -> str | None:
    unconfirmed = run.card.get("unconfirmed_job") or {}
    child = run.durable_child()
    if child is None or child.state not in jobs.ACTIVE_CHILD_STATES:
        raise JobFailed("Stopped before it started", "cancelled")
    attempt_id = str(unconfirmed.get("job_id") or "")
    backend_name = str(unconfirmed.get("backend") or child.attempt_backend or "")
    if attempt_id and child.attempt_job_id is None:
        updated = job_store().start_child_attempt(batch, child.id, attempt_id, backend=backend_name)
        child = next(item for item in updated.children if item.id == child.id)
    pause_job(batch, True)
    run.save()
    if not await_job_resume(run, batch):
        raise JobFailed("Stopped before it started", "cancelled")
    child = run.durable_child()
    if child is None or child.state not in jobs.ACTIVE_CHILD_STATES:
        raise JobFailed("Stopped before it started", "cancelled")
    observed = wait_for_attempt(run, batch, child, backend_name)
    if observed is None:
        raise JobFailed("Stopped before it started", "cancelled")
    updated = job_store().reconcile_child_attempt(batch, child.id, child.attempt_job_id, observed)
    current_child = next(item for item in updated.children if item.id == child.id)
    run.card.pop("unconfirmed_job", None)
    run.save()
    if current_child.state == "failed":
        if current_child.failure_scope == "shared" and updated.state in jobs.ACTIVE_JOB_STATES:
            pause_job(batch, True)
        raise JobFailed(
            "Download interrupted" if current_child.interruption_count else "Download failed",
            error_code="AUTH_FAILED" if current_child.failure and current_child.failure.code == "provider_access" else "",
        )
    if current_child.state in jobs.TERMINAL_CHILD_STATES:
        raise JobFailed("Stopped before it started", "cancelled")
    return current_child.attempt_job_id


def run_job_retrying(payload: dict, run: EpisodeRun | None = None, sleep=time.sleep, *, job_id: str | None = None) -> list[str]:
    """run_job, tried again after 30 s then 2 min when it failed on the network or a service
    hiccup (a timeout, a 502...), after 1, 3 then 10 min when serve itself did not answer; at once, without them,
    when subtitles asked for are missing. Other failures
    (not found, login, a language missing) end it."""
    # the slot held from try to try: a download serve never confirmed stopped may still run there (#118)
    while True:
        try:
            with download_slot(backend_named(run.card.get("backend")).name or "", run) if run else contextlib.nullcontext():
                return retrying(payload, run, sleep, job_id=job_id)
        except PendingSubmissionUnreachable as error:
            if run is None:
                raise
            pause_job(error.batch, True)
            run.save()
            if not await_job_resume(run, error.batch):
                raise JobFailed("Stopped before it started", "cancelled") from None
        except (JobFailed, UnshackleError) as error:
            batch = str(run.card.get("batch") or "") if isinstance(run, EpisodeRun) else ""
            child = run.durable_child() if batch and isinstance(run, EpisodeRun) else None
            if (not isinstance(run, EpisodeRun) or not batch or getattr(error, "status", "failed") == "cancelled"
                    or not run.card.get("unconfirmed_job") or child is None or child.state not in jobs.ACTIVE_CHILD_STATES):
                raise
            job_id = reconcile_unconfirmed_pause(run, batch)
            if job_id is None and not payload:
                raise ResubmitAdoptedAttempt from None


def retrying(payload: dict, run: EpisodeRun | None, sleep, *, job_id: str | None = None) -> list[str]:
    subs_tried, tries, proxy_tries = False, 0, 0
    observing = job_id is not None
    while True:
        try:
            job_id = job_id or unconfirmed_still_on(run)
            if isinstance(run, EpisodeRun) and (batch := run.card.get("batch")) and (child := run.durable_child()):
                if child.attempt_job_id and child.attempt_job_id == run.ended_attempt:
                    job_store().clear_child_attempt(batch, child.id, child.attempt_job_id)
                elif child.attempt_job_id:
                    job_id = child.attempt_job_id
                elif child.submission:
                    job_id = reconcile_pending_submission(run, batch, child, child.submission)
            return run_job(payload, run, job_id=job_id) if job_id else run_job(payload, run)
        except (JobFailed, UnshackleError) as e:
            cause = getattr(e, "cause", str(e))
            if observing or (isinstance(run, EpisodeRun) and (child := run.durable_child()) and child.interruption_count):
                raise
            job_id = None
            if NOT_LISTED.search(cause):  # serve after 6.0.0 refuses an episode not out yet: nothing came, not a failure
                if isinstance(run, EpisodeRun) and run.card.get("childId"):
                    raise
                return []
            waits = SERVE_RETRY_AFTER if UNREACHABLE in cause else RETRY_AFTER
            wait = waits[tries] if tries < len(waits) else None
            if not subs_tried and (m := SUBS_MISSING.search(f"{cause}\n{e}"[-4000:])):  # its one line, else all it said
                missing = {base_lang(x) for x in re.split(r"[,\s]+", m.group(1)) if x.strip(" '[]")} if m.group(1) else None
                if fixed := subs_dropped(payload, missing):
                    subs_tried, payload = True, fixed
                    what = subs_what(fixed)
                    trace(f"subtitles asked for are missing ({cause[:120]}): downloading again {what}")
                    if run:
                        run.say(f"\r\n\x1b[33mSubtitles asked for are missing: downloading again {what}\x1b[0m")
                    continue
            if getattr(e, "status", "failed") != "cancelled" and PROXY_DOWN.search(cause):
                if proxy_tries >= PROXY_RETRIES:
                    e.proxy_down = True  # its job pauses: the next episodes would meet the same proxy
                    raise
                proxy_tries += 1
                if run:
                    run.say(f"\r\n\x1b[33mThe proxy failed ({cause[:120]}): trying again ({proxy_tries}/{PROXY_RETRIES})\x1b[0m")
                    run.card["attempts"] = run.card.get("attempts", 1) + 1
                sleep(5)
                continue
            if wait is None or getattr(e, "status", "failed") == "cancelled" or not TRANSIENT.search(cause):
                raise
            if run:
                run.say(f"\r\n\x1b[33mTemporary failure ({cause[:120]}): trying again in {wait} s\x1b[0m")
                run.card["attempts"] = run.card.get("attempts", 1) + 1
            tries += 1
            sleep(wait)


PART = re.compile(r"\.Part\.(\d+)", re.IGNORECASE)
VIDEO = (".mkv", ".mp4")
MKV_READ_TIMEOUT = 120  # mkvmerge -J and mkvpropedit read or edit a header only: longer is a stalled share
MKV_WRITE_TIMEOUT = 3600  # a join or an audio merge copies the whole episode


def mkv_run(cmd: list[str], timeout: int, **kwargs) -> subprocess.CompletedProcess:
    """mkvmerge or mkvpropedit with a time limit: one stuck on a stalled share fails its step, instead of holding
    the sync (and every later one, told "already running") for good."""
    try:
        return subprocess.run(cmd, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{cmd[0]} did not finish within {human_time(timeout)}: is the downloads folder reachable?") from None


# a file that is gone, or a link where a folder was: nothing to delete, and nothing deleted through it
REFUSED = {errno.ENOENT, errno.ELOOP, errno.ENOTDIR}
# folder handles that refuse a link (not on Windows): no gap between looking at a folder and deleting in it
NO_FOLLOW_FDS = hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY") and {os.open, os.unlink} <= os.supports_dir_fd


def unlink_inside(folder: Path, files: list[Path]) -> list[Path]:
    """Delete these files under folder, never through a link: another writer of the shared downloads folder may swap
    the folder, or one inside it, for a link at any moment, so each step is opened refusing one (no check, then use).
    A link among the files is removed itself, never what it points to. Returns the files left for another reason
    (no file handle free, no permission), for the caller to say."""
    if not NO_FOLLOW_FDS:
        return unlink_checked(folder, files)
    nofollow = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        root = os.open(folder, nofollow)
    except OSError as e:
        return [] if e.errno in REFUSED else list(files)
    left = []
    try:
        for f in files:
            try:
                *dirs, name = f.relative_to(folder).parts
            except ValueError:
                continue
            fd = None
            try:
                fd = os.dup(root)
                for part in dirs:
                    inner = os.open(part, nofollow, dir_fd=fd)
                    os.close(fd)
                    fd = inner
                os.unlink(name, dir_fd=fd)
            except OSError as e:
                if e.errno not in REFUSED:
                    left.append(f)
            finally:
                if fd is not None:
                    os.close(fd)
    finally:
        os.close(root)
    return left


def unlink_checked(folder: Path, files: list[Path]) -> list[Path]:
    """unlink_inside where there are no folder handles (Windows): looked at, then deleted. A link there needs an
    administrator or developer mode, so the gap between the two is all that is left."""
    if folder.is_symlink():
        return []
    real, left = folder.resolve(), []
    for f in files:
        try:  # a link itself is removed, never resolved (one to itself raises before Python 3.13)
            if f.is_symlink() or f.resolve().is_relative_to(real):
                f.unlink(missing_ok=True)
        except OSError as e:
            if e.errno not in REFUSED:
                left.append(f)
    return left


def videos_in(folder: Path) -> list[Path]:
    return [f for f in folder.rglob("*") if f.suffix.lower() in VIDEO]
# In a file name, Unshackle writes a part .Part.N: a bare number after the episode is its resolution
# (S17E03.1080p) or the start of its title (S02E01.1000.Days), never a part.
SXXEYY = re.compile(r"S\d{2,}E\d{2,}(?:\.Part\.\d+)?", re.IGNORECASE)
# In an MKV title (Show S29E05.1 All Stars), it writes a part .N, and spaces around the rest.
TITLE_SXXEYY = re.compile(r"S\d{2,}E\d{2,}(?:\.\d+)?", re.IGNORECASE)


def parse_time(value: str) -> datetime:
    at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)  # a date written by hand, without a zone: UTC


def wanted_automatically(show: dict, ep: dict, now: datetime) -> bool:
    """New episodes only: aired since the series got its service, not too long ago, and
    past the series' release time when it has one (the service publishes it then, not at airing)."""
    since, aired = show.get("since"), ep.get("airDateUtc")
    if not since or not aired:
        return False  # no start date: nothing is safe to take without being asked
    slot = release_slot(show, ep)
    if slot and now < slot:
        return False
    aired = parse_time(aired)
    if not slot and aired > now:  # not aired yet, and no release before: Sonarr's wanted list alone kept these out
        return False
    try:
        started = parse_time(str(since))
    except ValueError:  # a start date nobody can read: as none, so one series never stops the others
        return False
    return aired >= started and now - aired <= timedelta(days=AUTO_DAYS)


BROADCAST_DAYS_MAX = 3 * 366  # how far a series' own schedule is followed: its episodes then go undated


def broadcast_dates(show: dict, episodes: list[dict]) -> dict[int, datetime]:
    """When each episode airs by the series' own schedule (Cat's Eyes: from S01E01 on Tuesday 30 September at
    20:39, weekly, one an evening but two on 7 October): episode id -> local time. The episodes before its
    first one keep Sonarr's dates; the schedule goes on for every one after, whatever Sonarr says."""
    plan = show.get("broadcast") or {}
    if not plan.get("start") or not plan.get("time"):
        return {}
    first = re.fullmatch(r"S(\d+)E(\d+)", str(plan.get("from") or "S01E01").upper())
    start = tuple(map(int, first.groups())) if first else (1, 1)
    dated = sorted((e for e in episodes if e.get("seasonNumber", 0) > 0 and (e["seasonNumber"], e["episodeNumber"]) >= start),
                   key=lambda e: (e["seasonNumber"], e["episodeNumber"]))
    hour, minute = map(int, str(plan["time"]).split(":"))
    evenings, days = {str(k): v for k, v in (plan.get("evenings") or {}).items()}, set(plan.get("days") or [])  # a date typed unquoted: a date key
    first_day = day = datetime.fromisoformat(str(plan["start"])).date()
    gap = int(plan.get("gap") or 0)
    out = {}
    for _ in range(BROADCAST_DAYS_MAX):
        if not dated:
            break
        regular = plan.get("every") == "daily" or day.weekday() in days or day == first_day  # its first evening, whatever the day
        count = int(evenings.get(day.isoformat(), plan.get("per_evening") or 1 if regular else 0))
        at = datetime.combine(day, datetime.min.time(), LOCAL).replace(hour=hour, minute=minute)
        for rank, ep in enumerate(dated[:count]):  # one after the other with a gap, else all at its time
            out[ep["id"]] = at + timedelta(minutes=gap * rank)
        dated = dated[count:]
        day += timedelta(days=1)
    return out


_broadcast_episodes: dict[tuple, tuple[float, list]] = {}  # (Sonarr, series id): (fetched, its episodes)
BROADCAST_KEEP = 300  # seconds: the release watch asks every 30 s, the Schedule per chunk


def broadcast_plans(config: dict, fresh: bool = False) -> list[tuple[dict, list[dict], dict[int, datetime]]]:
    """Each series with its own schedule: Sonarr's series, its episodes, and the dates the schedule gives them.
    The episodes are kept 5 minutes; fresh (the sync, which goes by their files) asks Sonarr again."""
    shows = {tvdb: s for tvdb, s in (config.get("series") or {}).items() if s.get("service") and s.get("broadcast")}
    if not shows:
        return []
    plans = []
    for tvdb, serie in sonarr_series(set(shows)).items():
        if tvdb in shows:
            episodes = series_episodes(serie["id"], fresh)
            plans.append((serie, episodes, broadcast_dates(shows[tvdb], episodes)))
    return plans


def series_episodes(series_id: int, fresh: bool = False) -> list[dict]:
    """A Sonarr series' episodes, kept 5 minutes (fresh: asked again)."""
    key = ((instance() or {}).get("name", ""), series_id)
    fetched, episodes = _broadcast_episodes.get(key, (0.0, []))
    if fresh or not fetched or time.monotonic() - fetched > BROADCAST_KEEP:
        episodes = sonarr_get("episode", seriesId=series_id)
        _broadcast_episodes[key] = (time.monotonic(), episodes)
    return episodes


_sonarr_series_lock = threading.RLock()
_sonarr_series_generation = 0
_series_by_tvdb: dict[str, tuple[float, dict]] = {}  # by Sonarr ("" the main one): (fetched, series by TVDB id)
_series_connection: dict[str, tuple] = {}  # the address and key each other Sonarr's library came from


def sonarr_series(wanted: set, keep: float = 3600) -> dict[int, dict]:
    """Sonarr's series by TVDB id, kept an hour (or `keep` seconds): the whole library is one big answer, asked again
    sooner only for a series it did not have (added since), at most once a minute."""
    key = (instance() or {}).get("name", "")  # each Sonarr its own library: ids differ between them
    while True:
        with _sonarr_series_lock:
            generation = _sonarr_series_generation
            connection = (sonarr_url(), sonarr_headers())
            fetched, known = _series_by_tvdb.get(key, (0.0, {}))
            if key and _series_connection.get(key) != connection:  # another Sonarr edited since: its old ids are not these
                fetched = 0.0
        age = time.monotonic() - fetched
        if fetched and age <= keep and (age <= 60 or wanted <= set(known)):
            return known
        known = {s["tvdbId"]: s for s in sonarr_get("series", connection=connection) if s.get("tvdbId")}
        with _sonarr_series_lock:
            if (sonarr_url(), sonarr_headers()) != connection:
                continue  # the connection changed while asking: the new Sonarr's ids, never the old one's
            if generation == _sonarr_series_generation:
                _series_by_tvdb[key] = (time.monotonic(), known)
                _series_connection[key] = connection
        return known


def broadcast_dated(plans: list) -> set[int]:
    """The episodes a series' own schedule dates: Sonarr's dates for them are set aside. The ones
    before its first episode keep Sonarr's."""
    return {episode_id for _, _, dates in plans for episode_id in dates}


def broadcast_episodes(config: dict, start: datetime, end: datetime, plans: list | None = None) -> list[dict]:
    """The episodes a series' own schedule has air between start and end (whatever Sonarr's dates), with
    that date, shaped like Sonarr's calendar records: what the calendar and the sync ask Sonarr for otherwise."""
    out = []
    for serie, episodes, dates in broadcast_plans(config) if plans is None else plans:
        for ep in episodes:
            at = dates.get(ep["id"])
            if at and start <= at < end:
                out.append({**ep, "series": serie, "airDateUtc": at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                            "airDate": at.date().isoformat()})
    return out


EARLY_DAYS_MAX = 14  # a service may put an episode out up to two weeks before the channel Sonarr follows airs it


def release_day(show: dict) -> int:
    """The day the service publishes, from the day it airs: 0 that day, 1 the day after, -N N days before."""
    return max(-EARLY_DAYS_MAX, min(1, int(show.get("release_day") or 0)))


def release_time(show: dict) -> str:
    """The series' release time: the one set, else its broadcast's time (it airs then: the service has it then)."""
    return str(show.get("release_time") or (show.get("broadcast") or {}).get("time") or "")


def release_slot(show: dict, ep: dict) -> datetime | None:
    """When the service publishes this episode: the series' release time on the day it airs, in
    local time (a 00:01 release of a Monday 21:00 episode is Monday 00:01), the day after with
    `release_day` 1, or N days before with -N (a platform ahead of the channel Sonarr follows).
    Days before without a release time count from midnight: the regular syncs take it from then."""
    day = release_day(show)
    if not ep.get("airDateUtc") or not (release_time(show) or day < 0):
        return None
    hour, minute = map(int, (release_time(show) or "00:00").split(":"))
    aired = parse_time(ep["airDateUtc"]).astimezone(LOCAL).date() + timedelta(days=day)
    slot = datetime.combine(aired, datetime.min.time(), LOCAL).replace(hour=hour, minute=minute)
    gap = int(show.get("release_gap") or (show.get("broadcast") or {}).get("gap") or 0)  # its own, else its broadcast's
    return slot + timedelta(minutes=gap * evening_rank(show, ep)) if gap else slot


def evening_rank(show: dict, ep: dict) -> int:
    """How many episodes of its series air the same evening before it (by the series' own schedule, else Sonarr's
    dates): with `release_gap`, a service that puts each one out after its airing gets them that far apart."""
    if not ep.get("seriesId"):
        return 0
    episodes = series_episodes(ep["seriesId"])
    planned = broadcast_dates(show, episodes)
    evening = lambda e: (at := planned.get(e["id"]) or (e.get("airDateUtc") and parse_time(e["airDateUtc"]))) and at.astimezone(LOCAL).date()
    mine, number = evening(ep), (ep.get("seasonNumber", 0), ep.get("episodeNumber", 0))
    return sum(1 for e in episodes if e.get("seasonNumber", 0) > 0 and (e["seasonNumber"], e["episodeNumber"]) < number and evening(e) == mine)


def early_episodes(config: dict, now: datetime) -> list[dict]:
    """Episodes a service puts out before they air (release_day -N), once their release time has
    come: Sonarr's wanted list only holds aired ones. Shaped like its records."""
    ahead = max((-release_day(s) for s in (config.get("series") or {}).values() if s.get("service")), default=0)
    if ahead <= 0:
        return []
    episodes = sonarr_get("calendar", start=(now - timedelta(days=1)).isoformat(),
                          end=(now + timedelta(days=ahead + 1)).isoformat(), includeSubresources="series")
    early = []
    for ep in episodes:
        show = (config.get("series") or {}).get(ep["series"]["tvdbId"]) or {}
        slot = show.get("service") and release_day(show) < 0 and release_slot(show, ep)
        if slot and slot <= now < parse_time(ep["airDateUtc"]) and not ep.get("hasFile") and ep.get("monitored", True):
            early.append(ep)
    return early


busy_episodes: set[str] = set()
busy_lock = threading.Condition()


@contextlib.contextmanager
def episode_lock(out: Path, *, wait_until: Callable[[], bool] | None = None):
    """One download per episode at a time, whoever starts it: the sync, a burst, a click."""
    with busy_lock:
        while out.name in busy_episodes and wait_until is not None and wait_until():
            busy_lock.wait(1)
        mine = out.name not in busy_episodes and (wait_until is None or wait_until())
        if mine:
            busy_episodes.add(out.name)
    try:
        yield mine
    finally:
        if mine:
            with busy_lock:
                busy_episodes.discard(out.name)
                busy_lock.notify_all()


# The series listed on its service, as the page's own lookup reads it (web.py sets it): {"available": Sonarr episode
# id -> {"service": its number there, "match": "title" or "absolute" when not by its number}, "listed": the numbers
# it lists}. Asked before a download and kept a while: the bursts at a release time try every 30 s, and the other
# episodes of a job ask the same.
find_by_title = None
TITLE_KEEP = 15 * 60  # ponytail: one listing per series every 15 min; a fresher one only from the page
title_matches: dict[int, tuple[float, dict | None]] = {}


def service_listing(show: dict, ep: dict, run) -> dict | None:
    """The series' listing on its service, kept TITLE_KEEP; None when it can't be had (no hook, an error)."""
    # kept for the series as it is set up now: a numbering, a URL or a service changed since is listed afresh
    tvdb = ((instance() or {}).get("name", ""), ep["series"]["tvdbId"], show.get("service"), str(show.get("title")),  # per Sonarr: its own ids
            json.dumps({k: show.get(k) for k in NUMBERING}, sort_keys=True, default=str))
    when, found = title_matches.get(tvdb, (None, None))
    if when is None or time.monotonic() - when > TITLE_KEEP:
        if find_by_title is None:
            return None
        try:
            found = find_by_title(show, ep)
        except Exception as e:  # a listing that fails changes nothing: the episode is asked for by its number
            run.say(f"Could not list {show['service']}'s episodes: {e}")
            found = None
        title_matches[tvdb] = (time.monotonic(), found)
    return found


def by_title(show: dict, ep: dict, asked: str, run) -> dict | None:
    """Where the service has an episode under another number than asked, found by its title or its absolute
    number: {"service": its number there, "match": "title" or "absolute"}."""
    other = ((service_listing(show, ep, run) or {}).get("available") or {}).get(ep["id"])
    return other if other and other.get("match") in ("title", "absolute") and other["service"] != asked else None


def wrong_number(show: dict, ep: dict, asked: str, run) -> dict | None:
    """Before the download: the number asked is another episode's, by that one's title (a same-named series
    elsewhere, seasons numbered apart). Then {"service": where this one's own title puts it} or {} when
    nowhere. None when nothing says so: a title that merely differs (a translation TMDB lacks on release day)
    never stops a download."""
    found = service_listing(show, ep, run)
    if not found:
        return None
    hit = (found.get("available") or {}).get(ep["id"])
    if asked not in found.get("listed", ()):
        # Not listed under its number: its title may list it under another (a Sonarr special the service numbers
        # in a season of its own, 24 Hours in Police Custody's S00E45 as C4's S04E21); else not out yet or a stale
        # list, and asked as before. By title only when it is the episode's very title once plain ("One Punch",
        # "The Ambush (2)" = "The Ambush - Part 2"), not merely close: a new episode not listed yet on its release
        # day must not be asked as an older one with a like title (by mj23au, #12)
        sure = hit and (hit.get("match") == "absolute" or (hit.get("match") == "title" and hit.get("same")))
        return {"service": hit["service"], "match": hit["match"], "unlisted": True} if sure and hit["service"] != asked else None
    if hit and hit.get("match") in ("title", "absolute") and hit["service"] != asked:
        return {"service": hit["service"], "match": hit["match"]}  # its own title puts it elsewhere
    if not hit and asked.split(".")[0] in found.get("titled", ()):
        return {}  # its number is another episode's, by that one's title
    return None


FALLBACK_NUMBERING = ("season_map", "season_offset", "season_offset_from", "episode_offset", "episode_map")


def fallback_show(show: dict) -> dict | None:
    """The series as its fallback service has it ({service, title, service_options} and its own numbering), the
    rest (file names, parts, languages, ladder) its own; None when it has none."""
    alt = show.get("fallback") or {}
    if not alt.get("service") or not alt.get("title"):
        return None
    own = {k: v for k, v in show.items() if k not in ("service", "title", "service_options", "fallback", *FALLBACK_NUMBERING)}
    return {**own, "service": alt["service"], "title": alt["title"], "service_options": alt.get("service_options") or {},
            **{k: alt[k] for k in FALLBACK_NUMBERING if alt.get(k)}}


def stacked(show: dict, config: dict) -> tuple[dict, dict]:
    """The options for this series: the defaults, then the service's, then the series' own;
    each level overrides the one before for the same flag."""
    service = (config.get("service_defaults") or {}).get(show["service"]) or {}
    dl = {**(config.get("defaults") or {}), **(service.get("options") or {}), **(show.get("options") or {})}
    own = {**(service.get("service_options") or {}), **(show.get("service_options") or {})}
    return dl, own


def to_args(opts: dict) -> list[str]:
    args = []
    for flag, value in opts.items():
        if value is True:
            args.append(flag)
        elif value not in (None, False, ""):
            args += [flag, options.HIDDEN.sub("//***@", str(value))]  # shown and copied: no proxy password
    return args


def unshackle_command(show: dict, config: dict, service_sxxeyy: str, out: Path) -> list[str]:
    """The `unshackle dl` command line the download amounts to, as the Schedule shows it."""
    dl, own = stacked(show, config)
    where = seen_by("unshackle_downloads", out, backend_for(show["service"], config).settings)
    return ["unshackle", "dl", "-o", where, "-w", service_sxxeyy,
            *to_args(dl), show["service"], *to_args(own), str(show["title"])]


def service_entry(tag: str, config: dict | None = None, backend: Unshackle | None = None) -> dict:
    return next((s for s in (backend or backend_for(tag, config)).services() if s["tag"] == tag), {})


def no_cdm(tag: str, config: dict | None = None, backend: Unshackle | None = None) -> str:
    """Why a service cannot be downloaded for want of a CDM: unshackle.yaml gives it no device and has no
    default one, so Unshackle would fail on its first license. Empty when a device decrypts it, when it is
    set to none for the service (no DRM), or when it can't be told (Unshackle unreachable, no cdm: section read)."""
    try:
        mapping = (backend or backend_for(tag, config)).cdm_config()
    except UnshackleError:
        return ""
    if not mapping:
        return ""

    def lookup(name: str) -> object:
        if name in mapping:
            return mapping[name]
        return next((value for key, value in mapping.items() if isinstance(key, str) and key.lower() == name.lower()), None)

    default_entry = lookup("default")
    service_entry = lookup(tag)
    if service_entry == NO_CDM:
        return ""
    entry = service_entry or default_entry

    drm_systems = {"widevine", "playready"}

    def is_quality_key(key: object) -> bool:
        return isinstance(key, str) and bool(re.fullmatch(r"(?:>=|<=|>|<)?\d+", key))

    def resolves_after_quality(candidate: object, *, allow_default: bool = True) -> bool:
        if isinstance(candidate, str):
            return candidate.strip() not in ("", NO_CDM)
        if isinstance(candidate, dict) and candidate:
            slots = {key.lower(): value for key, value in candidate.items() if isinstance(key, str)}
            if drm_systems & slots.keys():
                first = next(key for key in slots if key in drm_systems)
                selected = slots[first] or slots.get("playready")
                return isinstance(selected, str) and selected.strip() not in ("", NO_CDM)
            if any(resolves_after_quality(value, allow_default=False) for value in candidate.values()):
                return True
            return (allow_default and not candidate.get("default")
                    and isinstance(default_entry, str) and default_entry.strip() not in ("", NO_CDM))
        return False

    # A matching quality rule can supply a device before Unshackle looks at the outer DRM slots.
    if isinstance(entry, dict) and any(is_quality_key(key) and value and resolves_after_quality(value)
                                       for key, value in entry.items()):
        return ""
    if resolves_after_quality(entry):
        return ""
    return (f"No CDM for {tag}: unshackle.yaml sets no device for it and no default device. "
            "Pick one in Settings › Services & Devices › Devices (CDM), or No CDM if it has no DRM")


def release_group_of(show: dict, config: dict) -> tuple[str, str]:
    """The release group the series' downloads carry, and where it is set: the Group Tag of its download options
    (series, then service, then every series), else the tag under dl: in its Unshackle's unshackle.yaml. ("", "") when
    none is set or its Unshackle can't be asked. serve's /api/config does not report unshackle.yaml's own tag: (nor its
    tag_rules), so a group set only there is not seen: set it in Download options."""
    dl = stacked(show, config)[0]
    if tag := str(dl.get("--tag") or dl.get("tag") or "").strip():  # saved by its flag, as the page adds it
        return tag, "Download options"
    try:
        backend = backend_for(show["service"], config)
        tag = str(options.from_dl_config(backend.dl_config(), show["service"]).get("tag") or "").strip()
    except (UnshackleError, requests.RequestException, ValueError):
        return "", ""
    if tag:
        return tag, f"{backend.name or 'Unshackle'}'s unshackle.yaml (dl:)"
    # its own tag: (serve's /api/config leaves it out): read from the file, when this is the Unshackle whose folder is here
    if backend is UNSHACKLE and (folder := str(SETTINGS.get("unshackle_config_dir") or "")):
        try:
            own = yaml.safe_load((Path(folder) / "unshackle.yaml").read_text(encoding="utf8")) or {}
        except (OSError, yaml.YAMLError):
            own = {}
        if isinstance(own, dict) and (tag := str(own.get("tag") or "").strip()):
            return tag, "unshackle.yaml (tag:)"
    return "", ""


# ---- A series of separate programmes (documentaries, specials): each Sonarr episode is its own title on the service ----
PROGRAMMES_FILE = DATA / "programmes.json"  # "<sonarr>:<episode id>" -> the programme matched to it, kept
TITLE_PART = re.compile(r"\bpart\s+(\d+)\b", re.IGNORECASE)
GENERIC_NAME = re.compile(r"(episode|ep\.?|part)\s*\d+", re.IGNORECASE)


class Unmatched(Exception):
    """No programme on the service could be told to be this episode: not downloaded, tried again at each sync."""


def title_key(text: str) -> str:
    """A title as titles are compared: accents, quotes, case, punctuation and a leading "The" set aside."""
    t = re.sub(r"['\u2018\u2019\u02bc`]", "", str(text or ""))  # Britain's and Britain’s alike
    t = unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode().lower()
    t = re.sub(r"[^a-z0-9]+", " ", t).strip()
    return re.sub(r"^the ", "", t)


def serve_params(show: dict, config: dict, backend: Unshackle | None = None) -> dict:
    """A search's or listing's options: the series' profile, proxy and service options, as a download has them."""
    dl, own = stacked(show, config)
    params = {k: v for k, v in options.to_params(dl, options.dl_specs()).items() if k in ("profile", "proxy", "no_proxy", "remote", "server")}
    if service := options.to_params(own, options.service_specs(service_entry(show["service"], config, backend))):
        params["service_params"] = service
    return params


PROGRAMME_RETRY = 86400  # seconds before the automatic sync looks again for an episode no programme matched


def programme_for(show: dict, ep: dict, config: dict, manual: bool = False) -> dict:
    """The programme on the series' service that is this episode: {"title": its id or URL, "code": what to ask for,
    "name", "how"}. Its URL pasted on the series (programme_map) first; else a search by the episode's title,
    taken only when one result has that very title, or one has it before a subtitle ("My Mom Jayne: A Film by...")
    and the year agrees. A match is kept; Unmatched when none is sure."""
    sxxeyy = f"S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}"
    key = f"{(instance() or {}).get('name', '')}:{show['service']}:{ep['id']}"
    pasted = (show.get("programme_map") or {}).get(sxxeyy)
    known = read_json(PROGRAMMES_FILE, {})
    if not pasted and (kept := known.get(key)):
        return kept
    missed = known.get(f"miss:{key}") or {}
    if not pasted and not manual and time.time() - float(missed.get("at") or 0) < PROGRAMME_RETRY:
        raise Unmatched(missed.get("why") or "Not found on the service")  # searched less than a day ago: not again yet
    try:
        return find_programme(show, ep, config, key, sxxeyy, pasted, backend_for(show["service"], config), serve_params(show, config))
    except Unmatched as e:
        if not pasted:
            with jobs_lock:
                known = read_json(PROGRAMMES_FILE, {})
                # a miss still wanted is looked for again daily, which renews it: one a week old is no longer wanted
                known = {k: v for k, v in known.items() if not k.startswith("miss:") or time.time() - v.get("at", 0) < 7 * 86400}
                known[f"miss:{key}"] = {"at": time.time(), "why": str(e)}
                write_atomic(PROGRAMMES_FILE, json.dumps(known))
        raise


BRAND_LOOKS = 3  # search results looked inside when none has the episode's title: each is one listing on the service


def episode_in_brands(show: dict, want: str, results: list[dict], backend, params: dict) -> tuple[dict, dict] | None:
    """(result, title) for the one episode with the very title inside the first results' own listings: the search
    answers a brand, not its episodes (iPlayer: "Fallen Women" finds the brand "Stacey Dooley", whose listing has it
    as S01E27). None when no listing has it; Unmatched when two do (by mj23au)."""
    hits = []
    for r in results[:BRAND_LOOKS]:
        if not (rid := r.get("id") or r.get("url")):
            continue
        try:
            titles = backend.call("POST", "/api/list-titles", json={**params, "service": show["service"], "title_id": str(rid)})["titles"]
        except UnshackleError:
            continue  # one result the service can't list: the others still count
        hits += [(r, t) for t in titles if t.get("type") == "episode" and title_key(t.get("name")) == want]
    if len(hits) > 1:
        raise Unmatched(f"{len(hits)} episodes on {show['service']} are titled alike in its series: paste its URL on the series")
    return hits[0] if hits else None


def find_programme(show: dict, ep: dict, config: dict, key: str, sxxeyy: str, pasted: str | None, backend, params: dict) -> dict:
    """programme_for's search: the pasted URL, else the service's search by the episode's title."""
    # Sonarr's own airDate first; else the UTC instant in local time (just after midnight on 1 January is still the old year in UTC)
    aired_utc = ep.get("airDateUtc")
    year = str(ep.get("airDate") or "")[:4] or (str(parse_time(aired_utc).astimezone(LOCAL).year) if aired_utc else "")
    want = title_key(ep.get("title"))
    chosen = None  # the episode itself, when it was found inside its series' listing
    if pasted:
        found, how = {"id": pasted, "title": ep.get("title")}, "pasted"
    else:
        if not want:
            raise Unmatched(f"{sxxeyy} has no title in Sonarr to look for on {show['service']}")
        results = backend.call("POST", "/api/search", json={**params, "service": show["service"], "query": ep["title"]}).get("results") or []
        exact = [r for r in results if title_key(r.get("title")) == want]
        longer = [r for r in results if title_key(r.get("title")).startswith(want + " ") and ":" in str(r.get("title"))]
        if len(exact) == 1:
            found, how = exact[0], "title"
        elif not exact and len(longer) == 1:
            found, how = longer[0], "title and subtitle"
        elif not exact and not longer and (inside := episode_in_brands(show, want, results, backend, params)):
            (found, chosen), how = inside, "title, in its series"
        else:
            several = len(exact) or len(longer)
            raise Unmatched(f"{several} programmes on {show['service']} are titled {ep['title']!r}: paste its URL on the series" if several > 1
                            else f"No programme on {show['service']} is titled {ep['title']!r} yet")
    titles = [chosen] if chosen else backend.call("POST", "/api/list-titles", json={**params, "service": show["service"], "title_id": str(found.get("id") or found.get("url"))})["titles"]
    part = TITLE_PART.search(str(ep.get("title") or ""))
    if len(titles) == 1:
        title = titles[0]
    elif part and len(titles) >= int(part.group(1)) >= 1:
        title = titles[int(part.group(1)) - 1]  # a two-part documentary: Part 2 is its second
    else:
        raise Unmatched(f"{found.get('title')} on {show['service']} has {len(titles)} titles: which is {sxxeyy}? Paste its URL on the series")
    if how == "title and subtitle" and year and title.get("year") and str(title["year"]) != year:
        raise Unmatched(f"{found.get('title')} on {show['service']} is from {title['year']}, {sxxeyy} aired in {year}")
    # The very title, but another programme by its year (a remake, an older film of the same name): a year apart is
    # still this one (made one year, aired the next); none given, nothing to go by (by mj23au, #17)
    if how == "title" and year and str(title.get("year") or "").isdigit() and abs(int(title["year"]) - int(year)) > 1:
        raise Unmatched(f"{found.get('title')} on {show['service']} is from {title['year']}, {sxxeyy} aired in {year}: "
                        "another programme of that title? Paste its URL on the series")
    code = f"S{int(title.get('season') or 0):02}E{int(title.get('number') or 0):02}" if title.get("type") == "episode" else sxxeyy
    name = str(title.get("name") or "")
    if not name or GENERIC_NAME.fullmatch(name):  # "Episode 01": the listing's placeholder, the programme's own title says more
        name = str(found.get("title") or name)
    match = {"title": str(found.get("id") or found.get("url")), "code": code, "name": name, "how": how}
    if not pasted:
        with jobs_lock:
            kept = read_json(PROGRAMMES_FILE, {})
            kept[key] = match
            kept.pop(f"miss:{key}", None)
            write_atomic(PROGRAMMES_FILE, json.dumps(kept))
    return match


def download_request(
    show: dict,
    config: dict,
    service_sxxeyy: str,
    out: Path,
    backend: Unshackle | None = None,
) -> dict:
    """The same download, as unshackle serve's /api/download takes it."""
    dl, own = stacked(show, config)
    backend = backend or backend_for(show["service"], config)
    # A device named for the run needs no service-to-device mapping.
    if not dl.get("--cdm") and (why := no_cdm(show["service"], config, backend)):
        raise ValueError(why)
    service = options.to_params(own, options.service_specs(service_entry(show["service"], config, backend)))
    request = {**options.from_dl_config(backend.dl_config(), show["service"]), **options.to_params(dl, options.dl_specs())}
    if asked := show.get("asked_audio"):  # this download's own language first, the series' own after it as fallbacks
        request["a_lang"] = list(dict.fromkeys([asked, *(request.get("a_lang") or request.get("lang") or [])]))
    return {
        # unshackle.yaml's dl: section first, as on the command line: serve does not apply it
        **request,
        # the service's own options apart: flat, NF's --profile PRK_DO would be dl's --profile (an account)
        **({"service_params": service} if service else {}),
        "service": show["service"],
        "title_id": str(show["title"]),
        "wanted": [service_sxxeyy],
        "output_dir": seen_by("unshackle_downloads", out, backend.settings),
    }


def setup_of(request: dict, backend: Unshackle | None = None) -> dict:
    """What Activity shows of a download before serve says more: where it runs, the proxy asked, the same as a command."""
    backend = backend or UNSHACKLE
    if request.get("remote"):
        via = f"remote server {request['server']}" if request.get("server") else "remote server"
    elif backend.mode == "remote":
        host = urlparse(str(backend.settings.get("unshackle_url") or "")).hostname or "elsewhere"
        via = f"{backend.name} ({host})" if backend.name else host
    else:
        via = "this computer"
    proxy = "none" if request.get("no_proxy") else options.HIDDEN.sub("//***@", str(request.get("proxy") or "")) or None
    return {"via": via, "proxy": proxy, "command": options.command_line(request)}


def episode_folder(ep: dict) -> Path:
    """Where the episode downloads; its presence means it waits for Sonarr's import. For another Sonarr, its name
    is in it: the same episode for two of them is two downloads."""
    inst = instance()
    return DOWNLOADS / f"unshackle-{inst['name'] + '-' if inst else ''}{ep['series']['tvdbId']}-S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}"


def season_page(show: dict, season: int) -> dict:
    """The series as one Sonarr season downloads: from that season's own page when it has one (`season_pages`: SBS
    lists Has Fallen's S01 as the show "Paris Has Fallen" and S02 as "Apollo Has Fallen"), asked as that page's season
    (1 unless set); else the series as set. The series' own numbering (season and episode offsets) and fallback are the
    main page's and stay with it (by mj23au). A page on another service (its `service`) is asked of that service,
    without the series' own options for its service."""
    pages = show.get("season_pages") or {}
    page = pages.get(season) or pages.get(str(season))
    if not page or not page.get("url"):
        return show
    own = {k: v for k, v in show.items() if k not in ("season_map", "season_offset", "season_offset_from", "episode_offset", "fallback")}
    if page.get("service") and page["service"] != show.get("service"):
        own = {k: v for k, v in own.items() if k != "service_options"} | {"service": page["service"]}
    return {**own, "title": page["url"], "season_map": {season: int(page.get("season") or 1)}, "page_of": season}


def service_episode(show: dict, season: int, number: int) -> str | None:
    """How the service numbers Sonarr's episode, None when the offset leaves no episode."""
    mapped = (show.get("episode_map") or {}).get(f"S{season:02}E{number:02}")
    if mapped:
        return mapped
    number += int(show.get("episode_offset") or 0)
    season_map = show.get("season_map") or {}
    if season in season_map:
        season = season_map[season]
    elif season >= int(show.get("season_offset_from") or 1):  # Futurama on Disney+: Sonarr's S08 on is S11 on
        season += int(show.get("season_offset") or 0)
    return f"S{season:02}E{number:02}" if number >= 1 else None  # E00 would be a special, or nothing


def parts_in(out: Path) -> int:
    """How many parts of the episode landed: its Part.N files, or 1 for a whole file."""
    return len({int(m.group(1)) for f in out.rglob("*.mkv") if (m := PART.search(f.name))}) or 1


def same_video(files: list[Path], warnings: str) -> bool:
    """mkvmerge's only doubt is the codec's private data, and the parts' video is the same all the same: codec,
    size, frame rate, and the H.264 header's profile and level. Only the SPS's optional part (VUI: colour, timing)
    differs then (Koh-Lanta on TF1+): the joined file plays through."""
    doubts = [w for w in warnings.split("Warning:") if "append" in w.lower()]
    if not doubts or not all("codec's private data does not match. Both have the same length" in w for w in doubts):
        return False
    def video(f: Path) -> tuple:
        p = next((t for t in mkv_tracks(f) if t.get("type") == "video"), {}).get("properties") or {}
        data = p.get("codec_private_data") or ""
        return (p.get("codec_id"), p.get("pixel_dimensions"), p.get("default_duration"), len(data), data[:8])
    first, *rest = map(video, files)
    return bool(first[0]) and all(v == first for v in rest)


def finalize(out: Path, sxxeyy: str, name: str, join_parts: bool = True, episode_name: str = "joined",
             on_step=lambda step, parts: None, programme: bool = False) -> int:
    """Join split parts into one file, then name it and title it after Sonarr's series.

    `name` replaces whatever the service calls the show ("Koh-Lanta : All stars") and
    `sxxeyy` its numbering, both in the file name and in the MKV's title. `episode_name`
    says when to drop the episode's name: "keep", "always", or once parts were "joined"
    (each part has its own name then, and none names the whole episode). A `programme` (a series of separate
    programmes) may come named as a film, with no episode in its name: the series and `sxxeyy` go in front of it.
    """
    # The downloads folder is shared (Sonarr, a NAS): a link planted there must not make mkvmerge or a
    # rename write through it, outside the folder
    if out.is_symlink() or any(f.is_symlink() for f in out.rglob("*")):
        raise RuntimeError(f"{out.name} contains a symbolic link: nothing was joined or renamed. Check the folder")
    parts = sorted((int(m.group(1)), f) for f in out.rglob("*.mkv") if (m := PART.search(f.name)))
    if len(parts) > 1 and not join_parts:
        raise RuntimeError(
            f"The service split this episode into {len(parts)} parts and joining is off for this series. "
            "Map each part to its episode (e.g. S01E02=S01E01.2) or turn joining on."
        )
    trace(f"{len(parts)} parts to join" if len(parts) > 1 else "one file, nothing to join")
    if len(parts) > 1:
        on_step("joining", len(parts))
        first = parts[0][1]
        joined = first.with_name(PART.sub("", first.name, count=1))
        if joined.exists() or joined.is_symlink():
            raise RuntimeError(f"{joined.name} already exists: the parts are kept and nothing is joined")
        cmd = ["mkvmerge", "-q", "-o", str(joined), str(first)]
        for _, f in parts[1:]:
            cmd += ["+", str(f)]  # "+" appends: part 2 plays after part 1
        try:
            run = mkv_run(cmd, MKV_WRITE_TIMEOUT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
            # 1 means warnings only, but not that one: "can probably not be appended correctly" is a file that may
            # stop playing where the parts meet. The parts are kept for a look, nothing is imported.
            if run.returncode > 1 or (run.returncode == 1 and "append" in run.stdout.lower() and not same_video([f for _, f in parts], run.stdout)):
                raise RuntimeError(f"mkvmerge could not join the {len(parts)} parts: {run.stdout.strip()[-500:]}")
        except Exception:
            joined.unlink(missing_ok=True)  # cut short or refused: never offered for import
            raise
        for _, f in parts:
            f.unlink()

    def dots(text: str) -> str:
        return re.sub(r"[^\w-]+", ".", text).strip(".")

    on_step("renaming", max(len(parts), 1))

    for f in out.rglob("*.mkv"):
        match = SXXEYY.search(f.name)
        if not match and not programme:
            continue
        title = mkvmerge_info(f).get("container", {}).get("properties", {}).get("title", "")
        if not match:  # Britains.Forgotten.Girls.2026.1080p...mkv: BBC.Documentaries.S2026E14.Britains.Forgotten...
            trace(f"renamed {f.name} to {dots(name)}.{sxxeyy}.{f.name}")
            f = f.rename(f.with_name(f"{dots(name)}.{sxxeyy}.{f.name}"))
            mkv_run(["mkvpropedit", "-q", str(f), "--edit", "info", "--set", f"title={name} {sxxeyy} {title}".strip()], MKV_READ_TIMEOUT, check=True)
            continue
        episode = title[m.end():].strip() if (m := TITLE_SXXEYY.search(title)) else ""
        rest = f.name[match.end():]
        if episode_name == "always" or (episode_name == "joined" and len(parts) > 1):
            if episode and rest.lower().startswith(f".{dots(episode)}.".lower()):
                rest = rest[len(dots(episode)) + 1 :]
            episode = ""
        trace(f"renamed {f.name} to {dots(name)}.{sxxeyy}{rest}")
        f = f.rename(f.with_name(f"{dots(name)}.{sxxeyy}{rest}"))
        mkv_run(
            ["mkvpropedit", "-q", str(f), "--edit", "info", "--set", f"title={name} {sxxeyy} {episode}".strip()],
            MKV_READ_TIMEOUT,
            check=True,
        )
    return max(len(parts), 1)


# Two- and three-letter codes of the same language, as mkvmerge may write them (fre/fra/fr).
# mkvmerge's older three-letter language codes, as the two-letter ones --a-lang and the page use
LANGS = {"fre": "fr", "fra": "fr", "eng": "en", "ger": "de", "deu": "de", "spa": "es", "ita": "it", "jpn": "ja",
         "por": "pt", "dut": "nl", "nld": "nl", "kor": "ko", "chi": "zh", "zho": "zh", "rus": "ru", "swe": "sv"}


def wanted_audio(show: dict, config: dict) -> str | None:
    """The language asked for first (--a-lang, else --lang), if a real one: fr in "fr,orig,en"."""
    dl, _ = stacked(show, config)
    for flag in ("--a-lang", "--lang"):
        for code in str(dl.get(flag) or "").split(","):
            code = code.strip().lower()
            if code and code not in ("orig", "all", "best") and not code.startswith("-"):
                return code
    return None


def free_space_problem() -> str:
    """Why nothing may be downloaded now: the downloads folder has less room than the settings keep free. Empty
    when there is room, when it is not checked (0), or when the folder can't be read (its own error tells)."""
    keep = float(SETTINGS.get("min_free_gb") or 0)
    try:
        free = shutil.disk_usage(DOWNLOADS).free / 1e9
    except OSError:
        return ""
    if not keep or free >= keep:
        return ""
    return f"Only {free:.1f} GB free in the downloads folder, less than the {keep:g} GB to keep free: nothing is downloaded until there is room"


_root_folders: dict[str, tuple[float, list]] = {}  # by Sonarr ("" the main one): (fetched, its root folders)


def root_folders() -> list[dict]:
    """Sonarr's root folders with their free space, kept 10 minutes; none when Sonarr can't be asked."""
    key = (instance() or {}).get("name", "")
    fetched, roots = _root_folders.get(key, (0.0, []))
    if not fetched or time.monotonic() - fetched > 600:
        try:
            found = sonarr_get("rootfolder")
        except (requests.RequestException, ValueError):
            return roots
        roots = [r for r in found if isinstance(r, dict) and r.get("path")] if isinstance(found, list) else []
        _root_folders[key] = (time.monotonic(), roots)
    return roots


def library_space_problem(serie: dict) -> str:
    """Why nothing may be downloaded for this series now: the library folder Sonarr moves it into has less room than
    the settings keep free (Sonarr's own free space for it). Empty when there is room, or it is not checked."""
    keep = float(SETTINGS.get("min_free_gb") or 0)
    path = str(serie.get("path") or "").replace("\\", "/")
    under = [r for r in root_folders() if r.get("freeSpace") is not None
             and path.startswith(str(r["path"]).replace("\\", "/").rstrip("/") + "/")]
    if not keep or not under:
        return ""
    root = max(under, key=lambda r: len(r["path"]))
    free = root["freeSpace"] / 1e9
    if free >= keep:
        return ""
    return (f"Only {free:.1f} GB free in Sonarr's library folder {str(root['path']).rstrip('/')}, less than the {keep:g} GB to "
            "keep free: nothing is downloaded for its series until there is room")


def fallback_profiles(show: dict, config: dict) -> list[str]:
    """The profiles to log in with when the series' own is refused (its fallback_profiles, in order), never its own."""
    dl, _ = stacked(show, config)
    own = str(dl.get("--profile") or "default")
    return [p for p in re.split(r"[,\s]+", str(show.get("fallback_profiles") or "")) if p and p != own]


# Sonarr's names of a series' original language, as language codes (orig in the accepted audio)
SONARR_LANGUAGES = {"english": "en", "french": "fr", "spanish": "es", "german": "de", "italian": "it", "danish": "da",
                    "dutch": "nl", "japanese": "ja", "icelandic": "is", "chinese": "zh", "russian": "ru", "polish": "pl",
                    "vietnamese": "vi", "swedish": "sv", "norwegian": "no", "finnish": "fi", "turkish": "tr", "portuguese": "pt",
                    "flemish": "nl", "greek": "el", "korean": "ko", "hungarian": "hu", "hebrew": "he", "lithuanian": "lt",
                    "czech": "cs", "arabic": "ar", "hindi": "hi", "bulgarian": "bg", "malayalam": "ml", "ukrainian": "uk",
                    "slovak": "sk", "thai": "th", "portuguese (brazil)": "pt-br", "spanish (latino)": "es-419", "romanian": "ro",
                    "latvian": "lv", "persian": "fa", "catalan": "ca", "croatian": "hr", "serbian": "sr", "bosnian": "bs",
                    "estonian": "et", "tamil": "ta", "indonesian": "id", "macedonian": "mk", "slovenian": "sl", "telugu": "te",
                    "bengali": "bn", "kannada": "kn", "marathi": "mr", "tagalog": "tl", "malay": "ms", "urdu": "ur",
                    "georgian": "ka", "mongolian": "mn", "azerbaijani": "az", "uzbek": "uz", "albanian": "sq"}


def original_language(serie: dict | None) -> str:
    """A series' original language as a code (ja for an anime), from what Sonarr says of it; "" when it doesn't."""
    lang = (serie or {}).get("originalLanguage")
    return SONARR_LANGUAGES.get(str((lang or {}).get("name") if isinstance(lang, dict) else lang or "").strip().lower(), "")


def accepted_audio(show: dict, config: dict, serie: dict | None = None) -> list[str]:
    """The audio languages a download must have one of (fr, en): the series' own, else the settings'; none
    set, the language asked for first, as before. orig is the series' original language (Sonarr's), left out
    when Sonarr doesn't say it. A download asked in its own language (the API's "audio") accepts that one first."""
    raw = show.get("audio_accept") or (config.get("settings") or {}).get("audio_accept") or ""
    accepted = [c.strip().lower() for c in re.split(r"[,\s]+", str(raw)) if c.strip()]
    orig = original_language(serie)
    accepted = list(dict.fromkeys(orig if c == "orig" else c for c in accepted if c != "orig" or orig))
    asked = [show["asked_audio"]] if show.get("asked_audio") else []  # this download's own language, accepted too
    return list(dict.fromkeys(asked + (accepted or [want for want in [wanted_audio(show, config)] if want])))


def preferred_audio(show: dict, config: dict) -> str:
    """The audio language an episode is got again in once it comes (fr): the series' own, else the settings'."""
    return str(show.get("audio_prefer") or (config.get("settings") or {}).get("audio_prefer") or "").strip().lower()


def lacks_preferred(out: Path, show: dict, config: dict) -> str:
    """The preferred audio language when the download lacks it (read before Sonarr moves the file), else ""."""
    prefer = preferred_audio(show, config)
    if not prefer:
        return ""
    langs = set().union(*(audio_languages(f) for f in out.rglob("*.mkv")))
    return prefer if langs and not speaks(langs, [prefer]) else ""


UPGRADES_FILE = DATA / "upgrades.json"  # episode id -> the preferred language it waits for, since when
upgrades_lock = threading.Lock()


def library_file(sonarr_path: str, roots: tuple[str, str] | None = None) -> Path:
    """A library file, as Sonarr names it, where DownStream reads it (the two roots of Settings, or those given)."""
    inst = instance() or {}
    own = inst.get("library_sonarr_root") and inst.get("library_local_root")  # another Sonarr's library, when set
    root, local = roots or ((inst if own else SETTINGS).get("library_sonarr_root"), (inst if own else SETTINGS).get("library_local_root"))
    root, local = str(root or "").rstrip("/\\"), str(local or "").rstrip("/\\")
    if root and local and (sonarr_path == root or sonarr_path.startswith(root + "/") or sonarr_path.startswith(root + "\\")):
        return Path(local + sonarr_path[len(root):].replace("\\", "/"))
    return Path(sonarr_path)


def same_source(file: dict, tag: str) -> bool:
    """Whether Sonarr's file came from that service, as Unshackle names its downloads (…1080p.ALL4.WEB-DL…): its name
    kept by Sonarr (sceneName) though it renames the file. Only then does an audio track from the service fit its video:
    another source (a broadcast, another service) may start a few seconds apart, the same length or not."""
    pattern = re.compile(rf"\.{re.escape(tag)}\.WEB", re.IGNORECASE if len(tag) > 3 else 0)  # "iP" as written, not "ip"
    return any(pattern.search(str(n)) for n in (file.get("sceneName"), Path(str(file.get("path") or "")).name,
                                                file.get("originalFilePath")) if n)


def track_lang(props: dict) -> str:
    code = str(props.get("language_ietf") or props.get("language") or "").split("-")[0].lower()
    return LANGS.get(code, code)


def default_flags(have: list[dict], got: list[dict], want: str) -> tuple[list[str], list[str]]:
    """mkvmerge's --default-track-flag for the joined file: the added audio is the default one, the file's own audio
    no longer; subtitles in that language become its forced ones (if any), never its full ones, and the others none."""
    flag = lambda t, on: ["--default-track-flag", f"{t['id']}:{1 if on else 0}"]
    forced = lambda t: bool((t.get("properties") or {}).get("forced_track")) or "forced" in str((t.get("properties") or {}).get("track_name") or "").lower()
    subs = [t for t in have if t.get("type") == "subtitles"]
    pick = next((t for t in subs if forced(t) and track_lang(t.get("properties") or {}) == want), None)
    mine = [a for t in have if t.get("type") == "audio" for a in flag(t, False)] + [a for t in subs for a in flag(t, t is pick)]
    audio = [t for t in got if t.get("type") == "audio"]
    return mine, [a for t in audio for a in flag(t, t is audio[0])]


def ask_audio(ep: dict, show: dict, want: str, file: dict) -> None:
    """A file that doesn't say it came from the series' service: its audio may be out of step with the one added (another
    source), or not (another team's release of the same stream). The person says, in the bell; asked once, not hourly."""
    label = f"{ep['series']['title']} S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}"
    name = Path(str(file.get("sceneName") or file.get("path") or "")).name
    text = (f"The {want} audio is on {show['service']}, but the file you have ({name}) doesn't say it comes from {show['service']}. "
            "If its source is another one, the added audio may be a few seconds out of step; another team's release of the same "
            "stream is fine. Add the audio to it, or download the whole episode again?")
    with upgrades_lock:
        if batch := getattr(current, "audio_batch", None):
            with jobs_lock:
                if not job_store().stage_audio_question(batch, ep["id"], want):
                    return
        watched = read_json(UPGRADES_FILE, {})
        if str(ep["id"]) in watched:
            watched[str(ep["id"])]["asked"] = datetime.now(timezone.utc).isoformat()
            write_atomic(UPGRADES_FILE, json.dumps(watched))
        inbox_add("warning", f"Audio to add: {label}", text,
                  action={"kind": "confirm-audio", "id": f"audio:{ep['id']}", "episode": ep["id"], "service": show["service"], "label": label, "text": text})


def add_track(episode_id: int, want: str, anyway: bool = False) -> bool:
    return add_track_outcome(episode_id, want, anyway) != "fallback"


_durable_add_track = add_track
AudioAddOutcome = Literal["added", "asked", "fallback", "handled"]


def clear_marked_audio_folder(out: Path) -> None:
    mark = out / AUDIO_ADD
    if out.is_symlink() or not out.is_dir() or not mark.is_file():
        return
    stray = [f for f in out.rglob("*") if (f.is_symlink() or not f.is_dir()) and f != mark]
    if not unlink_inside(out, stray) and not unlink_inside(out, [mark]):
        with contextlib.suppress(OSError):
            if not any(out.iterdir()):
                out.rmdir()


def abandon_retained_audio_attempt(batch: str | None, child: jobs.JobChild | None, backend_name: str,
                                   out: Path | None = None) -> bool:
    if not batch or child is None or not (child.attempt_job_id or child.submission):
        return True
    store = job_store()
    if child.submission is not None:
        observed = recover_submission(child.submission, child)
        if observed.status == "unreachable":
            return False
        if observed.attempt_id and observed.status in ("queued", "downloading"):
            try:
                backend_named(child.submission.backend).cancel(observed.attempt_id)
            except UnshackleError as error:
                if error.status != 404:
                    store.start_child_attempt(batch, child.id, observed.attempt_id, backend=child.submission.backend)
                    return False
        store.set_child_submission(batch, child.id, None)
    elif child.attempt_job_id is not None:
        observed = probe_attempt(child, backend_name)
        if observed.status == "unreachable":
            return False
        if observed.status in ("queued", "downloading"):
            try:
                backend_named(child.attempt_backend if child.attempt_backend is not None else backend_name).cancel(child.attempt_job_id)
            except UnshackleError as error:
                if error.status != 404:
                    return False
        store.clear_child_attempt(batch, child.id, child.attempt_job_id)
    if out is not None:
        with episode_lock(out) as mine:
            if mine:
                clear_marked_audio_folder(out)
    return True


def add_track_outcome(episode_id: int, want: str, anyway: bool = False) -> AudioAddOutcome:
    """Try to add audio to the library file, with confirmation for a file from another source."""
    config = read_file()
    ep = chosen_episodes([episode_id])[0]
    show = (config.get("series") or {}).get(ep["series"]["tvdbId"]) or {}
    batch = getattr(current, "audio_batch", None)
    durable = durable_child(batch, episode_id)
    observing = bool(durable and (durable.attempt_job_id or durable.submission))
    backend_hint = (
        durable.attempt_backend if durable and durable.attempt_backend is not None
        else (durable.submission.backend if durable and durable.submission else "")
    )
    out = episode_folder(ep)
    if not ep.get("episodeFileId") or not show.get("service"):
        if observing and not abandon_retained_audio_attempt(batch, durable, backend_hint, out):
            return "handled"
        return "fallback"
    show = season_page(show, ep["seasonNumber"])
    if show.get("programmes") or int(show.get("parts") or 0) > 1:  # found by title, or in parts: the whole episode again
        if observing and not abandon_retained_audio_attempt(batch, durable, backend_hint, out):
            return "handled"
        print(f"Add the audio: {ep['series']['title']} is {'separate programmes' if show.get('programmes') else 'in parts'}, the episode is downloaded again", flush=True)
        return "fallback"
    file = sonarr_get(f"episodefile/{ep['episodeFileId']}")
    if not observing and not anyway and not same_source(file, show["service"]) and SETTINGS.get("add_track_other_source") != "add":
        ask_audio(ep, show, want, file)
        return "asked"
    have = library_file(file["path"])
    if not observing and not have.is_file():
        print(f"Add the audio: {have} is out of reach here, the episode is downloaded again", flush=True)
        return "fallback"
    sxxeyy = f"S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}"
    service_sxxeyy = service_episode(show, ep["seasonNumber"], ep["episodeNumber"]) or sxxeyy
    label = f"{ep['series']['title']} {sxxeyy}"
    with episode_lock(out, wait_until=(lambda: durable_work_pending(batch, episode_id, None)) if durable else None) as mine:
        if not mine or out.is_symlink() or (not observing and videos_in(out)):  # a download waits there for Sonarr, or a link: never written through
            return "fallback"
        if not observing:
            shutil.rmtree(out, ignore_errors=True)  # left without a video (an import done after its poll gave up, a crash): nothing to keep
        run = EpisodeRun(ep, show, "upgrade", service_sxxeyy, batch)
        got: list[Path] = []
        try:
            run.say(f"{label}: adding the {want} audio from {show['service']} to the file it has")
            out.mkdir(parents=True, exist_ok=True)
            (out / AUDIO_ADD).touch()  # until the joined file is whole: what a stop leaves here is cleared at the next start
            backend = backend_for(show["service"], config)
            run.card["backend"] = backend.name
            need_submit = True
            if batch and durable and observing:
                backend_name = durable.attempt_backend
                if backend_name is None:
                    backend_name = durable.submission.backend if durable.submission else backend.name
                run.card["backend"] = backend_name
                resumed = resume_durable_attempt(run, batch, durable, backend_name)
                if resumed == "finished":
                    return "handled"
                if resumed == "downloaded":
                    need_submit = False
            while not have.is_file():
                if not batch or not durable_work_pending(batch, episode_id, None):
                    print(f"Add the audio: {have} is out of reach here, the episode is downloaded again", flush=True)
                    return "fallback"
                run.say(f"{label}: {have} is out of reach here; paused until the library file is reachable")
                pause_job(batch, True)
                run.save()
                if not await_job_resume(run, batch):
                    run.say(f"\r\n{label}: stopped")
                    run.finish("stopped")
                    return "handled"
            if need_submit:
                run.card["backend"] = backend.name
                shutil.rmtree(out, ignore_errors=True)
                out.mkdir(parents=True, exist_ok=True)
                (out / AUDIO_ADD).touch()
                request = download_request(show, config, service_sxxeyy, out, backend)
                for k in ("video_only", "subs_only", "no_audio", "lang", "a_lang", "require_audio", "s_lang", "require_subs"):
                    request.pop(k, None)
                request.update(audio_only=True, a_lang=[want])
                run_job_retrying(request, run)
            run.observe_authentication(show["service"], backend.name, "validated")
            got[:] = videos_in(out) + [f for f in out.rglob("*.mka")]
            if not got:
                raise RuntimeError(f"No {want} audio came from {show['service']}")
            if len(got) > 1:
                raise RuntimeError(f"The {want} audio came in {len(got)} parts, so it was not added to the file")
            lengths = [duration_of(have), duration_of(got[0])]
            if all(lengths) and abs(lengths[0] - lengths[1]) > 1:  # the same source: the same length within a second
                raise RuntimeError(f"The {want} audio lasts {lengths[1]:.0f} s and the file {lengths[0]:.0f} s, so the audio was not added")
            joined = out / have.with_suffix(".mkv").name  # mkvmerge always writes Matroska: never under an .mp4 name
            partial = joined.with_name(joined.name + PARTIAL)
            # the downloads folder is shared: a link planted there must not make mkvmerge write through it (as finalize)
            if out.is_symlink() or any(f.exists() or f.is_symlink() for f in (joined, partial)) or any(f.is_symlink() for f in out.rglob("*")):
                raise RuntimeError(f"The download folder {out.name} holds a link or a file with the same name as the library's file, so the audio was not added")
            run.step("joining")
            mine, theirs = default_flags(mkv_tracks(have), mkv_tracks(got[0]), want)
            cmd = ["mkvmerge", "-q", "-o", str(partial), *mine, str(have),
                   "--no-video", "--no-subtitles", "--no-chapters", "--no-attachments", *theirs, str(got[0])]
            try:
                done = mkv_run(cmd, MKV_WRITE_TIMEOUT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
            except RuntimeError:
                partial.unlink(missing_ok=True)
                raise
            if done.returncode not in (0, 1):  # 1: warnings only; below 0: killed by a signal
                partial.unlink(missing_ok=True)
                raise RuntimeError(f"mkvmerge could not add the audio: {done.stdout.strip()[-300:]}")
            try:
                os.replace(partial, joined)  # whole, or not there: a cut-short video would replace the library's on import
            except OSError as e:  # the failure's own clean-up below: an audio-only .mkv must not wait for import
                partial.unlink(missing_ok=True)
                raise RuntimeError(f"The file with the {want} audio could not be renamed: {e}") from None
            for f in got:
                f.unlink(missing_ok=True)
            (out / AUDIO_ADD).unlink(missing_ok=True)  # the joined file is whole: it may wait for import
            run.card["size"] = joined.stat().st_size
            run.step("importing")
            import_episode(ep, out, replace=True)
            note_upgrade(ep, show, service_sxxeyy, "", cleared_audio=want)
            run.say(f"{label}: {want} audio added, the file imported again")
            run.step("done")
            run.finish("downloaded", "", f"{want} audio added to the file")
            notify(config.get("notifications") or {}, "success", f"Audio added: {label}", f"The {want} audio track was added to the file.")
            return "added"
        except jobs.JobStoreError:
            raise
        except (RuntimeError, JobFailed, UnshackleError, ValueError, OSError, subprocess.CalledProcessError, requests.RequestException) as e:
            if isinstance(e, JobFailed) and e.status == "cancelled":
                run.say(f"\r\n{label}: stopped")
                run.finish("stopped")
                return "handled" if batch else "added"
            run.say(f"{label}: {e}")
            if getattr(e, "error_code", "") == "AUTH_FAILED":
                run.observe_authentication(show["service"], str(run.card.get("backend") or ""), "needs_user_action")
            # audio alone, maybe in a video container: Import would put it in place of the library's video
            if left := unlink_inside(out, got):
                run.say(f"{label}: could not delete {', '.join(f.name for f in left)}: audio only, delete it rather than import it")
            run.finish(
                "failed",
                str(e),
                f"The files are in {seen_by('sonarr_downloads', out)}" if videos_in(out) else "",
                auth_failed=getattr(e, "error_code", "") == "AUTH_FAILED",
            )
            return "handled" if batch else "added"
        finally:
            pending = (durable := run.durable_child()) and (durable.attempt_job_id or durable.submission)
            if not videos_in(out) and not run.card.get("unconfirmed_job") and not pending:
                shutil.rmtree(out, ignore_errors=True)


def duration_of(path: Path) -> float:
    """A file's length in seconds, as mkvmerge reads it (0 when it can't tell)."""
    return (mkvmerge_info(path).get("container", {}).get("properties", {}).get("duration") or 0) / 1e9


def note_upgrade(ep: dict, show: dict, service_sxxeyy: str, lacking: str, *, cleared_audio: str | None = None) -> None:
    """An episode imported without its preferred language is watched for it; one with it is no longer."""
    with upgrades_lock:
        watched = read_json(UPGRADES_FILE, {})
        key = str(ep["id"])
        if not lacking:
            if cleared_audio is not None and (watched.get(key) or {}).get("want") != cleared_audio:
                return
            if watched.pop(key, None) is None:
                return
        else:
            since = (watched.get(key) or {}).get("since") or datetime.now(timezone.utc).isoformat()  # a try again keeps its start
            watched[key] = {"tvdb": ep["series"]["tvdbId"], "label": f"{ep['series']['title']} S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}",
                            "service": show["service"], "serviceEpisode": service_sxxeyy, "want": lacking, "since": since,
                            "season": ep["seasonNumber"], "checked": datetime.now(timezone.utc).isoformat()}
        write_atomic(UPGRADES_FILE, json.dumps(watched))


def accepted_subs(show: dict, config: dict) -> list[str]:
    """The subtitle languages a download must have one of (fr): the series' own, else the settings'; none: not checked."""
    raw = show.get("subs_accept") or (config.get("settings") or {}).get("subs_accept") or ""
    return [c.strip().lower() for c in re.split(r"[,\s]+", str(raw)) if c.strip()]


def speaks(tags, accepted: list[str]) -> bool:
    """Whether a track language among `tags` is one accepted: fr takes fr-FR and fr-CA; fr-CA takes fr-CA, and a
    plain fr too (a file's tag says no region: it may be it), never fr-FR."""
    norm = lambda codes: {LANGS.get(head, head) + dash + region for t in codes if t for head, dash, region in [t.lower().partition("-")]}
    have, accepted = norm(tags), norm(accepted)  # both sides alike: an accepted fre-CA is fr-ca, as a file's
    return any(a == h or (a.split("-")[0] == h.split("-")[0] and ("-" not in a or "-" not in h)) for a in accepted for h in have)


NOT_LISTED = re.compile(r"No (available )?episodes found|No titles found matching", re.IGNORECASE)  # the episode is not on the service (yet)


def list_tracks(
    show: dict,
    config: dict,
    request: dict,
    ladder: dict | None = None,
    backend: Unshackle | None = None,
) -> list[dict]:
    """The episode's tracks on the service, nothing downloaded: one entry per part ([] when the service has no such
    episode). For a quality ladder, the ranges and codecs of its steps are asked for: a service lists only those."""
    backend = backend or backend_for(show["service"], config)
    keep = {"service", "title_id", "profile", "proxy", "no_proxy", "cdm_type", "remote", "server", "service_params"}
    asked = {k: v for k, v in request.items() if k in keep}
    if ladder:
        ranges = {step.get("range") or "" for step in ladder["steps"]}
        codecs = {step.get("codec") or "" for step in ladder["steps"]}
        listed = set(RANGES) - {"HYBRID"} if "" in ranges else ranges
        if "HYBRID" in listed:  # not a track on the service: its DV and HDR10 tracks are
            listed = listed - {"HYBRID"} | {"DV", *HDR_BASES}
        asked["range_"] = sorted(listed)
        if "" not in codecs:
            asked["vcodec"] = sorted(codecs)
    try:  # list-tracks as the official serve has it: the same episode, profile, proxy and service options
        found = backend.call("POST", "/api/list-tracks", json={**asked, "wanted": request["wanted"]})
    except UnshackleError as e:
        if NOT_LISTED.search(str(e)):
            return []
        raise
    return found.get("episodes") if "episodes" in found else [found]


def tracks_on_service(
    show: dict,
    config: dict,
    request: dict,
    backend: Unshackle | None = None,
) -> dict[str, set[str]] | None:
    """The audio and subtitle languages the service offers for the episode, nothing downloaded (forced subtitles,
    a few lines only, left out); None when it can't tell (an error, no answer): the download then goes on, checked
    once it is in."""
    try:
        episodes = list_tracks(show, config, request, backend=backend)
    except UnshackleError as e:
        if getattr(e, "error_code", "") == "AUTH_FAILED":
            raise
        trace(f"tracks before the download: not told ({e})")
        return None
    if not episodes:
        return None
    langs = lambda kind: {str(t.get("language")) for ep in episodes for t in ep.get(kind) or []  # noqa: E731
                          if t.get("language") and not t.get("forced")}
    return {"audio": langs("audio"), "subtitles": langs("subtitles")}


# Quality ladders: steps tried in order against the episode's video tracks; the first one a track fits is downloaded,
# nothing outside them. A step: a codec and a range (empty: any), a height from min to max (0: no limit), a highest
# bitrate in kbps (max_kbps, none when absent).
CODECS = ("AVC", "HEVC", "AV1", "VP9", "VP8", "VC1")  # Unshackle's names: H.264, H.265…
RANGES = ("SDR", "HDR10", "HDR10P", "DV", "HLG", "HYBRID")  # HYBRID: Unshackle merges a DV track onto an HDR10 one
HDR_BASES = ("HDR10", "HDR10P")
BUILTIN_LADDERS = [
    {"name": "1080p", "steps": [{"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080}, {"codec": "HEVC", "range": "SDR", "min": 1080, "max": 1080},
                                {"codec": "AVC", "range": "SDR", "min": 720, "max": 720}, {"codec": "HEVC", "range": "SDR", "min": 720, "max": 720}]},
    {"name": "4K, then 1080p", "steps": [{"codec": "", "range": "DV", "min": 2160, "max": 0}, {"codec": "", "range": "HDR10", "min": 2160, "max": 0},
                                         {"codec": "", "range": "SDR", "min": 2160, "max": 0}, {"codec": "", "range": "SDR", "min": 1080, "max": 1080}]},
    {"name": "Archival", "steps": [{"codec": "", "range": "", "min": 0, "max": 0}]},
]


def ladders(config: dict) -> list[dict]:
    return config["quality_ladders"] if "quality_ladders" in config else BUILTIN_LADDERS


def ladder_of(show: dict, config: dict) -> dict | None:
    """The series' ladder, else its service's, else the settings' one; "off" at a level: none. A download asked
    with its own codec and height (asked_video): one step of them, in place of the ladder's, its languages kept."""
    if asked := show.get("asked_video"):
        own = ladder_of({k: v for k, v in show.items() if k != "asked_video"}, config) or {}
        step = {"codec": asked.get("vcodec") or "", "range": "", "min": asked.get("quality") or 0, "max": asked.get("quality") or 0}
        return {**own, "name": f"asked for this download ({step_label(step)})", "steps": [step]}
    name = (show.get("ladder") or ((config.get("service_defaults") or {}).get(show["service"]) or {}).get("ladder")
            or (config.get("settings") or {}).get("quality_ladder") or "")
    return next((lad for lad in ladders(config) if lad["name"] == name), None) if name != "off" else None


HEIGHTS = (4320, 2160, 1440, 1080, 720, 576, 540, 480, 360, 240)  # the classes a picture is called by


def eq_height(track: dict) -> int:
    """A track's class, as a ladder reads it: its height, or its width's at 16:9, each taken to the class within 2%
    of it (a 1920x800 film and a 2:1 1920x960 series are 1080p, Apple's 1918x802 too, a 3840x1920 one 2160p).
    A height already a class stays it when the width's, a little above it, is no class (1998x1080 is 1080p, not 1123)."""
    def classed(value: float) -> int:
        return next((h for h in HEIGHTS if abs(value - h) <= h * 0.02), int(value))
    by_height, by_width = classed(int(track.get("height") or 0)), classed(int(track.get("width") or 0) * 9 / 16)
    # up to about 2.2:1 (DCI 1.9:1, 2:1): its height; much wider is a crop of a bigger picture (4096x1440)
    return by_height if by_height in HEIGHTS and by_width not in HEIGHTS and by_width < by_height * 1.25 else max(by_height, by_width)


def fits(step: dict, track: dict) -> bool:
    height = eq_height(track)
    if step.get("range") == "HYBRID":  # a listed track: DV or HDR10 (climb wants both); a file: both layers
        layers = track.get("layers")
        ranged = "DV" in layers and any(b in layers for b in HDR_BASES) if layers else track.get("range") in ("DV", *HDR_BASES)
    else:
        ranged = not step.get("range") or track.get("range") == step["range"]
    return ((not step.get("codec") or track.get("codec") == step["codec"]) and ranged
            and height >= int(step.get("min") or 0) and (not step.get("max") or height <= int(step["max"]))
            and (not step.get("max_kbps") or int(track.get("bitrate") or 0) <= int(step["max_kbps"])))


def climb(ladder: dict, episodes: list[dict], generate_dv: bool = False) -> tuple[int, dict] | None:
    """The first step every part of the episode has a track for, and its best track there (height, then bitrate).
    generate_dv (--generate-dv): Unshackle makes the Dolby Vision from HDR10+, so HDR10+ alone fills a Hybrid step."""
    def hybrid(tracks: list[dict]) -> list[dict]:  # a part has it with both a DV track and an HDR10 one
        ranges = {t.get("range") for t in tracks}
        if "DV" in ranges and set(HDR_BASES) & ranges:
            return tracks
        return [t for t in tracks if t.get("range") == "HDR10P"] if generate_dv else []

    for number, step in enumerate(ladder["steps"], 1):
        found = [[t for t in ep.get("video") or [] if fits(step, t)] for ep in episodes]
        if step.get("range") == "HYBRID":
            found = [hybrid(f) for f in found]
        if found and all(found):
            return number, max(found[0], key=lambda t: (eq_height(t), int(t.get("bitrate") or 0)))
    return None


def step_of(ladder: dict, track: dict) -> int:
    """Where a track stands on a ladder: the index of the first step it fits, len(steps) when none. A file with
    several layers (DV on an HDR10+ base) stands where its best layer does."""
    if len(track.get("layers") or []) > 1:
        return min(step_of(ladder, {**track, "range": r, "layers": None}) for r in track["layers"])
    return next((i for i, step in enumerate(ladder["steps"]) if fits(step, track)), len(ladder["steps"]))


def step_label(step: dict) -> str:
    height = f"{step.get('min') or 0}-{step['max']}p" if step.get("max") and step.get("max") != step.get("min") else \
        f"{step['max']}p" if step.get("max") else f"{step['min']}p and up" if step.get("min") else "any height"
    return " ".join(filter(None, [height, step.get("codec") or "any codec", step.get("range") or "any range",
                                  f"up to {step['max_kbps']} kbps" if step.get("max_kbps") else ""]))


def track_label(t: dict) -> str:
    layers = t.get("layers") or []  # a hybrid file: "DV + HDR10P", not DV alone
    return f"{eq_height(t) or '?'}p {t.get('codec') or '?'} {' + '.join(layers) if len(layers) > 1 else t.get('range') or '?'}"


def apply_ladder(
    show: dict,
    config: dict,
    request: dict,
    backend: Unshackle | None = None,
) -> int | None:
    """The series' quality ladder, resolved against the episode's real tracks: the first step that has one sets
    the quality, codec and range asked for. None does: the episode fails, nothing outside the ladder downloaded.
    The step taken, the service's best now."""
    ladder = ladder_of(show, config)
    if not ladder:
        return None
    if asked := show.get("asked_video"):  # asked for this download: Unshackle is told even if the tracks can't be read
        request.update(**({"quality": [asked["quality"]]} if asked.get("quality") else {}),
                       **({"vcodec": [asked["vcodec"]]} if asked.get("vcodec") else {}))
    episodes = list_tracks(show, config, request, ladder, backend)
    if not episodes:  # ponytail: not on the service (yet): the download finds nothing either, and says so as usual
        return None
    found, blind = climb(ladder, episodes, bool(request.get("generate_dv"))), None
    if not found and ladder.get("blind"):  # "Try unlisted codecs": the first step whose codec the listing has none of
        listed = {t.get("codec") for ep in episodes for t in ep.get("video") or []}
        blind = next(((i, st) for i, st in enumerate(ladder["steps"], 1) if st.get("codec") and st["codec"] not in listed), None)
    if not found and not blind:
        have = sorted({track_label(t) for ep in episodes for t in ep.get("video") or []})
        raise ValueError(f"None of the quality ladder {ladder['name']}'s steps is on {show['service']} (it has {', '.join(have) or 'no video'})")
    # the ladder picks the video: a --vbitrate(-range) of the options would only keep its track out; its step's own cap does
    request.pop("vbitrate", None)
    request.pop("vbitrate_range", None)
    if blind:  # only the video is a guess: the languages below are picked from the listing as for any step
        number, step = blind
        request.update(vcodec=[step["codec"]], **({"quality": [step.get("max") or step["min"]]} if step.get("max") or step.get("min") else {}),
                       **({"range": [step["range"]]} if step.get("range") and not request.get("range") else {}),
                       **({"vbitrate_range": f"0-{step['max_kbps']}"} if step.get("max_kbps") else {}))
        trace(f"quality ladder {ladder['name']}: step {number} ({step_label(step)}) is not listed by {show['service']}: tried anyway")
    else:
        number, track = found
        if cap := ladder["steps"][number - 1].get("max_kbps"):
            request["vbitrate_range"] = f"0-{cap}"
        # its own height: Unshackle's --quality takes a track by it exactly (its 16:9 class may be no exact match there)
        # a --range the series or its service ask for themselves (HYBRID: DV merged onto HDR10) is kept, not the track's
        request.update(quality=[int(track.get("height") or 0) or eq_height(track)], vcodec=[track["codec"]],
                       **({"range": [ladder["steps"][number - 1]["range"] if ladder["steps"][number - 1].get("range") == "HYBRID" else track["range"]]}
                          if track.get("range") and not request.get("range") else {}))
        trace(f"quality ladder {ladder['name']}: step {number} ({step_label(ladder['steps'][number - 1])}), {track_label(track)}")
    # its language order picks among the episode's tracks, unless the series or its service ask for languages themselves
    for key, kind, asked in (("a_lang", "audio", ("lang", "a_lang", "require_audio")), ("s_lang", "subtitles", ("s_lang", "require_subs"))):
        # one every part has: a language one part lacks would stop the download of that part
        common = common_language(ladder.get(kind) or [], [ep.get(kind) or [] for ep in episodes])
        if ladder.get(kind) and not any(request.get(k) for k in asked) and common and (lang := first_language([common], episodes[0].get(kind) or [])):
            request[key] = [lang]
            trace(f"quality ladder {ladder['name']}: {kind} in {lang}")
    # subtitles asked for (s_lang, e.g. from unshackle.yaml's dl:) the episode lacks: Unshackle would stop the download;
    # it goes on with those it has, or none, unless they are required (by mj23au, #16)
    have = {base_lang(t.get("language") or "") for ep in episodes for t in ep.get("subtitles") or []}
    missing = {base_lang(w) for w in request.get("s_lang") or [] if str(w) not in ("all", "orig") and not str(w).startswith("-")} - have
    if missing and (fixed := subs_dropped(request, missing)):
        request.clear()
        request.update(fixed)
        trace(f"no {', '.join(sorted(missing))} subtitles on {show['service']}: downloading {subs_what(fixed)}")
    return number


def drop_upgrade_find(name: str, tvdb, sxxeyy) -> None:
    """Take an episode off Activity, Upgrades once a download has replaced its file, for good: not worked out later
    from the history, which forgets it once pruned (by mj23au)."""
    path = DATA / (f"upgrades_found-{name}.json" if name else "upgrades_found.json")
    with upgrades_lock:
        found = read_json(path, {})
        items = found.get("items") or []
        kept = [i for i in items if not (i.get("tvdbId") == tvdb and i.get("sxxeyy") == sxxeyy)]
        if len(kept) != len(items):
            write_atomic(path, json.dumps({**found, "items": kept}))


def note_download_answer(episode_id: int, show: dict, config: dict) -> None:
    """The service's best, just read for this download, kept as the episode's Upgrades answer: the file it brings is
    not asked about again for upgrade_recheck_days. Taken by the first file Sonarr adds after it (by mj23au)."""
    name = (instance() or {}).get("name", "")
    path = DATA / (f"upgrades_seen-{name}.json" if name else "upgrades_seen.json")
    ours = release_group_of(show, config)[0] if SETTINGS.get("upgrade_other_groups") else ""
    with upgrades_lock:
        seen = read_json(path, {})
        seen[str(episode_id)] = {"checked": datetime.now(timezone.utc).isoformat(), "file": None, "item": None,
                                 "groups": ours, "download": True}
        write_atomic(path, json.dumps(seen))


def common_language(order: list[str], parts: list[list[dict]]) -> str | None:
    """The first language of the order every part has a track in: exactly first, then by base language, as
    first_language goes (en-US, fr with en-GB and fr: fr)."""
    base = lambda code: code.lower().split("-")[0]  # noqa: E731
    have = [{str(t["language"]) for t in p if t.get("language") and not t.get("forced")} for p in parts]
    for same in (lambda a, b: a.lower() == b.lower(), lambda a, b: base(a) == base(b)):
        if hit := next((w for w in order if all(any(same(h, w) for h in langs) for langs in have)), None):
            return hit
    return None


def first_language(order: list[str], tracks: list[dict]) -> str | None:
    """The first language of the order the episode has a track in (forced subtitles aside): exactly, else by its
    base language (en takes en-GB)."""
    have = [str(t["language"]) for t in tracks if t.get("language") and not t.get("forced")]
    base = lambda code: code.lower().split("-")[0]  # noqa: E731
    for same in (lambda a, b: a.lower() == b.lower(), lambda a, b: base(a) == base(b)):
        for wanted in order:
            if hit := next((h for h in have if same(h, wanted)), None):
                return hit
    return None


def mkvmerge_info(path: Path) -> dict:
    """What `mkvmerge -J` says of a file ({} when it can't tell; a timeout raises, never read as no tracks)."""
    info = mkv_run(["mkvmerge", "-J", str(path)], MKV_READ_TIMEOUT, stdout=subprocess.PIPE, text=True)
    return json.loads(info.stdout or "{}")


def mkv_tracks(path: Path) -> list[dict]:
    """A file's tracks, as mkvmerge reads them (their id, type and properties)."""
    return mkvmerge_info(path).get("tracks") or []


def audio_languages(path: Path, kind: str = "audio") -> set[str]:
    """The languages of a file's audio (or subtitles: forced ones left out), as mkvmerge reads them."""
    found = set()
    for t in mkv_tracks(path):
        if t.get("type") == kind and not (t.get("properties") or {}).get("forced_track"):
            props = t.get("properties") or {}
            for code in (props.get("language_ietf"), props.get("language")):
                if code:
                    found.add(code.split("-")[0].lower())
    return found


def check_audio(out: Path, accepted: list[str], proof: bool = False) -> None:
    """Refuse a download with none of the accepted audio languages: a VO-only file in the library is
    worse than no file (best_available lets unshackle take what there is). With proof (a file replaced for
    a language asked), a download must show one: untagged or not an MKV, it is refused too."""
    if not accepted:
        trace("audio: no language asked for, not checked")
        return
    for f in videos_in(out) if proof else out.rglob("*.mkv"):
        langs = audio_languages(f) if f.suffix.lower() == ".mkv" else set()
        trace(f"audio of {f.name}: {', '.join(sorted(langs)) or 'no language tag'} (accepted: {', '.join(accepted)})")
        if (langs or proof) and not speaks(langs, accepted):  # a file without language tags says nothing either way
            raise RuntimeError(f"No {' or '.join(accepted)} audio in the download (it has {', '.join(sorted(langs)) or 'no language tag'}): not imported")


def check_subs(out: Path, accepted: list[str]) -> None:
    """Refuse a download with none of the accepted subtitle languages (forced ones do not count)."""
    if not accepted:
        return
    for f in out.rglob("*.mkv"):
        langs = audio_languages(f, "subtitles")
        trace(f"subtitles of {f.name}: {', '.join(sorted(langs)) or 'none'} (accepted: {', '.join(accepted)})")
        if not speaks(langs, accepted):
            raise RuntimeError(f"No {' or '.join(accepted)} subtitles in the download (it has {', '.join(sorted(langs)) or 'none'}): not imported")


class Missing(Exception):
    """The service has the episode, in none of the audio (or subtitle) languages accepted."""

    def __init__(self, kind: str, accepted: list[str], found: set[str]):
        super().__init__(kind)
        self.kind, self.accepted, self.found = kind, accepted, found


class Kept(Exception):
    """Sonarr keeps the file it has: the download is no better."""


# A Sonarr busy importing or moving big files answers its reads late: 43 s for the series list during a batch import.
SONARR_READ_TIMEOUT = 120


SONARR_API = "api/v5"  # every call: DownStream needs Sonarr 5


def sonarr_get(path: str, *, connection: tuple[str, dict[str, str]] | None = None, **params):
    url, headers = connection if connection is not None else (sonarr_url(), sonarr_headers())
    r = requests.get(f"{url}/{SONARR_API}/{path}", headers=headers, params=params, timeout=SONARR_READ_TIMEOUT)
    trace(f"Sonarr GET {path} {params or ''} → {r.status_code}, {len(r.content)} bytes", debug=True)
    r.raise_for_status()
    return r.json()


def quality_ranks(profile: dict) -> dict[int, int]:
    """Quality id -> rank in the series' profile, lowest first; a group shares one rank."""
    ranks = {}
    for rank, item in enumerate(profile["items"]):
        for quality in [item.get("quality")] + [sub.get("quality") for sub in item.get("items") or []]:
            if quality:
                ranks[quality["id"]] = rank
    return ranks


def better_than_library(ep: dict, candidate: dict) -> tuple[bool, str]:
    """Whether the download beats the episode's file, as the series' quality profile ranks them."""
    existing = sonarr_get(f"episodefile/{ep['episodeFileId']}")
    ranks = quality_ranks(sonarr_get(f"qualityprofile/{ep['series']['qualityProfileId']}"))
    new_q, old_q = candidate["quality"]["quality"], existing["quality"]["quality"]
    new_key = (ranks.get(new_q["id"], -1), candidate.get("customFormatScore") or 0)
    old_key = (ranks.get(old_q["id"], -1), existing.get("customFormatScore") or 0)
    why = f"the library has {old_q['name']} (score {old_key[1]}), the download is {new_q['name']} (score {new_key[1]})"
    return new_key > old_key, why


def import_episode(ep: dict, out: Path, replace: bool = False) -> None:
    """Import by series and episode id: Sonarr need not recognise the file name.

    An episode that already has a file is only replaced by a better one, unless
    `replace` says so. Sonarr's manual import would replace it whatever its quality.
    """
    folder = seen_by("sonarr_downloads", out)
    # No seriesId here: with one, Sonarr lists the series' library folder instead of this one.
    inside = folder.replace("\\", "/") + "/"
    candidates = [c for c in sonarr_get("manualimport", folder=folder, filterExistingFiles="false")
                  if c["path"].replace("\\", "/").startswith(inside)]
    if not candidates:
        raise RuntimeError(f"Sonarr sees no video file in {folder}")
    if len(candidates) > 1:  # one episode is one file: the quality check could not vouch for the others
        raise RuntimeError(f"Sonarr sees {len(candidates)} video files in {folder}, for one episode: nothing imported")
    for c in candidates:
        rejected = "; ".join(r.get("message") or "" for r in c.get("rejections") or [])
        trace(f"Sonarr sees {Path(c['path']).name}: {c['quality']['quality']['name']}" + (f" (rejections: {rejected})" if rejected else ""))
    # As Sonarr has it now, not as when the list was made: it may have got a file during the download
    now = sonarr_get(f"episode/{ep['id']}")
    ep.update(hasFile=now.get("hasFile"), episodeFileId=now.get("episodeFileId"))
    if ep.get("hasFile") and ep.get("episodeFileId") and not replace:
        better, why = better_than_library(ep, candidates[0])
        trace(f"{'better' if better else 'not better'}: {why}")
        if not better:
            raise Kept(why)
    files = [
        {
            "path": c["path"],
            "seriesId": ep["seriesId"],
            "episodeIds": [ep["id"]],
            "quality": c["quality"],
            "languages": c["languages"],
            "releaseGroup": c.get("releaseGroup"),
        }
        for c in candidates
    ]
    # One import at a time per Sonarr: several big files moved at once make it answer too late (by mj23au, #10);
    # the downloads still run side by side
    with IMPORT_LOCKS.setdefault(sonarr_url(), threading.Lock()):
        old_file = ep.get("episodeFileId") if ep.get("hasFile") else None
        for round_ in (1, 2):  # once more when Sonarr said it imported but moved nothing (by mj23au, #10)
            for attempt in range(1, IMPORT_ASKS + 1):
                try:
                    r = requests.post(
                        f"{sonarr_url()}/{SONARR_API}/command",
                        headers=sonarr_headers(),
                        json={"name": "ManualImport", "files": files, "importMode": "move"},
                        timeout=SONARR_READ_TIMEOUT,  # as long as its reads
                    )
                except (requests.Timeout, requests.ConnectionError) as e:
                    # It may have taken it and imported all the same: the episode's file says, before asking again
                    time.sleep(IMPORT_RETRY_WAIT)
                    now = sonarr_get(f"episode/{ep['id']}")
                    if now.get("hasFile") and now.get("episodeFileId") != old_file:
                        trace(f"Sonarr did not answer the import ({type(e).__name__}), but the episode has its new file: imported")
                        return
                    if attempt == IMPORT_ASKS:
                        raise RuntimeError(f"Sonarr did not answer the import {IMPORT_ASKS} times ({no_credentials(str(e))})") from e
                    trace(f"Sonarr did not answer the import ({type(e).__name__}): asked again ({attempt + 1} of {IMPORT_ASKS})")
                    continue
                # Sonarr refused it (500: "database is locked" while it is busy; by mj23au, #10): StartCommand queued
                # nothing, so asking again cannot import twice
                if r.status_code >= 500 and attempt < IMPORT_ASKS:
                    trace(f"Sonarr refused the import ({r.status_code}): asked again ({attempt + 1} of {IMPORT_ASKS})")
                    time.sleep(IMPORT_RETRY_WAIT)
                    continue
                break
            r.raise_for_status()
            trace(f"Sonarr's import asked (command {r.json().get('id')}), moving {len(files)} file{'s' if len(files) != 1 else ''}{', replacing its file' if replace else ''}")
            try:
                wait_for_import(ep, r.json().get("id"), old_file)
                return
            except NoNewFile:
                # Its database locked mid-import: the command ends "completed", the file is still here and the
                # episode keeps its old one. Asked again a minute later; it cannot import twice what it never moved
                if round_ == 2 or not videos_in(out):
                    raise
                trace("Sonarr said the import was done but moved nothing (its log may say \"database is locked\"): asked again")
                time.sleep(IMPORT_RETRY_WAIT)


IMPORT_WAIT, IMPORT_POLL = 300, 3  # seconds
IMPORT_ASKS, IMPORT_RETRY_WAIT = 3, 60  # an import Sonarr does not answer: asked so many times, a minute apart
IMPORT_LOCKS: dict[str, threading.Lock] = {}  # by Sonarr URL


class NoNewFile(RuntimeError):
    """Sonarr's import command ended "completed", yet the episode has no new file."""


def wait_for_import(ep: dict, command_id: int | None, old_file: int | None) -> None:
    """Follow Sonarr's import to its end and check the episode got the new file: asking is not
    importing (a full disk, a permission, a path Sonarr cannot reach all fail quietly)."""
    if not command_id:
        raise RuntimeError("Sonarr gave no command to follow: the import is unconfirmed")
    deadline = time.monotonic() + IMPORT_WAIT
    while True:
        command = sonarr_get(f"command/{command_id}")
        if command.get("status") in ("completed", "failed", "aborted", "cancelled", "orphaned"):
            break
        if time.monotonic() > deadline:
            raise RuntimeError(f"Sonarr's import is still running after {IMPORT_WAIT // 60} min: check Activity in Sonarr")
        time.sleep(IMPORT_POLL)
    if command.get("status") != "completed":
        why = command.get("exception") or command.get("message") or command.get("status")
        raise RuntimeError(f"Sonarr's import failed: {why}")
    now = sonarr_get(f"episode/{ep['id']}")
    trace(f"Sonarr's import done: {command.get('message') or 'completed'}; episode file {now.get('episodeFileId')}")
    if not now.get("hasFile") or now.get("episodeFileId") == old_file:
        raise NoNewFile(f"Sonarr finished the import but the episode has no new file: {command.get('message') or 'see Activity in Sonarr'}")


seen_lock = threading.Lock()


def in_download_window(now: datetime | None = None) -> bool:
    """Within the hours the automatic sync downloads in (download_from to download_to, local time, over midnight or not);
    no window set: always."""
    start, end = str(SETTINGS.get("download_from") or ""), str(SETTINGS.get("download_to") or "")
    if not start or not end or start == end:
        return True
    at = (now or datetime.now(timezone.utc)).astimezone(LOCAL).strftime("%H:%M")
    return start <= at < end if start < end else at >= start or at < end


LEARN_AFTER = 3  # episodes seen coming out at the same time before a release time is set from them
on_release_learned = None  # web.py sets it: writes the series' release time in config.yaml, True if it wrote one


def learn_release(ep: dict, show: dict, settings: dict) -> None:
    """A series with no release time gets one once its episodes are seen coming out at the same time (release_learn):
    the page's suggestion, applied and told once, when it was written. One set by hand is never changed."""
    if not SETTINGS.get("release_learn") or show.get("release_time") or on_release_learned is None:
        return
    tvdb = ep["series"]["tvdbId"]
    found = suggest_release([e for e in read_json(SEEN_FILE, {}).values() if e.get("tvdbId") == tvdb])
    if not found or found["episodes"] < LEARN_AFTER:
        return
    if not on_release_learned(tvdb, found["time"], found["day"]):  # `show` was read when the run started: a time may be stored since
        return
    when = {0: "the day it airs", 1: "the day after"}.get(found["day"], f"{-found['day']} days before")
    notify_series(show, settings, "success", f"Release time set: {ep['series']['title']}",
           f"{found['episodes']} episodes came out on {show['service']} at {found['time']}, {when}. New episodes are now downloaded at that time. "
           "You can change it on the series page.")


def note_availability(ep: dict, out: Path, found: bool, when: datetime) -> None:
    """Remember when an episode was not out yet, and when it first was: over a few episodes,
    that brackets the time the service publishes the series."""
    if not ep.get("airDateUtc"):
        return
    with seen_lock:
        seen = read_json(SEEN_FILE, {})
        entry = seen.setdefault(out.name, {"tvdbId": ep["series"]["tvdbId"], "aired": ep["airDateUtc"]})
        if found:
            entry.setdefault("available", when.isoformat())
        elif "available" not in entry:
            entry["not_yet"] = when.isoformat()
        write_atomic(SEEN_FILE, json.dumps(seen))


def suggest_release(entries: list[dict]) -> dict | None:
    """The release time the observations point to (local time, on 5 min) and its day after
    airing, from the episodes seen out: after the latest "not yet", by the first "out"."""
    found = [e for e in entries if e.get("available")]
    if not found:
        return None
    minutes = lambda t: t.hour * 60 + t.minute
    local = lambda iso: parse_time(iso).astimezone(LOCAL)
    days = [(local(e["available"]).date() - local(e["aired"]).date()).days for e in found]
    day = max(set(days), key=days.count)
    same = [e for e, d in zip(found, days) if d == day]
    upper = min(minutes(local(e["available"])) for e in same)
    lows = [minutes(local(e["not_yet"])) for e in same
            if e.get("not_yet") and (local(e["not_yet"]).date() - local(e["aired"]).date()).days == day]
    lower = max(lows) if lows else None
    if lower is not None and lower < upper:
        at = min(-(-(lower + 1) // 5) * 5, upper)  # just after it was last missing
    else:
        at = upper // 5 * 5
    hhmm = lambda m: f"{m // 60 % 24:02}:{m % 60:02}"
    return {"time": hhmm(at), "day": max(min(day, 1), -EARLY_DAYS_MAX), "episodes": len(same),
            "between": [hhmm(lower) if lower is not None else None, hhmm(upper)]}


FOLDER = re.compile(r"unshackle-(?:([A-Za-z][\w-]*)-)?(\d+)-S(\d+)E(\d+)")  # another Sonarr's name first, when for it


def leftovers() -> list[dict]:
    """What waits in the downloads folder: DownStream's own episode folders still holding a video."""
    found = []
    for d in sorted(DOWNLOADS.glob("unshackle-*")) if DOWNLOADS.is_dir() else []:
        m = FOLDER.fullmatch(d.name)
        files = videos_in(d) if m and d.is_dir() and not d.is_symlink() else []  # a link named like ours: not ours
        if not files or d.name in busy_episodes or (d / AUDIO_ADD).exists():  # an audio add cut short: its audio is no video
            continue
        found.append({"folder": d.name, "instance": m.group(1) or "", "tvdbId": int(m.group(2)), "sxxeyy": f"S{int(m.group(3)):02}E{int(m.group(4)):02}",
                      "files": [f.name for f in files], "size": sum(f.stat().st_size for f in files),
                      "since": max(f.stat().st_mtime for f in files)})
    return found


PARTIAL = ".part"  # an audio merge is written under this suffix, then renamed: Import never sees one cut short
AUDIO_ADD = ".audio-add"  # in an episode folder while an audio add works there: its audio alone may be an .mkv


def retained_audio_folders() -> tuple[set[str], bool]:
    """Episode folders whose active durable children still retain a remote attempt or submission."""
    try:
        records = job_store().load()
    except jobs.JobStoreError:
        return set(), True
    retained: list[tuple[str, jobs.DownstreamJob, jobs.JobChild]] = []
    for record in records:
        if record.request.direct or record.state not in jobs.ACTIVE_JOB_STATES:
            continue
        for child in record.children:
            if child.state in jobs.ACTIVE_CHILD_STATES and (child.attempt_job_id is not None or child.submission is not None):
                retained.append((record.request.sonarr or "", record, child))
    if not retained:
        return set(), False
    folders: set[str] = set()
    unresolved: list[tuple[str, int]] = []
    cards: list[dict] | None = None
    for sonarr_name, record, child in retained:
        if child.submission is not None and child.submission.output_dir:
            folders.add(Path(child.submission.output_dir).name)
            continue
        episode_id = child.request.sonarr_episode_id
        if cards is None:
            cards = []
            if RUNS_DIR.is_dir():
                for path in sorted(RUNS_DIR.glob("*.json"), reverse=True):
                    try:
                        parsed = json.loads(path.read_text())
                    except (OSError, ValueError):
                        continue
                    if isinstance(parsed, dict):
                        cards.append(parsed)
        matched = next(
            (card for card in cards
             if card.get("tvdbId") and card.get("sxxeyy")
             and ((card.get("batch") == record.id and card.get("episodeId") == episode_id
                   and (card.get("instance") or "") == sonarr_name)
                  or (child.attempt_job_id and (card.get("job_id") == child.attempt_job_id
                      or (card.get("unconfirmed_job") or {}).get("job_id") == child.attempt_job_id)))),
            None,
        )
        if matched is not None:
            inst_name = str(matched.get("instance") or sonarr_name or "")
            folders.add(f"unshackle-{inst_name + '-' if inst_name else ''}{matched['tvdbId']}-{matched['sxxeyy']}")
        elif episode_id is not None:
            unresolved.append((sonarr_name, episode_id))
        else:
            return folders, True
    if not unresolved:
        return folders, False
    unknown = False
    by_sonarr: dict[str, list[int]] = {}
    for sonarr_name, episode_id in unresolved:
        by_sonarr.setdefault(sonarr_name, []).append(episode_id)
    for sonarr_name, episode_ids in by_sonarr.items():
        if sonarr_name and sonarr_name not in SONARRS:
            unknown = True
            continue
        inst = SONARRS.get(sonarr_name) if sonarr_name else None
        try:
            with on_instance(inst):
                episodes = chosen_episodes(episode_ids)
                found = {ep["id"]: episode_folder(ep).name for ep in episodes}
        except (requests.RequestException, RuntimeError, ValueError, OSError, KeyError, TypeError):
            unknown = True
            continue
        for episode_id in episode_ids:
            if episode_id in found:
                folders.add(found[episode_id])
            else:
                unknown = True
    return folders, unknown


def remove_partial_merges() -> int:
    """At start: the audio merges a crash or a restart cut short, and the folders left empty by them. How many folders."""
    retained, keep_all_audio = retained_audio_folders()
    removed = 0
    for d in sorted(DOWNLOADS.glob("unshackle-*")) if DOWNLOADS.is_dir() else []:
        if not FOLDER.fullmatch(d.name) or d.is_symlink() or not d.is_dir() or d.name in busy_episodes:
            continue
        try:
            stray = [f for f in d.glob(f"*{PARTIAL}") if f.is_file() and not f.is_symlink()]
            mark = d / AUDIO_ADD
            clean_audio = mark.is_file() and not keep_all_audio and d.name not in retained
            if clean_audio:  # an audio add stopped midway: its audio alone must not wait for import as a video
                stray = [f for f in d.rglob("*") if (f.is_symlink() or not f.is_dir()) and f != mark]
            left = unlink_inside(d, stray)  # the folder may be swapped for a link after these checks
            if clean_audio and mark.is_file() and not left:  # the mark goes only once nothing it guards is left
                left = unlink_inside(d, [mark])
                stray.append(mark)
            removed += len(left) < len(stray)
            if left:
                print(f"Could not remove a cut-short merge in {d.name}: {', '.join(f.name for f in left)}", file=sys.stderr)
            if stray and not any(d.iterdir()):
                d.rmdir()
        except OSError as e:
            print(f"Could not remove a cut-short merge in {d.name}: {e}", file=sys.stderr)
    return removed


def leftover_path(folder: str) -> Path:
    if not FOLDER.fullmatch(folder or "") or (DOWNLOADS / folder).is_symlink():
        raise RuntimeError("Not one of DownStream's folders")
    return DOWNLOADS / folder


def import_leftover(folder: str) -> None:
    """Hand a waiting folder to Sonarr for good, replacing its file whatever the quality."""
    out = leftover_path(folder)
    if (out / AUDIO_ADD).exists():
        raise RuntimeError("An audio track add stopped midway in this folder: it holds audio only, not a video to import")
    m = FOLDER.fullmatch(folder)
    if m.group(1) and m.group(1) not in SONARRS:
        raise RuntimeError(f"The Sonarr named {m.group(1)} is no longer in Settings › Connections › Sonarr")
    with on_instance(SONARRS.get(m.group(1) or "")):
        import_into_sonarr(out, m.group(1) or "", int(m.group(2)), int(m.group(3)), int(m.group(4)))


def import_into_sonarr(out: Path, inst: str, tvdb: int, season: int, number: int) -> None:
    series = sonarr_get("series", tvdbId=tvdb)
    if not series:
        raise RuntimeError(f"Sonarr has no series with TVDB id {tvdb}")
    ep = next((e for e in sonarr_get("episode", seriesId=series[0]["id"]) if e["seasonNumber"] == season and e["episodeNumber"] == number), None)
    if not ep:
        raise RuntimeError(f"Sonarr has no S{season:02}E{number:02} for this series")
    ep["series"] = series[0]
    import_episode(ep, out, replace=True)
    for card in sorted(RUNS_DIR.glob(f"*-{tvdb}-S{season:02}E{number:02}.json"), reverse=True):
        c = json.loads(card.read_text())
        if c.get("instance", "") != inst:
            continue  # the same episode, for another Sonarr
        if c.get("outcome") in ("kept", "import"):  # its history line: imported after all
            by_hand = str(c.get("cause") or "").startswith("Download only")
            c.update(outcome="downloaded", detail="Imported by hand" if by_hand else "Imported anyway: it replaced the library's file")
            write_atomic(card, json.dumps(c))
        break
    if not videos_in(out):
        shutil.rmtree(out, ignore_errors=True)


def download_only(show: dict, config: dict) -> bool:
    """Downloaded but never imported: the series says so (true or false), else the settings."""
    own = show.get("download_only")
    return bool(own if own is not None else (config.get("settings") or {}).get("download_only"))


def waits_for_hand(tvdb: int, config: dict, inst: str = "") -> bool:
    """A series downloaded only: what waits of it is for an import by hand, never deleted on its own. For another
    Sonarr, its own After the download, when it has one."""
    show = (config.get("series") or {}).get(tvdb)
    if show and SONARRS.get(inst, {}).get("download_only") is not None:
        return bool(SONARRS[inst]["download_only"])
    return bool(show) and download_only(show, config)


def clean_leftovers(now: float | None = None) -> list[str]:
    """Delete what has waited longer than leftovers_days: a kept file nobody came back for. A download only
    series' episodes wait for an import by hand: kept."""
    days = float(SETTINGS.get("leftovers_days") or 0)
    if days <= 0:
        return []
    now, config = now or time.time(), read_file()
    gone = [l["folder"] for l in leftovers() if now - l["since"] > days * 86400 and not waits_for_hand(l["tvdbId"], config, l["instance"])]
    for folder in gone:
        shutil.rmtree(DOWNLOADS / folder, ignore_errors=True)
    return gone


sweep_lock = threading.Lock()


def automatic_episodes(config: dict) -> list[dict]:
    """What the automatic sync of the current Sonarr looks at: its missing episodes, the ones a service puts out
    before they air, and the ones a series' own schedule has air; Sonarr's own dates are set aside for the last."""
    now, plans = datetime.now(timezone.utc), broadcast_plans(config, fresh=True)
    dated = broadcast_dated(plans)
    own = lambda ep: ep["id"] in dated  # its own schedule dates it
    wanted = [ep for ep in missing_episodes() if not own(ep)]
    seen = {ep["id"] for ep in wanted}
    wanted += [ep for ep in early_episodes(config, now) if ep["id"] not in seen and not own(ep)]
    wanted += [ep for ep in broadcast_episodes(config, now - timedelta(days=AUTO_DAYS + 1), now + timedelta(days=EARLY_DAYS_MAX + 1), plans)
               if not ep.get("hasFile") and ep.get("monitored", True) and ep["series"].get("monitored", True)]
    return wanted


def main(episode_ids: list[int] | None = None, replace: bool = False, kind: str = "manual", numbering: dict | None = None,
         batch: str | None = None, sonarr: str = "", proxy: str = "", video: dict | None = None, audio: str = "",
         extra: dict | None = None) -> int:
    config = read_file()
    settings = config.get("notifications") or {}
    try:
        if episode_ids:  # picked by hand or a release burst: the per-episode lock is enough
            inst = SONARRS.get(sonarr) if sonarr else None  # picked in another Sonarr's episodes: its ids, its ladder
            if sonarr and not inst:
                raise RuntimeError(f"The Sonarr named {sonarr} is no longer in Settings › Connections › Sonarr")
            if unset_ladder(inst):
                raise RuntimeError(f"Choose a quality ladder for Sonarr {sonarr} in Settings › Connections › Sonarr first")
            with on_instance(inst):
                episodes = chosen_episodes(episode_ids)
                if batch and job_store().get_job(batch):
                    by_id = {ep["id"]: ep for ep in episodes}
                    episodes = [by_id[episode_id] for episode_id in episode_ids if episode_id in by_id]
                    for episode_id in dict.fromkeys(episode_ids):
                        if episode_id not in by_id and (child := durable_child(batch, episode_id, sonarr)):
                            job_store().fail_child(batch, child.id, jobs.FailureClassification("child", "title"))
                return sync(instance_config(inst, config) if inst else config, settings, episodes,
                            manual=True, replace=replace, kind=kind, numbering=numbering, batch=batch, proxy=proxy,
                            video=video, audio=audio, extra=extra)
        if not sweep_lock.acquire(blocking=False):  # one automatic sweep at a time
            print("A sync is already running, nothing to do.")
            return 0
        try:
            if not in_download_window():
                print("Outside the download window (Settings › Downloading › Automation): the sync waits for it.", flush=True)
                return 0
            try:  # the main Sonarr down: told once per cause, and the other Sonarrs still synced
                failed = sync(config, settings, automatic_episodes(config), kind="auto")
                instance_failed.pop("", None)
            except Exception as e:
                why = no_credentials(f"{type(e).__name__}: {e}")
                if instance_failed.get("") != why:  # the same cause at the next sync: told already
                    notify(settings, "error", "DownStream sync stopped", why)
                instance_failed[""] = why
                print(f"Sync stopped: {why}", flush=True)
                failed = 1
            for inst in list(SONARRS.values()):
                failed |= sync_instance(inst, config, settings)
            return failed
        finally:
            sweep_lock.release()
    except Exception as e:
        notify(settings, "error", "DownStream sync stopped", no_credentials(f"{type(e).__name__}: {e}"))
        raise


SAME_AS_SERIES = "series"  # another Sonarr's ladder chosen as each series' own; "" is none chosen yet


def unset_ladder(inst: dict | None) -> bool:
    """Another Sonarr whose ladder was never chosen: paused, so no 1080p copy lands in a 4K library by default."""
    return bool(inst) and not inst.get("quality_ladder")


def instance_config(inst: dict, config: dict) -> dict:
    """The config as another Sonarr downloads by: the same series, with its own ladder and After the download
    when it sets them (over the series' own: a 4K Sonarr wants 4K whatever the series says)."""
    ladder = inst.get("quality_ladder") or ""
    own = {**({"ladder": ladder} if ladder and ladder != SAME_AS_SERIES else {}),
           **({"download_only": bool(inst["download_only"])} if inst.get("download_only") is not None else {})}

    def for_series(v: dict) -> dict:  # options (dl and the service's) the series adds for that Sonarr's copies only
        per = (v.get("sonarrs") or {}).get(inst["name"]) or {}
        return {**v, **own, **{level: {**(v.get(level) or {}), **per[level]} for level in ("options", "service_options") if per.get(level)}}
    return {**config, "series": {k: for_series(v) for k, v in (config.get("series") or {}).items()}}


def off_in(inst: dict | None, show: dict) -> bool:
    """A series switched off for that Sonarr (None: the main one, main_off): its new episodes are not downloaded
    there, neither by the sync nor at its release time; episodes picked by hand still are."""
    if not inst:
        return bool(show.get("main_off"))
    return bool(((show.get("sonarrs") or {}).get(inst["name"]) or {}).get("off"))


instance_failed: dict[str, str] = {}  # another Sonarr's last sync failure, told once


def sync_instance(inst: dict, config: dict, settings: dict) -> int:
    """The automatic sync for another Sonarr: the new episodes it misses of the series set up here (by their TVDB
    id), downloaded and imported into it. Its own failure is told and ends nothing else."""
    if unset_ladder(inst):  # told once, then nothing downloads for it until a ladder is chosen
        if first_warning(f"sonarr-unset:{inst['name']}"):
            notify(settings, "warning", f"Sonarr {inst['name']} has no quality ladder chosen",
                   "Nothing is downloaded for it until you choose one in Settings › Connections › Sonarr: a ladder, Off, or Same as each series.")
        return 0
    with on_instance(inst):
        try:
            series = {k: v for k, v in (config.get("series") or {}).items() if not off_in(inst, v)}
            wanted = [ep for ep in automatic_episodes(config) if ep["series"].get("tvdbId") in series]
            failed = sync(instance_config(inst, config), settings, wanted, kind="auto")
            instance_failed.pop(inst["name"], None)
            return failed
        except Exception as e:
            why = no_credentials(f"{type(e).__name__}: {e}")
            if instance_failed.get(inst["name"]) != why:  # the same cause at the next sync: told already
                notify(settings, "error", f"Sonarr {inst['name']}: sync stopped", why)
            instance_failed[inst["name"]] = why
            return 1


# A series' numbering and file names: what a download's own numbering replaces, whole
NUMBERING = ("season_map", "season_offset", "season_offset_from", "episode_offset", "episode_map", "file_name", "join_parts", "parts", "episode_name")


def sync(config: dict, settings: dict, episodes, manual: bool = False, replace: bool = False, kind: str = "auto",
         numbering: dict | None = None, batch: str | None = None, proxy: str = "", video: dict | None = None, audio: str = "",
         extra: dict | None = None) -> int:
    series = config.get("series") or {}
    if numbering is not None:  # this download's own, in place of the series': the file keeps its own
        series = {k: {**{o: v for o, v in show.items() if o not in NUMBERING}, **numbering} for k, show in series.items()}
        config = {**config, "series": series}
    if proxy:  # this download's own proxy (provider:region), over the series' and its "no proxy"; the setup is untouched
        series = {k: {**show, "options": {**(show.get("options") or {}), "--proxy": proxy, "--no-proxy": False}}
                  for k, show in series.items()}
        config = {**config, "series": series}
    if video:  # this download's own codec and height ({vcodec, quality}), over the series' ladder; the setup is untouched
        series = {k: {**show, "asked_video": video} for k, show in series.items()}
        config = {**config, "series": series}
    if audio:  # this download's own audio language, asked first and accepted (download_request, accepted_audio)
        # replacing a file, only that language is accepted: the series' own after it would put its file back
        series = {k: {**show, "asked_audio": audio, **({"audio_accept": audio} if replace else {})} for k, show in series.items()}
        config = {**config, "series": series}
    if extra:  # a Retry's own options, over the series'; the setup is untouched
        series = {k: with_options(show, extra) for k, show in series.items()}
        config = {**config, "series": series}
    episodes = list(episodes)
    if kind in ("auto", "burst"):  # switched off for this Sonarr: none of its new episodes
        episodes = [ep for ep in episodes if not off_in(instance(), series.get(ep["series"]["tvdbId"]) or {})]
    # Episodes picked together are one job in Activity: their cards, and one output for them all
    # (a job's episode queued again once the job was over goes on in that same job)
    batch = batch or (f"{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}" if kind != "auto" and len(episodes) > 1 else None)
    job = {"episodes": episodes, "stubs": {}, "closed": False, "replace": replace,  # the rest: to pick it up after a restart
           "kind": kind, "sonarr": (instance() or {}).get("name", ""), "proxy": proxy, "video": video, "audio": audio,
           "numbering": numbering, "extra": extra}
    if kind != "auto":  # picked by hand: the ones after the first show as queued in Activity
        for ep in episodes:
            show = series.get(ep["series"]["tvdbId"]) or {}
            if show.get("service") and ep["id"] not in waiting:
                with jobs_lock:
                    waiting[ep["id"]] = job["stubs"][ep["id"]] = {**queued_card(ep, show, kind, batch, replace, proxy, video, audio),
                                                                  **({"paused": True} if batch in paused_jobs else {})}  # picked up paused
    if batch:
        number_job(batch, kind == "retry")  # its place for a download slot: the order it was picked in (#10), a retry first
        with jobs_lock, capacity_lock:
            reserved_starts.discard(batch)
            if batch not in running_jobs or extra is None:
                running_jobs[batch] = job  # a job's episode started again once it closed takes its place here
            batch_jobs.setdefault(batch, []).append(job)
    try:
        return run_episodes(config, settings, episodes, manual, replace, kind, batch, numbering, extra=extra)
    finally:
        with jobs_lock:
            for episode_id in job["stubs"]:
                waiting.pop(episode_id, None)
                unqueued.discard((batch, episode_id))
        with jobs_lock:
            others = [j for j in batch_jobs.pop(batch, []) if j is not job] if batch else []
            last = not others
            if batch and others:
                batch_jobs[batch] = others
            with capacity_lock:
                if batch and running_jobs.get(batch) is job:
                    if others:
                        running_jobs[batch] = others[-1]
                    else:
                        running_jobs.pop(batch)
            durable = job_store().get_job(batch) if batch and last else None
            active = durable and durable.state in jobs.ACTIVE_JOB_STATES
            if batch and last and not active:
                paused_jobs.discard(batch)
                job_options.pop(batch, None)
            if last:  # the job is over: its slot goes to the next pick in line (#10); not while another sync of it runs,
                release_job(batch, keep_place=bool(active) or pause_all_active)


def durable_work_pending(batch: str | None, episode_id: int, sonarr: str | None) -> bool:
    child = durable_child(batch, episode_id, sonarr)
    return child is not None and child.state in jobs.ACTIVE_CHILD_STATES


def await_job_resume(run: EpisodeRun, batch: str) -> bool:
    with slots:
        slots.wait_for(lambda: run.id in stop_waiting or (not pause_all_active and batch not in paused_jobs))
        stopped = run.id in stop_waiting
    child = run.durable_child()
    return not stopped and bool(child and child.state in jobs.ACTIVE_CHILD_STATES)


def wait_for_attempt(run: EpisodeRun, batch: str, child: jobs.JobChild, backend_name: str) -> jobs.AttemptObservation | None:
    while (observed := probe_attempt(child, backend_name)).status == "unreachable":
        if child.attempt_job_id:
            run.card["unconfirmed_job"] = {"backend": backend_name, "job_id": child.attempt_job_id}
        pause_job(batch, True)
        run.save()
        if not await_job_resume(run, batch):
            return None
    return observed


def reconcile_pending_submission(run: EpisodeRun, batch: str, child: jobs.JobChild, submission: jobs.Submission) -> str | None:
    observed = recover_submission(submission, child)
    if observed.status == "unreachable":
        raise PendingSubmissionUnreachable(batch)
    store = job_store()
    if observed.attempt_id:
        store.start_child_attempt(batch, child.id, observed.attempt_id, backend=submission.backend)
        run.card["backend"] = submission.backend
    else:
        store.set_child_submission(batch, child.id, None)
    return observed.attempt_id


def resume_durable_attempt(run: EpisodeRun, batch: str, child: jobs.JobChild,
                           backend_name: str) -> Literal["submit", "finished", "downloaded"]:
    observed = wait_for_attempt(run, batch, child, backend_name)
    if observed is None:
        run.finish("stopped")
        return "finished"
    store = job_store()
    updated = store.reconcile_child_attempt(batch, child.id, child.attempt_job_id, observed)
    current_child = next(item for item in updated.children if item.id == child.id)
    run.card.pop("unconfirmed_job", None)
    if current_child.state == "failed":
        if current_child.failure_scope == "shared" and updated.state in jobs.ACTIVE_JOB_STATES:
            pause_job(batch, True)
        run.finish("failed", "Download interrupted" if current_child.interruption_count else "Download failed",
                   auth_failed=bool(current_child.failure and current_child.failure.code == "provider_access"))
        return "finished"
    if current_child.state in jobs.TERMINAL_CHILD_STATES:
        run.finish("stopped")
        return "finished"
    if not current_child.attempt_job_id:
        if await_job_resume(run, batch):
            return "submit"
        run.finish("stopped")
        return "finished"
    run.card.update(backend=backend_name, job_id=current_child.attempt_job_id)
    try:
        files = run_job_retrying({}, run, job_id=current_child.attempt_job_id)
        if run.card.get("childId") and files:
            run.card["output_files"] = files
    except ResubmitAdoptedAttempt:
        if await_job_resume(run, batch):
            return "submit"
        run.finish("stopped")
        return "finished"
    except JobFailed as error:
        if error.status == "cancelled":
            run.finish("stopped")
        else:
            cause = no_credentials(error.cause)
            run.say(no_credentials(error))
            run.failure_code = "FILES_REFUSED" if FILES_REFUSED.search(cause) else error.error_code
            run.finish("failed", cause, "See the run log in Activity for details.", auth_failed=run.failure_code == "AUTH_FAILED")
        return "finished"
    return "downloaded"


NON_VIDEO_FLAGS = ("--audio-only", "--subs-only", "--chapters-only", "--no-video")


def _reported_direct_output(files: list[str], out: Path, remote: str, *, require_video: bool = True) -> bool:
    if not files:
        return False
    found_video = False
    for filename in files:
        name = filename.replace("\\", "/")
        prefix = remote.replace("\\", "/").rstrip("/") + "/"
        path = out / (name.removeprefix(prefix) if name.startswith(prefix) else name)
        if ".." in path.parts or not path.resolve().is_relative_to(out) or not path.is_file():
            return False
        found_video |= path.suffix.lower() in VIDEO
    return found_video if require_video else True


def _prepare_direct_output(run: EpisodeRun, request: jobs.NormalizedJobRequest) -> Path:
    path = request.effective_options["output_dir"]
    run.failure_stage = "output_path"
    if not isinstance(path, str):
        raise jobs.DirectRequestValidationError("Missing output path")
    out = jobs.direct_output_path(path, DOWNLOADS)
    run.direct_output_dir = out
    out.mkdir(parents=True, exist_ok=True)
    run.failure_stage = ""
    return out


def _submit_direct(run: EpisodeRun, request: jobs.NormalizedJobRequest, child: jobs.JobChild,
                   out: Path, backend: Unshackle, *, require_video: bool) -> None:
    if problem := free_space_problem():
        run.failure_stage = "storage"
        raise JobFailed(problem)
    effective = request.runtime_options()
    dl, own = effective["options"], effective["service_options"]
    assert isinstance(dl, dict) and isinstance(own, dict) and request.service
    if "--cdm" not in dl and dl.get("--remote") is not True and (problem := no_cdm(request.service, backend=backend)):
        run.failure_stage = "cdm"
        raise JobFailed(problem)
    remote = seen_by("unshackle_downloads", out, backend.settings)
    payload = {options.name_of(k): v for k, v in dl.items()}
    payload.update(service=request.service, title_id=request.title_id, output_dir=remote,
                   service_params={options.name_of(k): v for k, v in own.items()})
    if child.request.selector:
        payload["wanted"] = [child.request.selector]
    run.card["command"] = options.command_line(payload)
    run.save()
    files = run_job_retrying(payload, run)
    if not _reported_direct_output(files, out, remote, require_video=require_video):
        raise JobFailed("Unshackle completed without reported output" if not files
                        else "Unshackle reported no expected file in the output directory")


def run_direct_child(job: jobs.DownstreamJob, child: jobs.JobChild) -> None:
    request, batch = job.request, job.id
    service = request.service
    assert service and request.title_id
    run = EpisodeRun({}, {"service": service}, "direct", batch=batch, direct_child=child)
    try:
        dl = request.runtime_options()["options"]
        require_video = not (isinstance(dl, dict) and any(dl.get(flag) for flag in NON_VIDEO_FLAGS))
        if child.attempt_job_id or child.submission:
            backend = backend_named(child.submission.backend if child.submission else child.attempt_backend)
            run.card["backend"] = backend.name
            recovered = resume_durable_attempt(run, batch, child, backend.name)
            if recovered == "finished":
                return
            out = _prepare_direct_output(run, request)
            if recovered == "downloaded":
                remote = seen_by("unshackle_downloads", out, backend.settings)
                if not _reported_direct_output(run.card.get("output_files") or [], out, remote, require_video=require_video):
                    raise JobFailed("Unshackle completed without output")
                run.finish("downloaded")
                return
        else:
            out = _prepare_direct_output(run, request)
            backend = backend_for(service)
            run.card["backend"] = backend.name
        _submit_direct(run, request, child, out, backend, require_video=require_video)
        run.finish("downloaded")
    except (JobFailed, OSError, UnshackleError, ValueError) as error:
        run.failure_code = getattr(error, "error_code", "")
        if getattr(error, "proxy_down", False):
            run.failure_code = "INVALID_PROXY"
        run.finish("stopped" if getattr(error, "status", "") == "cancelled" else "failed",
                   getattr(error, "cause", str(error)), auth_failed=run.failure_code == "AUTH_FAILED")


def start_direct_worker(batch: str) -> threading.Thread | None:
    store = job_store()
    worker: dict = {"kind": "direct", "episodes": [], "stubs": {}, "closed": False}

    def release() -> None:
        with capacity_lock:
            running_jobs.pop(batch, None)
        batch_jobs.pop(batch, None)
        job = store.get_job(batch)
        active = bool(job and job.state in jobs.ACTIVE_JOB_STATES)
        if not active:
            paused_jobs.discard(batch)
        release_job(batch, keep_place=active and (batch in paused_jobs or pause_all_active))

    def work() -> None:
        try:
            while True:
                with jobs_lock:
                    job = store.get_job(batch)
                    if not job or job.state not in jobs.ACTIVE_JOB_STATES:
                        release()
                        return
                    held = job.state == "paused" or pause_all_active or batch in paused_jobs
                    child = next((c for c in job.children if c.state in jobs.ACTIVE_CHILD_STATES and
                                  (not held or c.attempt_job_id or c.submission)), None)
                    if child is None:
                        release()
                        return
                run_direct_child(job, child)
        except Exception as error:
            try:
                pause_job(batch, True)
            finally:
                with jobs_lock:
                    release()
            print(f"Direct job paused: {no_credentials(error)}", flush=True)

    with jobs_lock:
        if batch in running_jobs:
            return None
        number_job(batch)
        with capacity_lock:
            reserved_starts.discard(batch)
            running_jobs[batch] = worker
        batch_jobs[batch] = [worker]
        thread = threading.Thread(target=work, daemon=True)
        try:
            thread.start()
        except RuntimeError:
            release()
            raise
        return thread


def run_episodes(config: dict, settings: dict, episodes: list, manual: bool, replace: bool, kind: str, batch: str | None = None,
                 numbering: dict | None = None, extra: dict | None = None) -> int:
    series = config.get("series") or {}
    failures, started = 0, time.monotonic()

    def finish(run: EpisodeRun, ep: dict, show: dict, out: Path, label: str, sxxeyy: str) -> None:
        """What follows a download: parts joined, the file named, its audio checked, Sonarr's import."""
        nonlocal failures
        if kind in ("auto", "burst"):  # a click says nothing of when it came out
            if not instance():  # the release time is learnt once, from the main Sonarr's tries
                note_availability(ep, out, True, parse_time(run.card["started"]))
                learn_release(ep, show, settings)
        try:
            def on_step(step: str, parts: int) -> None:
                run.card["parts"] = parts
                run.step(step)

            finalize(
                out,
                sxxeyy,
                show.get("file_name") or ep["series"]["title"],
                show.get("join_parts", True),
                show.get("episode_name") or "joined",
                on_step,
                bool(show.get("programmes")),
            )
            check_audio(out, accepted_audio(show, config, ep.get("series")), replace and bool(show.get("asked_audio") and ep.get("hasFile")))
            check_subs(out, accepted_subs(show, config))
            lacking = lacks_preferred(out, show, config)  # read now: Sonarr moves the file away
            run.card["size"] = sum(f.stat().st_size for f in videos_in(out))  # for the job's sum
            if download_only(show, config):
                where = seen_by("sonarr_downloads", out)
                run.say(f"{label}: downloaded but not imported (download only). It waits in {where}")
                run.step("done")
                run.finish("kept", "Download only: not imported", f"The download waits in {where}")
                after_download(ep, show, run, [f"{where}/{f.relative_to(out).as_posix()}" for f in videos_in(out)], False)
                notify_series(show, settings, "success", f"Downloaded, not imported: {label}",
                       f"Download only: the file waits in {where}. Import or delete it in Activity, Waiting in downloads.",
                       batch=batch, details=episode_details(ep, show, run))
                return
            run.step("importing")
            import_episode(ep, out, replace)
        except Kept as e:
            # Deliberate: the library keeps its better (or equal) file; ours waits in the downloads folder.
            run.say(f"{label}: not imported, the library keeps its file: {e}")
            run.finish("kept", f"Not better: {e}", f"The download waits in {seen_by('sonarr_downloads', out)}")
            notify_series(show, settings, "warning", f"Kept the existing file: {label}",
                   f"Not better: {e}.\nThe new download is in {seen_by('sonarr_downloads', out)}; delete it or import it by hand.", batch=batch)
            return
        except (RuntimeError, subprocess.CalledProcessError, requests.RequestException) as e:
            # The files stay in the downloads folder: nothing is imported, nothing is downloaded again.
            if run.card.get("step") == "importing":  # downloaded whole, only Sonarr's import failed: an import is what's left
                run.say(f"{label}: {e}")       # to do, not a download (by mj23au, #10)
                where = seen_by("sonarr_downloads", out)
                run.finish("import", str(e), f"Downloaded; Sonarr didn't import it. Import it from Waiting in downloads: {where}")
                notify_series(show, settings, "warning", f"Import needed: {label}",
                              f"Downloaded, but Sonarr didn't import it: {e}\nImport it from Activity, Waiting in downloads ({where}).", batch=batch)
                return
            with counted:
                failures += 1
            run.say(f"{label}: {e}")
            run.finish("failed", str(e), f"The files are in {seen_by('sonarr_downloads', out)}")
            notify_series(show, settings, "error", f"Not imported: {label}", f"{e}\nThe files are in {seen_by('sonarr_downloads', out)}.", batch=batch)
            return
        if not videos_in(out):
            shutil.rmtree(out, ignore_errors=True)  # Sonarr moved the file: nothing left to keep
        if not instance():  # the daily check asks the main Sonarr: another one's episodes are not its
            note_upgrade(ep, show, run.card.get("serviceEpisode") or sxxeyy, lacking)
        if lacking:
            run.say(f"{label}: no {lacking} audio yet. The service is checked once a day, and the episode is downloaded again when it comes")
        run.say(f"{label}: downloaded and imported by Sonarr")
        run.step("done")
        imported_at[(instance() or {}).get("name", ""), ep["id"]] = time.monotonic()
        run.finish("downloaded", "", "Imported by Sonarr")
        after_download(ep, show, run, [], True)
        finale = FINALES.get(str(ep.get("finaleType") or ""), "")  # the end of a season or of the series: said
        notify_series(show, settings, "success", f"Downloaded: {label}{f' · {finale}' if finale else ''}", "Imported by Sonarr.",
                      batch=batch, details=episode_details(ep, show, run))

    for_instance = instance()  # the finishing thread imports into the same Sonarr

    def finishing_loop() -> None:
        """One episode at a time, in the order they were downloaded, while the next ones download."""
        nonlocal failures
        _instance.on = for_instance
        while (job := finishing.get()) is not None:
            run, lock = job[0], job[-1]
            current.run = run
            try:
                finish(*job[:-1])
            except Exception as e:  # never leave the next ones unfinished
                with counted:
                    failures += 1
                if not run.card.get("ended"):
                    run.say(f"{job[4]}: {type(e).__name__}: {e}")
                    run.finish("failed", f"{type(e).__name__}: {e}")
                    notify_series(job[2], settings, "error", f"Not imported: {job[4]}", f"{type(e).__name__}: {e}\nThe files are in {seen_by('sonarr_downloads', job[3])}.", batch=batch)
            finally:
                lock.__exit__(None, None, None)

    finishing: queue.Queue = queue.Queue()
    counted = threading.Lock()  # failures, counted by both
    finisher = threading.Thread(target=finishing_loop, daemon=True)
    finisher.start()

    try:
        for ep in job_episodes(episodes, batch):
            with jobs_lock:  # its turn; add_to_job must not slip in between
                if (waiting.get(ep["id"]) or {}).get("batch") == batch:  # its own stub, never another job's
                    waiting.pop(ep["id"], None)
                taken_out = (batch, ep["id"]) in unqueued
                unqueued.discard((batch, ep["id"]))
            if taken_out:
                continue  # taken out of the queue
            durable = durable_child(batch, ep["id"], (instance() or {}).get("name"))
            if durable and durable.state in jobs.TERMINAL_CHILD_STATES:
                continue
            show = series.get(ep["series"]["tvdbId"])
            if not show or not show.get("service") or not (show.get("title") or show.get("programmes")):
                if batch and durable:
                    job_store().fail_child(batch, durable.id, jobs.FailureClassification("child", "title"))
                continue  # separate programmes need no series URL: each episode finds its own
            if not manual and not wanted_automatically(show, ep, datetime.now(timezone.utc)):
                continue
            # its numbering may now name other episodes: held unless picked by hand (a release burst is automatic)
            if (not manual or kind == "burst") and (why := order_changed(show, ep["series"])):
                if kind == "burst":
                    now_s = time.time()
                    with held_lock:  # syncs of other Sonarrs note theirs at the same time
                        for stale in [k for k, at in held_bursts.items() if now_s - at > 86400]:  # a day on: long over
                            del held_bursts[stale]
                        held_bursts[((instance() or {}).get("name", ""), ep["id"])] = now_s
                if first_warning(f"order:{ep['series']['tvdbId']}:{ep['series'].get('seasonType')}"):
                    notify_series(show, settings, "warning", f"Episode order changed: {ep['series']['title']}",
                                  f"{why}. New episodes of this series are not downloaded until you check its numbering in DownStream.")
                continue
            show = season_page(show, ep["seasonNumber"])  # a season on a page of its own downloads from there
            show = with_options(show, extra) if extra is not None else with_job_options(show, batch)  # retry's own options or job options, over the series' own

            sxxeyy = f"S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}"
            service_sxxeyy = sxxeyy if show.get("programmes") else service_episode(show, ep["seasonNumber"], ep["episodeNumber"])
            label = f"{ep['series']['title']} {sxxeyy}" + (f" ({instance()['name']})" if instance() else "")
            if not service_sxxeyy:
                if batch and durable:
                    job_store().fail_child(batch, durable.id, jobs.FailureClassification("child", "title"))
                continue  # the episode offset puts it before the service's first episode
            out = episode_folder(ep)
            if out.is_symlink():  # a link named like ours (another writer of the shared folder): never downloaded through,
                out.unlink(missing_ok=True)  # never taken for one that waits; the link alone goes, not its target (#117)
                print(f"{label}: {out.name} in the downloads folder was a link, removed", flush=True)
            if out.exists() and not (out / AUDIO_ADD).is_file() and videos_in(out) and not durable:
                print(f"{label}: already in the downloads folder ({out.name}), waiting for Sonarr to import it")
                with episode_lock(out) as mine:
                    if manual and mine:  # asked for by hand: say why nothing happens, not a silent skip
                        run = EpisodeRun(ep, show, kind, service_sxxeyy, batch)
                        run.say(f"{label}: a download already waits in {seen_by('sonarr_downloads', out)}")
                        run.finish("failed", "A download of this episode already waits in the downloads folder",
                                   "Import it or delete it in Activity, Waiting in downloads, then try again")
                continue

            lock = episode_lock(out, wait_until=lambda: durable_work_pending(batch, ep["id"], (instance() or {}).get("name"))) if durable else episode_lock(out)
            if not lock.__enter__():
                lock.__exit__(None, None, None)
                print(f"{label}: already being downloaded by another run")
                continue
            handed, run = False, None
            try:
                if imported_at.get(((instance() or {}).get("name", ""), ep["id"]), 0) > started and not replace:  # a release burst got it since the list was made
                    print(f"{label}: imported meanwhile, nothing to download")
                    if batch and durable:
                        job_store().complete_child(batch, durable.id)
                    continue
                observing = bool(durable and (durable.attempt_job_id or durable.submission))
                if not observing:
                    clear_marked_audio_folder(out)
                if durable and not observing and out.exists() and videos_in(out):
                    run = EpisodeRun(ep, show, kind, service_sxxeyy, batch)
                    run.say(f"{label}: a download already waits in {seen_by('sonarr_downloads', out)}")
                    run.finish("failed", "A download of this episode already waits in the downloads folder",
                               "Import it or delete it in Activity, Waiting in downloads, then try again")
                    continue
                if not observing and (full := free_space_problem()):
                    print(f"{label}: {full}", flush=True)
                    if manual:
                        run = EpisodeRun(ep, show, kind, service_sxxeyy, batch)
                        run.failure_stage = "storage"
                        run.finish("failed", full, "Make room in the downloads folder, or lower the room kept free in Settings")
                    continue
                if not observing and (full := library_space_problem(ep["series"])):
                    print(f"{label}: {full}", flush=True)
                    if manual:
                        run = EpisodeRun(ep, show, kind, service_sxxeyy, batch)
                        run.failure_stage = "storage"
                        run.finish("failed", full, "Make room in the library, or lower the room kept free in Settings")
                    continue
                run = EpisodeRun(ep, show, kind, service_sxxeyy, batch)
                if numbering is not None:  # this download's own numbering: a retry asks the service the same again
                    run.card["numbering"] = numbering
                if replace:  # Replace anyway: a retry, or the episode queued again, replaces too
                    run.card["replace"] = True
                if numbering is not None or replace:
                    run.save()
                if batch and durable and observing:
                    backend_name = durable.attempt_backend
                    if backend_name is None:
                        backend_name = durable.submission.backend if durable.submission else backend_for(show["service"], config).name
                    outcome = resume_durable_attempt(run, batch, durable, backend_name)
                    if outcome == "downloaded":
                        if videos_in(out):
                            finish(run, ep, show, out, label, sxxeyy)
                        else:
                            run.finish("unavailable", f"Not on {show['service']} yet")
                    if outcome != "submit":
                        continue
                    if out.exists() and not videos_in(out):
                        shutil.rmtree(out, ignore_errors=True)
                elif batch and durable and not await_job_resume(run, batch):
                    run.finish("stopped")
                    continue
                if show.get("programmes"):  # each episode its own programme: found by its title, or its pasted URL (#17)
                    run.card["backend"] = backend_for(show["service"], config).name
                    run.save()
                    try:
                        match = programme_for(show, ep, config, manual)
                    except Unmatched as e:
                        run.say(f"{label}: {e}, not downloaded")
                        run.card["notOn"] = show["service"]  # aired, just not found there: not "not out yet"
                        run.finish("unavailable", str(e))
                        if first_warning(f"{out.name}:programme"):
                            notify_series(show, settings, "warning", f"No programme found yet: {label}",
                                          f"{e}.\nIt is looked for again once a day.", batch=batch)
                        continue
                    except (UnshackleError, requests.RequestException) as e:
                        run.say(f"{label}: looking for its programme on {show['service']}: {e}")
                        run.failure_code = getattr(e, "error_code", "")
                        run.finish(
                            "failed",
                            f"Looking for its programme on {show['service']}: {e}",
                            auth_failed=getattr(e, "error_code", "") == "AUTH_FAILED",
                        )
                        continue
                    show = {**show, "title": match["title"]}  # this episode's own programme, for this download only
                    service_sxxeyy = match["code"]
                    run.card["serviceEpisode"] = service_sxxeyy
                    run.say(f"{label}: matched to {match['name']} on {show['service']} (by {match['how']})")
                on_service = f" as {service_sxxeyy}" if service_sxxeyy != sxxeyy else ""
                run.say(f"{label}: downloading from {show['service']}{on_service}")
                wanted_langs = {"audio": accepted_audio(show, config, ep.get("series")) if show.get("audio_accept") or (config.get("settings") or {}).get("audio_accept") else [],
                                "subtitles": accepted_subs(show, config)}

                def no_language(e: "Missing") -> None:
                    """Out, but in none of the languages accepted: not downloaded, tried again like an episode not out yet."""
                    langs, found = " or ".join(e.accepted), ", ".join(sorted(e.found)) or "none"
                    if e.kind == "audio":  # whole sentences, each its own: they are translated as they are
                        why, title = f"No {langs} audio on {show['service']} yet (it has {found})", f"No {langs} audio yet: {label}"
                    else:
                        why, title = f"No {langs} subtitles on {show['service']} yet (it has {found})", f"No {langs} subtitles yet: {label}"
                    run.say(f"{label}: {why}, not downloaded")
                    run.finish("unavailable", why)
                    if first_warning(f"{out.name}:{e.kind}"):
                        notify_series(show, settings, "warning", title,
                               f"{why}. The episode is tried again at each sync, and downloaded when one is there.", batch=batch, details=episode_details(ep, show))

                def ask(wanted: str, profile: str = "", use: dict | None = None) -> None:
                    use = use or show  # the series as it downloads: its own service, or its fallback
                    backend = backend_for(use["service"], config)
                    run.card["backend"] = backend.name
                    try:
                        # saved before anything below can end the attempt: a Retry of it asks the same again
                        if use.get("asked_video"):
                            run.card["video_override"] = use["asked_video"]
                        if use.get("asked_audio"):
                            run.card["audio_override"] = use["asked_audio"]
                        request = download_request(use, config, wanted, out, backend)
                        if profile:  # a fallback profile, its login refused with the series' own
                            request["profile"] = profile
                        if any(wanted_langs.values()) and (
                            tracks := tracks_on_service(use, config, request, backend)
                        ) is not None:
                            for kind, accepted in wanted_langs.items():
                                if accepted and not speaks(tracks[kind], accepted):
                                    raise Missing(kind, accepted, tracks[kind])
                        if (
                            apply_ladder(use, config, request, backend)
                            and use is show
                            and ep.get("id")
                            and not use.get("asked_video")
                        ):
                            note_download_answer(ep["id"], show, config)  # its best now: Upgrades needn't ask again soon
                        asked = {k: v for k, v in request.items() if k not in ("service", "title_id", "wanted", "output_dir", "debug")}
                        trace(f"asking for {request['service']} {request['title_id']} {wanted}, into {request['output_dir']}")
                        trace("options: " + (", ".join(f"{k}={options.HIDDEN.sub('//***@', str(v))}" for k, v in asked.items()) or "none"))  # no proxy password in the log
                        run.card["setup"] = setup_of(request, backend)
                        run.save()  # serve's run_job hands this to Activity, whose Stop action cancels it
                        run_job_retrying(request, run)
                    except Missing:
                        run.observe_authentication(use["service"], backend.name, "validated")
                        raise
                    except (JobFailed, UnshackleError, ValueError) as error:
                        if getattr(error, "error_code", "") == "AUTH_FAILED":
                            run.observe_authentication(use["service"], backend.name, "needs_user_action")
                        raise
                    run.observe_authentication(use["service"], backend.name, "validated")

                missed = None  # its own service has it in none of the languages accepted: the fallback's turn
                asked_from = show  # the service last asked, its own or its fallback: a sign-in retry asks it again
                error = cause = None  # this episode's own: the login-fallback check below must never see the last one's
                error_code = ""
                try:
                  try:
                    # Its number on the service may hold another episode (a same-named series elsewhere, seasons
                    # numbered apart): its title says so before anything is downloaded
                    if numbering is None and not show.get("programmes") and int(show.get("parts") or 0) <= 1 and sxxeyy not in (show.get("episode_map") or {}) \
                            and (wrong := wrong_number(show, ep, service_sxxeyy, run)) is not None:
                        if not wrong:
                            why = f"{service_sxxeyy} on {show['service']} is another episode, by its title"
                            run.say(f"{label}: {why}, not downloaded")
                            tell_failure(run, why, lambda: notify_series(show, settings, "error", f"Failed: {label}", f"{why}.\nCheck its Numbering, then try again.",
                                                                  batch=batch))
                            with counted:
                                failures += 1
                            run.finish("failed", why, "Check this series' Numbering (its episode table), then try again")
                            continue
                        how = "its absolute number" if wrong.get("match") == "absolute" else "its title"
                        what = f"not listed on {show['service']} as {service_sxxeyy}" if wrong.get("unlisted") else f"{service_sxxeyy} on {show['service']} is a different episode"
                        run.say(f"{label}: {what}; found by {how} as {wrong['service']} instead")
                        own = {k: show[k] for k in NUMBERING if k in show}  # a retry asks the same again
                        run.card.update(serviceEpisode=wrong["service"],
                                        numbering={**own, "episode_map": {**(own.get("episode_map") or {}), sxxeyy: wrong["service"]}})
                        service_sxxeyy = wrong["service"]
                    ask(service_sxxeyy)
                    # Nothing under its number: the service may have it under another, found by its title
                    if not videos_in(out) and int(show.get("parts") or 0) <= 1 and (found := by_title(show, ep, service_sxxeyy, run)):
                        other = found["service"]
                        how = "its absolute number" if found.get("match") == "absolute" else "its title"
                        run.say(f"{label}: not on {show['service']} as {service_sxxeyy}, found by {how} as {other}")
                        service_sxxeyy = other
                        own = {k: show[k] for k in NUMBERING if k in show}  # a retry asks the same again
                        run.card.update(serviceEpisode=other, numbering={**own, "episode_map": {**(own.get("episode_map") or {}), sxxeyy: other}})
                        ask(other)
                  except Missing as e:
                    if not fallback_show(show):
                        raise
                    missed = e
                  # Nothing on its own service (or not in a language accepted): its fallback service, when it has one,
                  # with its own URL and numbering
                  if not videos_in(out) and (alt := fallback_show(show)) and (alt_sxxeyy := service_episode(alt, ep["seasonNumber"], ep["episodeNumber"])):
                    if missed:
                        run.say(f"{label}: no accepted language on {show['service']}, trying {alt['service']} as {alt_sxxeyy}")
                    else:
                        run.say(f"{label}: not on {show['service']}, trying {alt['service']} as {alt_sxxeyy}")
                    run.card.update(service=alt["service"], serviceEpisode=alt_sxxeyy, fallback=show["service"])
                    service_sxxeyy, asked_from = alt_sxxeyy, alt
                    ask(alt_sxxeyy, use=alt)
                    missed = None
                  elif missed:
                    raise missed
                except Missing as e:
                    no_language(e)
                    continue
                except JobFailed as e:
                    if e.status == "cancelled":  # stopped from Activity: not a failure, nothing to import
                        shutil.rmtree(out, ignore_errors=True)
                        run.say(f"\r\n{label}: stopped")
                        run.finish("stopped")
                        continue
                    error, cause, error_code = no_credentials(e), no_credentials(e.cause), e.error_code
                except (UnshackleError, ValueError) as e:
                    error = cause = no_credentials(e)
                    error_code = getattr(e, "error_code", "")

                if error and batch and PROXY_DOWN.search(cause or "") and batch not in paused_jobs:
                    # the proxy failed on every try: its job waits for it to be fixed instead of failing all the rest
                    pause_job(batch, True)
                    run.say(f"\r\n\x1b[33m{label}: the proxy failed {PROXY_RETRIES + 1} times: the job is paused. Resume it once the proxy works\x1b[0m")
                    notify(settings, "warning", f"Job paused: the proxy failed ({ep['series']['title']})",
                           f"{cause[:200]}\nFix the proxy, then resume the job in Activity and retry this episode.")

                # Its login refused and nothing came: the series' fallback profiles, in their order, until one logs in
                stopped = waits = False
                authentication_failed = error_code == "AUTH_FAILED"
                profiles = (fallback_profiles(asked_from, config)
                            if error and not (durable and durable.interruption_count)
                            and login_failure(cause or "") and not PROXY_DOWN.search(cause or "") and not videos_in(out) else [])
                for profile in profiles:
                    run.say(f"{label}: {asked_from['service']} refused the sign-in, trying the profile {profile}")
                    try:
                        ask(service_sxxeyy, profile, use=asked_from)
                        error = cause = None
                        error_code = ""
                        authentication_failed = False
                        run.card["profile"] = profile
                        run.say(f"{label}: signed in with the profile {profile}")
                        break
                    except Missing as e:  # logged in: the episode has none of the languages accepted yet
                        authentication_failed = False
                        no_language(e)
                        waits = True
                        break
                    except JobFailed as e:
                        if e.status == "cancelled":
                            stopped = True
                            break
                        error, cause, error_code = no_credentials(e), no_credentials(e.cause), e.error_code
                        authentication_failed = authentication_failed or error_code == "AUTH_FAILED"
                    except (UnshackleError, ValueError) as e:
                        error = cause = no_credentials(e)
                        error_code = getattr(e, "error_code", "")
                        authentication_failed = authentication_failed or error_code == "AUTH_FAILED"
                    if not login_failure(cause or ""):
                        break  # another failure than a login: another profile would not help
                if error:
                    run.failure_code = "FILES_REFUSED" if FILES_REFUSED.search(cause or "") else error_code
                if waits:
                    continue
                if stopped:
                    shutil.rmtree(out, ignore_errors=True)
                    run.say(f"\r\n{label}: stopped")
                    run.finish("stopped")
                    continue

                # A series whose episodes come in parts: one part out of two is not the episode.
                # Nothing is imported, and it is tried again like an episode not out yet.
                missing = ""
                expected = int(show.get("parts") or 0)
                if expected > 1 and "." not in service_sxxeyy and videos_in(out):
                    if (found := parts_in(out)) < expected:
                        missing = f" ({found} of {expected} parts)"
                        run.say(f"{label}: {found} of {expected} parts on {show['service']}, waiting for the rest")
                        shutil.rmtree(out, ignore_errors=True)

                if error and any(PART.search(f.name) for f in videos_in(out)):
                    # some parts came, the rest failed: never imported as the whole episode, kept aside
                    with counted:
                        failures += 1
                    where = seen_by("sonarr_downloads", out)
                    run.say(f"\r\n\x1b[31m{label}: Unshackle FAILED after {parts_in(out)} part(s)\x1b[0m\n{error}".replace("\n", "\r\n"))
                    tell_failure(run, cause, lambda: notify_series(show, settings, "error", f"Failed: {label}", f"{cause[:1500]}\nThe parts that came are in {where}.", batch=batch, details=episode_details(ep, show)))
                    run.finish("failed", cause, f"The parts that came are in {where}", auth_failed=authentication_failed)
                    continue
                if not videos_in(out):
                    shutil.rmtree(out, ignore_errors=True)
                    if error:
                        with counted:
                            failures += 1
                        run.say(f"\r\n\x1b[31m{label}: Unshackle FAILED\x1b[0m\n{error}".replace("\n", "\r\n"))
                        if FILES_REFUSED.search(cause):
                            hint = f"{show['service']} refused the video files: they must come from its country. Remove --no-proxy-download, or set --proxy-download."
                            tell_failure(run, cause, lambda: notify_series(show, settings, "error", f"Failed: {label}", f"{hint}\n{cause[:1200]}", batch=batch, details=episode_details(ep, show)))
                            run.finish("failed", cause, hint)
                        elif login_failure(cause):
                            hint = f"{asked_from['service']} refused Unshackle: its cookies may have expired. Update them in Settings › Services & Devices › Services."
                            tell_failure(run, cause, lambda: notify_series(show, settings, "error", f"Sign-in failed on {asked_from['service']}: {label}", f"{hint}\n{cause[:1200]}", batch=batch))
                            run.finish("failed", cause, hint, auth_failed=authentication_failed)
                        else:
                            tell_failure(run, cause, lambda: notify_series(show, settings, "error", f"Failed: {label}", f"{cause[:1500]}\nThe history in Activity has Unshackle's full output.", batch=batch, details=episode_details(ep, show)))
                            run.finish("failed", cause, auth_failed=authentication_failed)
                    else:
                        run.say(f"{label}: not on {show['service']} yet{missing}")
                        run.finish("unavailable", f"Not on {show['service']} yet{missing}")
                        if not instance():
                            note_availability(ep, out, False, datetime.now(timezone.utc))
                        aired = ep.get("airDateUtc")
                        if LATE_AFTER and aired and datetime.now(timezone.utc) - parse_time(aired) > LATE_AFTER and first_warning(out.name):
                            notify_series(show, settings, "warning", f"Still unavailable: {label}", f"Aired {aired[:10]}, still not on {show['service']}{missing}.", batch=batch, details=episode_details(ep, show))
                    continue

                # Downloaded: the rest (parts, name, audio, Sonarr) goes on aside, the next download starts now
                if durable:
                    finish(run, ep, show, out, label, sxxeyy)
                else:
                    finishing.put((run, ep, show, out, label, sxxeyy, lock))
                    handed = True
                    current.run = None
            except Exception as e:  # never a run left "running", nor the rest of the job dropped
                with counted:
                    failures += 1
                print(f"{label}: {type(e).__name__}: {e}", flush=True)
                if run and not run.card.get("ended"):
                    run.failure_code = getattr(e, "error_code", "")
                    run.finish("failed", f"{type(e).__name__}: {e}")
                notify_series(show, settings, "error", f"Failed: {label}", f"{type(e).__name__}: {e}", batch=batch)
            finally:
                if not handed:
                    lock.__exit__(None, None, None)

    finally:  # what was downloaded is finished, whatever stopped the loop
        finishing.put(None)
        finisher.join()
    return 1 if failures else 0


imported_at: dict[tuple, float] = {}  # (Sonarr's name, episode id) -> when this process had Sonarr import it
warned_lock = threading.Lock()


held_bursts: dict[tuple[str, int], float] = {}  # (Sonarr, episode) -> when a release burst was held for its order
held_lock = threading.Lock()


def order_changed(show: dict, serie: dict) -> str:
    """Why a series' numbering may be wrong now: set for one episode order in Sonarr 5 (aired, DVD, Netflix…), Sonarr
    now numbers it in another. Empty when it has no numbering of its own, or the order is the one it was set for."""
    was = show.get("sonarr_order")
    if not was or not any(show.get(k) for k in FALLBACK_NUMBERING):
        return ""
    now = str(serie.get("seasonType") or "official")
    if now == was:
        return ""
    name = lambda t: next((x.get("name") for x in serie.get("seasonTypes") or [] if x.get("type") == t), None) or \
        ("the aired order" if t == "official" else f"the {t} order")
    return f"Sonarr now numbers {serie.get('title')} in {name(now)}, but its numbering in DownStream was set for {name(was)}"


def first_warning(key: str) -> bool:
    """True the first time an episode is late, and noted at once: runs side by side, or one cut off, never warn twice."""
    with warned_lock:
        try:
            warned = set(read_json(WARNED_FILE, [], strict=True))
        except OSError as e:  # never known as given: it waits for the next sync rather than the list written over
            print(f"Warnings already given not read: {e}", file=sys.stderr)
            return False
        if key in warned:
            return False
        write_atomic(WARNED_FILE, json.dumps(sorted(warned | {key})))
        return True
