#!/usr/bin/env python3
"""
LifeLog Unified Service v1.0
Replaces LifeLog-BackupService.ps1 + sonos_service.py

Modules (set in lifelog_config.json):
  - sonos:  real-time Sonos listening history + remote control
  - backup: periodic iPhone backup extraction (calls lifelog_extract.py)
  - dev:    GitHub dev_next.ps1 remote-control loop

Config: C:\\ProgramData\\LifeLog\\lifelog_config.json
{
  "house": "caphill",
  "modules": ["sonos", "backup", "dev"],
  "github_token": ""    <- optional, raises API rate limit 60->5000/hr
}
Falls back to sonos_config.json if lifelog_config.json not found.
"""

import sys
import io
# Force UTF-8 on Windows to avoid charmap codec errors with emoji in logs
# [ROLLBACK-UNSAFE] This wrapper runs before any new version loads. A crash here
# (e.g. encoding error) kills the process before self-update can even start.
if sys.stdout and hasattr(sys.stdout, 'buffer'):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace', line_buffering=True)
if sys.stderr and hasattr(sys.stderr, 'buffer'):
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace', line_buffering=True)
import json
import time
import hashlib
import base64
import os
import threading
import subprocess
import traceback
import re  # v2.44: module-level -- get_container_context() used re without import (silent NameError)
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
import xml.etree.ElementTree as ET

if sys.version_info < (3, 8):
    print("ERROR: Python 3.8+ required")
    sys.exit(1)

# [ROLLBACK-UNSAFE] _ensure + requests import: runs at module load before any update.
# If pip or import fails here, service can't reach GitHub to self-update.
def _ensure(pkg, import_as=None):
    try:
        __import__(import_as or pkg)
    except ImportError:
        print(f"Installing {pkg}...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", pkg, "-q"])

_ensure("requests")
import requests

# --- CONSTANTS --------------------------------------------------------------
# SERVICE_VERSION is read from the VERSION file in the same directory as this script.
# The VERSION file is the SINGLE SOURCE OF TRUTH for the service version number.
# The same file on GitHub is fetched during update checks — no versions.json needed.
# On update, both lifelog_service.py AND VERSION are downloaded together.
_FALLBACK_VERSION = "2.79.0"  # Only used if VERSION file is missing (bootstrap)

def _read_version():
    """Read version from VERSION file next to this script."""
    for base in (Path(sys.argv[0]).resolve().parent, Path(__file__).resolve().parent):
        vf = base / "VERSION"
        try:
            if vf.exists():
                ver = vf.read_text(encoding="utf-8").strip()
                if ver:
                    return ver
        except Exception as exc:
            print(f"[VERSION] Warning: could not read {vf}: {exc}")
    # No VERSION file found — first install or file deleted
    print(f"[VERSION] WARNING: VERSION file not found! Using fallback {_FALLBACK_VERSION}")
    print(f"[VERSION] Searched: {Path(sys.argv[0]).resolve().parent} and {Path(__file__).resolve().parent}")
    return _FALLBACK_VERSION
SERVICE_VERSION = "2.34"  # Legacy anchor — v2.33 updater regex parses this line. Remove after all machines are on v2.34+.
SERVICE_VERSION = _read_version()  # Real version from VERSION file (overwrites anchor above)
_mutex_handle   = None   # set in main(); released in self_update_check() before handoff
INSTALL_DIR     = Path(r"C:\ProgramData\LifeLog")
WEBHOOK         = "https://webhooks.tasklet.ai/v1/public/webhook/a_1gkkvt5afqwmjxbqmr6e?token=03932bf7572a59368f19c26d754cbf73"
DEV_WEBHOOK     = "https://webhooks.tasklet.ai/v1/public/webhook/a_1gkkvt5afqwmjxbqmr6e?token=274d4d1300bd821d855e04e51a748cb5"
GITHUB_OWNER    = "Shumania"
GITHUB_REPO     = "lifelog"
GITHUB_API_BASE = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/contents"

NTFY_TOPICS = {
    "caphill": "lifelog-cmd-caphill-4x8m",
    "vashon":  "lifelog-cmd-vashon-9k3p",
}

# ntfy auth token (Pro plan — higher rate limits, reserved topics)
NTFY_TOKEN = "tk_lo3wjmt4yxkznzt4m3wxhfhspb93t"

# ntfy topics for real-time UI push (browser SSE)
NTFY_UI_TOPICS = {
    "caphill": "lifelog-ui-caphill-b1f1ef",
    "vashon":  "lifelog-ui-vashon-b84d1d",
}

# WiFi SSID -> house mapping (overrides config file setting)
WIFI_HOUSE_MAP = {
    "shumickernet": "caphill",
    "coconetz":     "vashon",
}

# [ROLLBACK-UNSAFE] Called at module level during startup.
def detect_house_from_wifi():
    """Detect current house by checking connected WiFi SSID. Returns house string or None."""
    try:
        result = subprocess.run(
            ["netsh", "wlan", "show", "interfaces"],
            capture_output=True, text=True, timeout=5
        )
        for line in result.stdout.splitlines():
            line = line.strip()
            if line.lower().startswith("ssid") and "bssid" not in line.lower():
                ssid = line.split(":", 1)[-1].strip()
                house = WIFI_HOUSE_MAP.get(ssid)
                if house:
                    return house, ssid
                # case-insensitive fallback
                for k, v in WIFI_HOUSE_MAP.items():
                    if k.lower() == ssid.lower():
                        return v, ssid
    except Exception:
        pass
    return None, None

POLL_INTERVAL              = 15    # Sonos poll (s)
# CMD_POLL_EVERY removed in v2.24 — GitHub command polling retired (ntfy is sole transport)
HEARTBEAT_FALLBACK_SECS    = 14400  # v2.49: keepalive every 4h when idle (was 2h; only if no real POST). Liveness signal only — delta payloads make it near-empty anyway.
HEARTBEAT_QUIET_SLEEP      = 1800  # 30 min retry during quiet hours
ACTIVITY_WINDOW            = 7200  # "active" if Sonos track in last 2h
VERSION_CHECK_INTERVAL     = 3600  # 60 min
BACKUP_INTERVAL            = 3600  # run extract every 60 min
DEV_POLL_INTERVAL          = 100   # dev_next.ps1 poll (s)
OFFLINE_THRESHOLD          = 3
OFFLINE_RECHECK_SECS       = 300
BATCH_SIZE                 = 20    # flush buffer when this many tracks queued
BATCH_TRAILING_SECS        = 1800  # flush 30 min after last track was added
BUFFER_MAX_AGE_SECS        = 1800  # v2.48.5: flush when OLDEST buffered track is 30 min old (checked in heartbeat_thread). Guarantees plays reach the server within ~30 min even during long continuous sessions (fixes Roaming-label race with the Spotify backstop poll)
# v2.74 [idle-skip] / [hold] -- the why is in the block above flush_buffer().
IDLE_KEEPALIVE_SKIP             = True       # False = POST every pure-idle 4-h keepalive again (pre-v2.74 behaviour)
IDLE_KEEPALIVE_SEND_HOUR        = 7          # Seattle hour whose pure-idle keepalive is always POSTed (daily path proof)
IDLE_KEEPALIVE_MAX_SILENCE_SECS = 26 * 3600  # ...and one is POSTed whenever no post has been delivered for this long
HOLD_MAX_ITEMS_PER_POST         = 40         # 2x BATCH_SIZE: a normal flush never splits; a backlog drains in chunks
HOLD_MAX_BUFFER                 = 2000       # plays held in memory + pending_history.json; older overflow -> pending_history_overflow.jsonl
HOLD_RETRY_STEPS_S              = (60, 120, 300, 900, 1800, 3600)  # wait after the 1st, 2nd, ... consecutive rejection; the last step repeats
HOLD_BACKOFF_REASONS            = ("max-age", "count", "heartbeat-fallback", "debounce-post-command", "quiet-hours-entry")  # automatic flush triggers that respect the wait
STATE_PUSH_DEBOUNCE_S      = 5     # debounce window for state.json push
STATE_RING_MAX             = 30    # max items in state file ring buffer

# --- CONFIG -----------------------------------------------------------------
# [ROLLBACK-UNSAFE] load_config() runs at module level. If it crashes (bad JSON,
# missing file, encoding), the service never starts and can't self-update.
def load_config():
    for p in [INSTALL_DIR / "lifelog_config.json", INSTALL_DIR / "sonos_config.json"]:
        if p.exists():
            try:
                cfg = json.loads(p.read_text(encoding="utf-8-sig"))
                h = cfg.get("house", "").strip().lower()
                if h not in ("caphill", "vashon"):
                    print(f"WARNING: house must be caphill or vashon (got {h!r}), defaulting to caphill")
                    h = "caphill"
                cfg["house"] = h
                # WiFi override: more reliable than manually set config value
                wifi_house, wifi_ssid = detect_house_from_wifi()
                if wifi_house and wifi_house != h:
                    print(f"WiFi '{wifi_ssid}' -> overriding house: {h!r} -> {wifi_house!r}")
                    cfg["house"] = wifi_house
                    h = wifi_house
                elif wifi_house:
                    print(f"WiFi '{wifi_ssid}' confirms house: {wifi_house!r}")
                else:
                    print(f"WiFi not detected -- using config house: {h!r}")
                if "modules" not in cfg:
                    cfg["modules"] = ["sonos", "backup", "dev"]
                cfg["ntfy_topic"] = NTFY_TOPICS.get(cfg["house"], NTFY_TOPICS["caphill"])
                cfg["ntfy_ui_topic"] = NTFY_UI_TOPICS.get(cfg["house"], NTFY_UI_TOPICS["caphill"])
                # sonos_commander: this machine executes unaddressed Sonos commands
                # Set False on non-primary machines sharing the same house network
                if "sonos_commander" not in cfg:
                    cfg["sonos_commander"] = True
                return cfg
            except Exception as e:
                print(f"Config parse error ({p}): {e}")
    print("WARNING: No config found. Using defaults.")
    return {"house": "caphill", "modules": ["sonos", "backup", "dev"],
            "ntfy_topic": NTFY_TOPICS["caphill"],
            "ntfy_ui_topic": NTFY_UI_TOPICS["caphill"]}

config          = load_config()
house           = config["house"]
modules         = config["modules"]
ntfy_topic      = config["ntfy_topic"]
ntfy_ui_topic   = config.get("ntfy_ui_topic", "") or NTFY_UI_TOPICS.get(house, "")
print(f"[init] ntfy_ui_topic resolved to: {ntfy_ui_topic!r} (house={house!r})")
gh_token        = config.get("github_token", "")
computer        = os.environ.get("COMPUTERNAME", house)
sonos_commander = config.get("sonos_commander", True)
client_id       = f"lifelog_{computer.lower()}"   # canonical ID used in heartbeats

# --- ACTIVE HOURS -----------------------------------------------------------
def seattle_hour():
    """Return current hour in Seattle time (America/Los_Angeles)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Los_Angeles")).hour
    except (ImportError, Exception):
        try:
            import pytz
            return datetime.now(pytz.timezone("America/Los_Angeles")).hour
        except ImportError:
            # Fallback: approximate UTC-7 (PDT) / UTC-8 (PST)
            utc_hour = datetime.now(timezone.utc).hour
            utc_month = datetime.now(timezone.utc).month
            offset = -7 if 3 <= utc_month <= 11 else -8
            return (utc_hour + offset) % 24

def is_active_hours():
    """Returns True if Seattle time is 7 AM-10 PM."""
    return 7 <= seattle_hour() < 22

# --- GLOBAL SONOS STATE -----------------------------------------------------
current_devices_by_name  = {}
room_state               = {}
_last_ui_track           = {}   # coordinator -> track_key; for ntfy UI dedup
_last_sse_rooms_playing  = []   # for change detection on status_update SSE
_last_sse_coord_set      = None # v2.63.1: coordinator names from last poll — a coordinator-SET
                                # change is ALWAYS a real regroup and must never be churn-suppressed
                                # (2026-08-17 stale-topology incident: suppressor ate the regroup SSE,
                                # browser aimed replace_queue at the old coordinator)
_last_sse_mute_states    = {}   # for change detection on mute toggle
_sse_status_counter      = 0    # emit status_update every N poll cycles
_current_play_modes      = {}   # room -> play_mode (NORMAL, REPEAT_ALL, REPEAT_ONE, SHUFFLE, etc.)
_current_mute_states     = {}   # room -> bool (True=muted)
_current_room_volumes    = {}   # v2.63: room -> int volume (playing rooms only; telemetry for D8 auto-tune)
speaker_failures         = {}
speaker_offline_since    = {}

# --- URI METADATA CACHE (v2.37) ----------------------------------------------
# When play_next enqueues a non-Spotify track with known title/artist/album,
# cache it keyed by URI. get_track_info() checks this cache before falling back
# to synthetic titles like "Qobuz Track". Qobuz and Apple Music DIDL metadata
# from Sonos is often empty even though we sent correct metadata when enqueuing.
# Cache entries expire after 4 hours to avoid stale data buildup.
_uri_metadata_cache      = {}   # uri -> {"title": str, "artist": str, "album": str, "ts": float}

# --- POLL SNAPSHOT (v2.24) ---------------------------------------------------
# Single-pass snapshot computed once per poll cycle. All downstream consumers
# (SSE enrichment, state push, heartbeat, diagnostics) read from this instead
# of independently querying every speaker.
_last_topology_sig = None  # v2.53: JSON signature of group topology for change detection
_paused_at_by_room = {}    # v2.54 rider: room -> ISO ts when it entered PAUSED (cleared on leave)
_poll_snapshot = {
    "rooms_playing": [],
    "rooms_paused": [],
    "paused_at": {},          # v2.54 rider: real pause timestamps for cold-load UI

    "rooms_all": [],
    "groups": [],             # v2.53: [{"coordinator","members","state"}] for ALL groups
    "play_modes": {},
    "mute_states": {},
    "volumes": {},            # v2.63: room -> int volume, PLAYING rooms only (telemetry)
    "transport_states": {},   # room -> state string
    "timestamp": None,
}
_offline_ips             = {}   # ip -> epoch timestamp; skip timed-out speakers
# last_cmd_sha removed in v2.24 (GitHub command polling retired)
executed_cmd_hashes      = {}   # hash -> timestamp (TTL-based dedup)
# v2.44: TTL raised 60s -> 360s. ntfy replays since=5m on reconnect; a 60s TTL
# let already-executed commands re-execute after restarts/reconnects.
CMD_DEDUP_TTL_SECONDS    = 360  # must exceed ntfy's since=5m replay window
last_sonos_activity_ts   = 0.0  # updated when a track is buffered
last_track_added_ts      = 0.0  # updated when a track is added to buffer
last_post_ts             = 0.0  # updated whenever any POST succeeds
pending_buffer           = []   # tracks waiting to be flushed
pending_buffer_lock      = threading.Lock()
# v2.74 [hold]/[idle-skip]: shared delivery state. ONE dict, mutated in place (no `global` needed).
#   streak / since / next_try / last_status -- consecutive non-2xx answers to a POST that carried plays
#   last_ok  -- time of the last 2xx answer from the webhook; stamped in _delta_commit(), which every 2xx site calls
#   spilled  -- plays moved to pending_history_overflow.jsonl since this boot
_hold = {"streak": 0, "since": 0.0, "next_try": 0.0, "last_status": None, "last_ok": 0.0, "spilled": 0}
PENDING_PATH             = INSTALL_DIR / "pending_history.json"
STATE_RING_PATH          = INSTALL_DIR / "state_ring_buffer.json"
# v2.44: persist executed command hashes across restarts so ntfy's since=5m
# replay after a restart can't re-execute commands the old process already ran.
EXECUTED_CMDS_PATH       = INSTALL_DIR / "executed_cmds.json"
try:
    if EXECUTED_CMDS_PATH.exists():
        _loaded_hashes = json.loads(EXECUTED_CMDS_PATH.read_text(encoding="utf-8"))
        _cutoff = time.time() - CMD_DEDUP_TTL_SECONDS
        executed_cmd_hashes.update({h: ts for h, ts in _loaded_hashes.items() if ts > _cutoff})
        print(f"[dedup] loaded {len(executed_cmd_hashes)} unexpired command hash(es) from disk")
except Exception as _dh_err:
    print(f"[dedup] WARNING: failed to load executed_cmds.json: {_dh_err}")

# --- QUEUE PROVENANCE (v2.55) ------------------------------------------------
# DESIGN NOTE: Sonos reports container = x-rincon-queue for queue playback, and
# Spotify's recently-played API reports context=null for Sonos-driven plays, so
# the playlist/album identity of a queue load is LOST unless WE remember it
# (confirmed 2026-07-30: 58/58 Sonos plays with NULL context; "2020s Mix" and
# Wesleyan playlist sessions showed "led by <artist>" instead of the name).
# When a command loads the queue from a container URI (play_spotify_uri
# playlist/album, play_album play-now), we record {coordinator -> context} here
# and post_history stamps it onto history items whose own container is missing
# or a queue URI. Cleared by clear_queue and replaced by the next queue load.
# LIMITATION (accepted): queues rebuilt via the native Sonos/Spotify apps are
# undetectable — stale provenance could mislabel those plays. Mitigations: the
# 24h TTL below (Rule 11: every guard/memory needs an expiry) + native app
# loads usually DO carry a real EnqueuedTransportURI, which wins the overlay.
queue_provenance         = {}   # coordinator name -> {"uri","name","type","loaded_at"}
QUEUE_PROV_PATH          = INSTALL_DIR / "queue_provenance.json"
QUEUE_PROV_TTL_SECONDS   = 24 * 3600
# v2.63: sentinel distinguishing "caller passed no snapshot" (legacy -> live
# lookup) from "snapshot says the track started with NO provenance" (None ->
# honest blank). room_state entries carry prov_at_start; see post_history.
_PROV_UNSET              = object()

def _save_queue_provenance():
    try:
        QUEUE_PROV_PATH.write_text(json.dumps(queue_provenance), encoding="utf-8")
    except Exception as _qp_err:
        log(f"[queue-prov] WARNING: persist failed: {_qp_err}")

def _set_queue_provenance(coord_name, uri, name, ctype):
    """Remember that coord_name's queue was loaded from container uri/name."""
    queue_provenance[coord_name] = {"uri": uri or "", "name": name or "",
                                    "type": ctype or "", "loaded_at": time.time()}
    _save_queue_provenance()
    log(f"[queue-prov] {coord_name}: queue loaded from {ctype} '{name}' ({uri})")
    # v2.59 C3: a queue load/replace invalidates any stale-Enqueued marker for
    # this coordinator. (Insert-play paths that WANT a marker set it AFTER this
    # call — order matters there.) Defined below; resolved at call time.
    _clear_stale_enqueued(coord_name, "queue provenance replaced")

def _clear_queue_provenance(coord_name, reason=""):
    if queue_provenance.pop(coord_name, None) is not None:
        _save_queue_provenance()
        log(f"[queue-prov] {coord_name}: provenance cleared ({reason})")
    # v2.59 C3: queue clears/replaces also invalidate the stale-Enqueued marker
    # (runs even when there was no provenance to pop — the marker is independent).
    _clear_stale_enqueued(coord_name, f"queue cleared/replaced ({reason})")

def _get_queue_provenance(coord_name):
    """Return live provenance for a coordinator, or None (expired entries pruned)."""
    p = queue_provenance.get(coord_name)
    if not p: return None
    if time.time() - p.get("loaded_at", 0) > QUEUE_PROV_TTL_SECONDS:
        _clear_queue_provenance(coord_name, "TTL expired")
        return None
    return p

def _overlay_prov_guard(prov, track_album, coord_name, track_started_epoch=None, track_service=None):
    """v2.59.2 OVERLAY GUARD (Rule 27): the v2.55 provenance overlay previously
    stamped the remembered pointer with NO validation against the observed
    track -- a stale album-typed pointer poisoned every subsequent queue play
    (2026-08-06 Shed Arc incident: Beastie Boys pointer stamped on Zappa and
    Shuggie Otis organic plays; sanitize_container guards only the CAPTURED
    DIDL container, never the overlay).
    Album-typed provenance is verifiable at stamp time: if the pointer's album
    name mismatches the track's own DIDL album, the pointer is provably stale
    -> skip the overlay AND clear the pointer (level-triggered self-heal on
    the next poll; no manual scrub needed). Returns True when the overlay must
    be skipped. Fails open (False) when either name is missing or on internal
    error. Playlist/station-typed pointers are not verifiable this way and
    pass through unchanged (setter-side fix v2.59.1 covers those).
    v2.63 TEMPORAL GATE (Rule 27): a pointer LOADED AFTER the track started
    cannot describe that play, and that play cannot judge the pointer. The
    2026-08-16 Andorra + Born Blonde incidents: a mid-track replace stamps
    fresh provenance, then the DYING track's retire/render compares the NEW
    pointer against the OLD track's album -> guard wiped the fresh pointer and
    every subsequent play landed honest-blank. Fix: when the track predates
    the pointer, skip the overlay (no stamp) but RETAIN the pointer (no
    judgment either way). Callers pass track_started_epoch when they know it;
    legacy callers (None) keep pre-v2.63 behavior.
    v2.63 IDENTITY CHECK: staleness verdicts may now be reached from a
    SNAPSHOT of the pointer (taken at track start, see prov_at_start). Only
    clear the LIVE pointer when it is the SAME entry that was judged
    (loaded_at match) -- never wipe a newer pointer on an old verdict.
    v2.70 SERVICE-MISMATCH GATE (Rule 27, Andrew-approved 2026-09-26): a
    `spotify:` pointer cannot describe a track another service is playing.
    Playlist-typed pointers have no album name to compare, so they were never
    validated -- a play.ts/UX playlist play's pointer survived an organic
    Sonos-app album start on the same coordinator and stamped every track
    (Goldberg/Qobuz 2026-08-25 'Last Call'; Jacklin/Qobuz 2026-09-25/26 'Takoma
    Park' x3, 34 h stale). When the caller knows the track's service and it is a
    KNOWN non-Spotify service, treat the pointer as stale: skip the overlay and
    clear the LIVE pointer (same identity rule as the album gate) so the machine
    stops stamping the rest of the album. Returns the string "service_mismatch"
    (truthy) so callers can record context_suppressed_reason accurately; the
    other verdicts still return True. Fails open on ""/None/sonos_unknown."""
    try:
        if (track_started_epoch and prov.get("loaded_at")
                and track_started_epoch < prov["loaded_at"] - 2.0):
            log(f"[overlay-guard] {coord_name}: pointer '{prov.get('name','')}' loaded "
                f"{prov['loaded_at'] - track_started_epoch:.0f}s AFTER track start -- "
                f"cannot describe this play; overlay SKIPPED, pointer RETAINED (v2.63 temporal gate)")
            return True
        if (track_service and track_service not in ("sonos_spotify", "sonos_unknown")
                and (prov.get("uri") or "").lower().startswith("spotify:")):
            _live = queue_provenance.get(coord_name)
            if _live and _live.get("loaded_at") == prov.get("loaded_at"):
                log(f"[overlay-guard v2.70] {coord_name}: SERVICE MISMATCH -- spotify {prov.get('type','') or 'container'} "
                    f"pointer '{prov.get('name','')}' vs track service '{track_service}' -- "
                    f"overlay SKIPPED, pointer CLEARED (self-heal)")
                _clear_queue_provenance(coord_name,
                                        f"overlay-guard service mismatch (track_service='{track_service}')")
            else:
                log(f"[overlay-guard v2.70] {coord_name}: SERVICE MISMATCH -- spotify {prov.get('type','') or 'container'} "
                    f"pointer '{prov.get('name','')}' vs track service '{track_service}' -- "
                    f"overlay SKIPPED; live pointer is a NEWER entry, left untouched (v2.63 identity check)")
            return "service_mismatch"
        if ((prov.get("type") or "").lower() == "album" and track_album
                and prov.get("name")
                # v2.61: fuzzy match (was strict equality) — decorated sender
                # titles ('🎛️ Album (2005) — Artist') are NOT stale (Rule 10).
                and not _ctx_names_match(prov["name"], track_album)):
            _live = queue_provenance.get(coord_name)
            if _live and _live.get("loaded_at") == prov.get("loaded_at"):
                log(f"[overlay-guard] {coord_name}: STALE album provenance "
                    f"'{prov.get('name','')}' vs track album '{track_album}' -- "
                    f"overlay SKIPPED, pointer CLEARED (self-heal)")
                _clear_queue_provenance(coord_name,
                                        f"overlay-guard album mismatch (track_album='{track_album}')")
            else:
                log(f"[overlay-guard] {coord_name}: STALE album provenance "
                    f"'{prov.get('name','')}' vs track album '{track_album}' -- "
                    f"overlay SKIPPED; live pointer is a NEWER entry, left untouched (v2.63 identity check)")
            return True
    except Exception as _og_err:
        log(f"[overlay-guard] ERROR (fail-open, overlay allowed): {type(_og_err).__name__}: {_og_err}")
    return False

try:
    if QUEUE_PROV_PATH.exists():
        _qp_loaded = json.loads(QUEUE_PROV_PATH.read_text(encoding="utf-8"))
        _qp_cut = time.time() - QUEUE_PROV_TTL_SECONDS
        queue_provenance.update({k: v for k, v in _qp_loaded.items()
                                 if v.get("loaded_at", 0) > _qp_cut})
    # v2.55 boot marker (Rule 24: verify a log line UNIQUE to the new version)
    print(f"[queue-prov] v2.55 queue provenance active: {len(queue_provenance)} entry(ies) loaded")
except Exception as _qp_err:
    print(f"[queue-prov] WARNING: failed to load queue_provenance.json: {_qp_err}")

# --- v2.59 STALE-ENQUEUED MARKER (C3 L1) ---------------------------------------
# DESIGN (review_impl_v1.md §C3): AVTransport's EnqueuedTransportURI is only
# rewritten by SetAVTransportURI (queue replaces via native app, direct loads,
# radio tunes). Our own queue INSERTS (play_album play-now, play_next) and
# play_from_queue do NOT touch it — so after an insert-play, Sonos keeps
# reporting the PREVIOUS load's container while our content plays (Bug 1).
# At insert-play command time we KNOW the Enqueued value just went stale, and
# we know the exact stale URI. Remember it here so capture (sanitize_container)
# can suppress the stale container. Two marker kinds:
#   "insert_album"   — play-now album insert. Suppress only while the OBSERVED
#                      track album matches expected_album; when the album ends
#                      and the old queue resumes, the old container is again
#                      CORRECT for those tracks and L1 must release (T-C3.4).
#   "inserted_track" — single-track play_next injection (Q6, signed off):
#                      suppress with NO overlay fallback — honest "no context"
#                      instead of stamping the surrounding playlist on a one-off.
# Cleared when: a genuinely NEW Enqueued URI is observed at capture (a real
# load happened — ours or native), any queue replace/clear that goes through
# _set/_clear_queue_provenance (all of ours do), or 24h TTL (Rule 11).
# Persisted beside queue_provenance.json so a service restart never reverts
# capture to the old (stale-stamping) behavior mid-listen.
stale_enqueued          = {}   # coordinator name -> {"uri","kind","expected_album","expected_uri","ts"}
STALE_ENQ_PATH          = INSTALL_DIR / "stale_enqueued.json"
STALE_ENQ_TTL_SECONDS   = 24 * 3600  # Rule 11: every guard needs a release

def _save_stale_enqueued():
    try:
        STALE_ENQ_PATH.write_text(json.dumps(stale_enqueued), encoding="utf-8")
    except Exception as _se_err:
        log(f"[stale-enq] WARNING: persist failed: {_se_err}")

def _set_stale_enqueued(coord_name, uri, kind, expected_album="", expected_uri=""):
    """Mark coord_name's EnqueuedTransportURI as known-stale after an insert-play."""
    stale_enqueued[coord_name] = {"uri": uri or "", "kind": kind,
                                  "expected_album": expected_album or "",
                                  "expected_uri": expected_uri or "",
                                  "ts": time.time()}
    _save_stale_enqueued()
    log(f"[stale-enq] {coord_name}: marker SET kind={kind} stale_uri='{(uri or '')[:80]}' "
        f"expected_album='{expected_album}' expected_uri='{(expected_uri or '')[:80]}'")

def _clear_stale_enqueued(coord_name, reason=""):
    if stale_enqueued.pop(coord_name, None) is not None:
        _save_stale_enqueued()
        log(f"[stale-enq] {coord_name}: marker cleared ({reason})")

def _get_stale_enqueued(coord_name):
    """Return the live stale-Enqueued marker for a coordinator, or None (TTL-pruned)."""
    m = stale_enqueued.get(coord_name)
    if not m: return None
    if time.time() - m.get("ts", 0) > STALE_ENQ_TTL_SECONDS:
        _clear_stale_enqueued(coord_name, "TTL expired")
        return None
    return m

def _read_enqueued_uri(device):
    """Read the CURRENT EnqueuedTransportURI from a coordinator (marker capture).
    Inserts don't touch this variable, so reading at marker-set time (just after
    the insert) still yields the previous load's URI. Fail-open: '' on error."""
    try:
        pos = device.avTransport.GetPositionInfo(InstanceID=0)
        return pos.get("EnqueuedTransportURI", "") or ""
    except Exception as _re_err:
        log(f"[stale-enq] EnqueuedTransportURI read failed on {getattr(device, 'player_name', '?')}: {_re_err}")
        return ""

try:
    if STALE_ENQ_PATH.exists():
        _se_loaded = json.loads(STALE_ENQ_PATH.read_text(encoding="utf-8"))
        _se_cut = time.time() - STALE_ENQ_TTL_SECONDS
        stale_enqueued.update({k: v for k, v in _se_loaded.items()
                               if v.get("ts", 0) > _se_cut})
        print(f"[stale-enq] loaded {len(stale_enqueued)} stale-Enqueued marker(s) from disk")
except Exception as _se_err:
    print(f"[stale-enq] WARNING: failed to load stale_enqueued.json: {_se_err}")

# --- QUEUE SOURCES (v2.60) ------------------------------------------------------
# DESIGN (queue preview enrichment, 2026-08-08): the preview's provenance line
# only knows the container that LOADED the queue; anything added afterwards
# (an album queued behind a playlist, one-off tracks) is invisible. This module
# keeps a small per-coordinator ADDITIVE list of what went into the queue so the
# page can render "Dusk & Dinner (playlist) · +Remain in Light (album) · +3 tracks".
# Deliberately INDEPENDENT of queue_provenance (which stamps history context —
# see the 2026-08-06 overlay-guard lore): a rendering nicety must never be able
# to poison history. Track adds merge into a trailing {"type":"tracks","count":N}
# accumulator. Replace/clear verbs RESET the list; truncate keeps only the head
# entry (adds after current are dropped); 24h TTL (Rule 11); capped at 8 entries.
# LIMITATION (accepted, same as provenance): queue mutations via the native
# Sonos/Spotify apps are undetectable — this list describes OUR adds only.
queue_sources          = {}   # coordinator name -> {"entries":[...], "updated_at": epoch}
QUEUE_SOURCES_PATH     = INSTALL_DIR / "queue_sources.json"
QUEUE_SOURCES_TTL_S    = 24 * 3600
QUEUE_SOURCES_MAX      = 8

def _save_queue_sources():
    try:
        QUEUE_SOURCES_PATH.write_text(json.dumps(queue_sources), encoding="utf-8")
    except Exception as _qsrc_err:
        log(f"[queue-sources] WARNING: persist failed: {_qsrc_err}")

def _reset_queue_sources(coord_name, entries, reason=""):
    """Queue replaced/cleared: the sources list starts over. NEVER raises —
    a bookkeeping failure must not break a playback verb."""
    try:
        queue_sources[coord_name] = {"entries": list(entries or []), "updated_at": time.time()}
        _save_queue_sources()
        log(f"[queue-sources] {coord_name}: RESET -> {len(entries or [])} entry(ies) ({reason})")
    except Exception as _qsrc_err:
        log(f"[queue-sources] reset failed on {coord_name} (benign): {_qsrc_err}")

def _append_queue_source(coord_name, ctype, name="", uri="", pos_start=None, num_tracks=None):
    """Something was ADDED to an existing queue. Containers append an entry;
    tracks merge into a trailing {"type":"tracks","count":N} accumulator.
    v2.62 INSERT-RANGE ATTRIBUTION: when the caller verified WHERE the add
    landed (pos_start, 1-indexed) and HOW MANY rows it expanded to (num_tracks),
    the entry carries a [pos_start, pos_end] range. Capture-side stamping
    (_range_context) may then attribute honest-blank inserted rows to this
    container — deterministic receipt, not a guess. Entries WITHOUT ranges
    remain rendering-only, exactly as v2.60 designed. NEVER raises."""
    try:
        rec = queue_sources.get(coord_name) or {}
        entries = list(rec.get("entries", []))
        if ctype == "track":
            if entries and entries[-1].get("type") == "tracks":
                entries[-1] = dict(entries[-1], count=int(entries[-1].get("count", 0)) + 1)
            else:
                entries.append({"type": "tracks", "count": 1})
        else:
            e = {"type": ctype or "container", "name": name or "", "uri": uri or ""}
            if pos_start and num_tracks and int(num_tracks) > 0:
                # v2.62: shift ranges that sit AT/AFTER the insert point — the new
                # rows pushed them down. (Insert INSIDE an existing range would
                # corrupt it: drop that range instead of guessing — honest.)
                _ps, _n = int(pos_start), int(num_tracks)
                for prev in entries:
                    if "pos_start" not in prev: continue
                    if prev["pos_start"] >= _ps:
                        prev["pos_start"] += _n
                        prev["pos_end"] += _n
                    elif prev["pos_end"] >= _ps:
                        log(f"[queue-sources] {coord_name}: insert at {_ps} lands INSIDE "
                            f"range [{prev['pos_start']},{prev['pos_end']}] of '{prev.get('name','')}' "
                            f"-- dropping that range (honest, no guessing)")
                        prev.pop("pos_start", None); prev.pop("pos_end", None)
                e["pos_start"] = _ps
                e["pos_end"] = _ps + _n - 1
                log(f"[queue-sources] {coord_name}: range [{_ps},{e['pos_end']}] recorded for '{name or ''}' ({ctype})")
            entries.append(e)
        queue_sources[coord_name] = {"entries": entries[-QUEUE_SOURCES_MAX:], "updated_at": time.time()}
        _save_queue_sources()
        log(f"[queue-sources] {coord_name}: +{ctype} '{name or ''}' ({len(entries)} entry(ies))")
    except Exception as _qsrc_err:
        log(f"[queue-sources] append failed on {coord_name} (benign): {_qsrc_err}")

def _range_context(coord_name, position):
    """v2.62: If 1-indexed queue `position` falls inside exactly one recorded
    insert range, return that source entry (dict) — else None. Used by capture
    to attribute inserted-container rows. TTL/pruning rides _get_queue_sources.
    NEVER raises."""
    try:
        if not position or int(position) <= 0:
            return None
        p = int(position)
        hits = [e for e in _get_queue_sources(coord_name)
                if e.get("type") in ("playlist", "album")
                and "pos_start" in e and e["pos_start"] <= p <= e["pos_end"]]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            log(f"[insert-range] {coord_name}: position {p} matched {len(hits)} ranges (overlap?) -- refusing to stamp")
        return None
    except Exception as _rc_err:
        log(f"[insert-range] _range_context failed (benign): {_rc_err}")
        return None

def _expansion_count(coordinator, before_size, label="", timeout_s=6.0):
    """v2.62: container adds expand ASYNCHRONOUSLY (v2.58 A9). Poll queue_size
    until two consecutive reads agree (or timeout), then return the growth
    (stable - before). Returns None when growth can't be trusted (timeout with
    no stability, read failures, shrinkage). Called AFTER playback is started
    so the wait never delays the audible verb. NEVER raises."""
    try:
        deadline = time.time() + float(timeout_s)
        prev = None
        while time.time() < deadline:
            try:
                cur = int(coordinator.queue_size)
            except Exception as _qs_err:
                log(f"[insert-range]{label} queue_size read failed during expansion wait: {_qs_err}")
                cur = None
            if cur is not None and cur == prev:
                grown = cur - int(before_size)
                if grown > 0:
                    log(f"[insert-range]{label} expansion stable: {before_size} -> {cur} (+{grown})")
                    return grown
                log(f"[insert-range]{label} expansion stable but growth={grown} -- no range")
                return None
            prev = cur
            time.sleep(0.7)
        log(f"[insert-range]{label} expansion never stabilized in {timeout_s}s (last={prev}) -- no range")
        return None
    except Exception as _ec_err:
        log(f"[insert-range]{label} _expansion_count failed (benign): {_ec_err}")
        return None

def _get_queue_sources(coord_name):
    """Live sources entries for a coordinator, or [] (TTL-pruned, Rule 11).
    NEVER raises — called from the state-push path."""
    try:
        rec = queue_sources.get(coord_name)
        if not rec: return []
        if time.time() - rec.get("updated_at", 0) > QUEUE_SOURCES_TTL_S:
            queue_sources.pop(coord_name, None)
            _save_queue_sources()
            log(f"[queue-sources] {coord_name}: TTL expired -> cleared")
            return []
        return rec.get("entries", [])
    except Exception:
        return []

try:
    if QUEUE_SOURCES_PATH.exists():
        _qsrc_loaded = json.loads(QUEUE_SOURCES_PATH.read_text(encoding="utf-8"))
        _qsrc_cut = time.time() - QUEUE_SOURCES_TTL_S
        queue_sources.update({k: v for k, v in _qsrc_loaded.items()
                              if v.get("updated_at", 0) > _qsrc_cut})
    # v2.60 boot marker (Rule 24: verify a log line UNIQUE to the new version)
    print(f"[queue-sources] v2.60 queue sources active: {len(queue_sources)} entry(ies) loaded")
    # v2.62.1 boot marker (Rule 24)
    print("[insert-range] v2.62.1 insert-range attribution active (blankish fix): "
          "capture stamps honest-blank rows INCLUDING bare x-rincon-queue containers; "
          "verified [pos_start,pos_end] receipts; [ctx-diag] field study logging")
    # v2.62.3 boot marker (Rule 24)
    print("[clear-first] v2.62.3 clear-first replace active: replace = shuffle off -> "
          "clear_queue -> verified add at row 1 -> play; load-then-trim and misfile "
          "trim machinery deleted; replace resets shuffle OFF (house rule 2026-08-16)")
except Exception as _qsrc_err:
    print(f"[queue-sources] WARNING: failed to load queue_sources.json: {_qsrc_err}")

# --- STALE-QUEUE GUARD (v2.58 Phase B) ----------------------------------------
# DESIGN (design_v258_release_plan.md SS4, decisions LOCKED 2026-08-04):
# Insert verbs (play_next, add_to_queue insert-next mode, play_album non-replace)
# on a STOPPED coordinator whose queue has been untouched > 24h silently convert
# the insert into a queue REPLACE (proven load-then-trim), so playback can never
# flow into forgotten leftovers. Live incident 2026-08-03: a day-old 9-row queue
# swallowed an album insert and leaked Sister Sledge/MJQ when the album ended.
# "Touched" = last service queue mutation on that coordinator OR last observed
# PLAYING transport activity, whichever is newer. Persisted per-coordinator so
# it survives service restarts. When age is unknowable (no record), treat as
# STALE -- unknown old queues are exactly the hazard (D1 = 24h).
# D2 (locked): add_to_queue in end/append mode NEVER converts -- stays literal.
queue_touched_at        = {}   # coordinator name -> epoch of last queue touch
QUEUE_TOUCHED_PATH      = INSTALL_DIR / "queue_touched.json"
STALE_QUEUE_THRESHOLD_S = 24 * 3600   # D1 (locked 2026-08-04): 24 hours
_queue_touched_lock     = threading.Lock()
_queue_touched_last_persist = 0.0

def _persist_queue_touched():
    """Write the per-coordinator touch stamps to disk. Callers hold
    _queue_touched_lock. Failure is loud but non-fatal (worst case: a stamp
    is lost across restart and the guard errs toward STALE, the safe side)."""
    global _queue_touched_last_persist
    try:
        QUEUE_TOUCHED_PATH.write_text(json.dumps(queue_touched_at), encoding="utf-8")
        _queue_touched_last_persist = time.time()
    except Exception as _qt_err:
        log(f"[stale-guard] WARNING: persist of queue_touched.json did not succeed: {_qt_err}")

def _touch_queue(coord_name, reason="", persist=True):
    """Stamp coord_name's queue as freshly touched (service queue mutation or
    observed PLAYING transport). persist=False (poll-loop PLAYING observations,
    every ~15s) throttles disk writes to one per 60s -- a stamp that is 60s
    stale on disk is irrelevant against a 24h threshold."""
    if not coord_name:
        return
    with _queue_touched_lock:
        queue_touched_at[coord_name] = time.time()
        if persist or (time.time() - _queue_touched_last_persist) > 60:
            _persist_queue_touched()
    if reason:
        log(f"[stale-guard] {coord_name}: queue touched ({reason})")

def _fmt_queue_age(age_s):
    """Human age string for stale-guard honesty lines, e.g. '2d 4h' / '3h 12m'."""
    try:
        age_s = int(age_s)
        d, rem = divmod(age_s, 86400)
        h, rem = divmod(rem, 3600)
        m = rem // 60
        if d > 0:
            return f"{d}d {h}h"
        if h > 0:
            return f"{h}h {m}m"
        return f"{m}m"
    except Exception:
        return "?"

def _queue_is_stale(coord_name):
    """Return (is_stale, age_str). Stale = untouched > STALE_QUEUE_THRESHOLD_S.
    No record at all -> (True, 'unknown age') -- the unknown-old-queue hazard."""
    with _queue_touched_lock:
        ts = queue_touched_at.get(coord_name)
    if not ts:
        return True, "unknown age"
    age = time.time() - ts
    return (age > STALE_QUEUE_THRESHOLD_S), _fmt_queue_age(age)

try:
    if QUEUE_TOUCHED_PATH.exists():
        _qt_loaded = json.loads(QUEUE_TOUCHED_PATH.read_text(encoding="utf-8"))
        if isinstance(_qt_loaded, dict):
            queue_touched_at.update({k: float(v) for k, v in _qt_loaded.items()})
    print(f"[stale-guard] loaded {len(queue_touched_at)} queue-touch stamp(s) from disk")
except Exception as _qt_err:
    print(f"[stale-guard] WARNING: failed to load queue_touched.json: {_qt_err} (all queues treated as stale until touched)")
# v2.58 boot banner (Rule 24 SS3 / release checklist: verify a log line UNIQUE
# to the new version post-update). Deterministic -- do not reword.
print("[stale-guard] armed: threshold=24h")
# v2.59 boot banner (Rule 24 §3: verify a log line UNIQUE to the new version
# post-update). Deterministic -- do not reword.
print("[v2.59] capture sanitize active (L1/L2/L3) + cu wire + svc-name normalize")
# v2.59.1 boot banner (Rule 24 §3: log line UNIQUE to this version)
print("[v2.59.1] play_next provenance fix active: playlist REPLACE + stream takeover now set/clear queue provenance")
print("[v2.59.2] overlay guard active: album-typed provenance validated at stamp time (skip + self-heal on mismatch)")
# v2.61 boot marker (Rule 24 §3: verify a log line UNIQUE to the new version)
print("[v2.61] fuzzy ctx-name match active: decorated container names no longer read as stale; stream hidden-queue watch on")
# v2.63 boot marker (Rule 24 §3: verify a log line UNIQUE to the new version)
print("[v2.63] provenance temporal gate + prov_at_start snapshots active; canary demoted (Spotify log-only, persistent episodes); "
      "Apple Music queue-backed fork; volume telemetry; quiet-hours SSE trickle")
# v2.63.1 boot marker (Rule 24 §3: verify a log line UNIQUE to the new version)
print("[v2.63.1] stale-topology fixes active: coordinator-set SSE gate + sync_rooms fresh-groups stamp + "
      "coordinator resolve on cycle_repeat/clear_queue/truncate_queue")
# v2.64.0 boot marker (Rule 24 §3: verify a log line UNIQUE to the new version)
print("[v2.64.0] run_extract on-demand command active: Data-service can trigger backup extract via ntfy "
      "(Event-wake on backup thread, concurrency + module guards)")
# v2.65.0 boot marker (Rule 24 §3: verify a log line UNIQUE to the new version)
print("[v2.65.0] coordinator hardening + move_music: phantom-playing guard in _setup_rooms, "
      "total-join-failure fallback, pre-mutation coordinator recheck (play_next/replace_queue), "
      "move_music verb (DelegateGroupCoordinationTo + keep_rooms, SSE-only result)")
# v2.67.0 boot marker (Rule 24 §3: verify a log line UNIQUE to the new version)
print("[v2.67.0] fresh-topology stamp in _setup_rooms: play-path regroups now stamp "
      "_poll_snapshot['groups'] immediately (no ~15s stale-topology window after play-now regroup)")
# v2.68.0 boot marker (Rule 24 §3: verify a log line UNIQUE to the new version)
print("[v2.68.0] member-relay phantom guard in _setup_rooms: x-rincon: slave URIs are not media, "
      "never promoted to group primary (fixes UPnP 800 queue wipe, system_errors #117); "
      "[ctx-diag] field-study log line removed")

# --- GITHUB STATE PUSH (real-time state.json for cross-device UX) -----------
# DESIGN NOTE: Pushes a small state-{house}.json to GitHub after each track change.
# Browser loads this on cold start for instant cross-device now-playing and recent tracks.
# Debounced: rapid skip/skip/skip collapses to one push. Non-fatal: music always plays.
_state_ring_buffer       = []     # recent tracks ring buffer (in-memory + disk-persisted)
_state_push_timer        = None   # threading.Timer for debounced push
_state_push_sha          = None   # last known SHA of state-{house}.json (avoid extra GET)
_state_push_count        = 0      # total pushes since startup (diagnostic)
_state_push_lock         = threading.Lock()

def _load_state_ring_buffer():
    """Load ring buffer from disk (crash recovery)."""
    global _state_ring_buffer
    try:
        if STATE_RING_PATH.exists():
            _state_ring_buffer = json.loads(STATE_RING_PATH.read_text(encoding="utf-8"))
            log(f"[state] Loaded {len(_state_ring_buffer)} items from ring buffer")
    except Exception as e:
        log(f"[state] Failed to load ring buffer: {e}")
        _state_ring_buffer = []

def _persist_state_ring_buffer():
    """Save ring buffer to disk for crash safety."""
    try:
        STATE_RING_PATH.write_text(json.dumps(_state_ring_buffer, ensure_ascii=True), encoding="utf-8")
    except Exception as e:
        log(f"[state] Failed to persist ring buffer: {e}")

def _retire_to_state_ring(track_info, rooms_list, started_at=None,
                          prov_resolved=_PROV_UNSET, started_epoch=None):
    """Add a completed track to the state ring buffer.
    v2.63: post_history passes its already-resolved provenance (snapshot-at-
    start semantics + temporal gate) so the ring row and the history row agree.
    Legacy callers (_PROV_UNSET) keep the live lookup below."""
    entry = {
        "title": track_info.get("title", ""),
        "artist": track_info.get("artist", ""),
        "album": track_info.get("album", ""),
        "rooms": ", ".join(rooms_list) if isinstance(rooms_list, list) else str(rooms_list),
        "service": track_info.get("service", ""),
        "uri": track_info.get("uri", ""),
        "timestamp": (started_at or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "didl_parent_id": track_info.get("didl_parent_id", ""),
        "didl_album_art_uri": track_info.get("didl_album_art_uri", ""),
    }
    # v2.57 rider: ring rows feed the page's provisional sessions (p2.89 cold-load
    # backfill) — give them the same context + duration fields the SSE pending
    # rows carry, with the v2.55 provenance overlay applied for queue playback.
    # v2.59 F9: track_info["container"] arrives PRE-SANITIZED (sanitize_container
    # runs upstream in get_track_info) — ring context fields are clean at source.
    try:
        _c = track_info.get("container") or {}
        _ctx_uri = _c.get("container_uri", "")
        _ctx_type = _c.get("container_type", "")
        # v2.59 Q6: injected one-offs carry NO context — block the overlay here
        # exactly as post_history does (honest no-context on all surfaces).
        if (((not _ctx_uri) or _ctx_uri.startswith("x-rincon-queue"))
                and track_info.get("context_source") != "inserted_track"):
            _rg_coord = (track_info.get("coordinator")
                         or (rooms_list[0] if isinstance(rooms_list, list) and rooms_list else ""))
            # v2.63: prefer the caller's resolved prov (snapshot-at-start) so ring
            # and history rows agree; legacy callers fall back to live lookup.
            _prov = (prov_resolved if prov_resolved is not _PROV_UNSET
                     else _get_queue_provenance(_rg_coord))
            # v2.59.2 overlay guard: never stamp a provably-stale album pointer
            # (guard also self-heals by clearing it; see _overlay_prov_guard).
            # v2.63: started_epoch engages the temporal gate (younger pointer
            # never judged by / stamped onto an older track).
            if (_prov and _prov.get("uri")
                    and not _overlay_prov_guard(_prov, track_info.get("album", ""), _rg_coord,
                                                track_started_epoch=started_epoch,
                                                track_service=track_info.get("service", ""))):
                _ctx_uri, _ctx_type = _prov["uri"], _prov["type"]
        entry["context_uri"] = _ctx_uri or ""
        entry["context_type"] = _ctx_type or ""
        _dur = track_info.get("duration_seconds") or 0
        entry["duration_ms"] = int(_dur * 1000) if _dur else None
    except Exception as _en_err:
        log(f"[state-ring] enrichment failed (benign): {_en_err}")
    _state_ring_buffer.insert(0, entry)
    while len(_state_ring_buffer) > STATE_RING_MAX:
        _state_ring_buffer.pop()
    _persist_state_ring_buffer()

def _update_state_ring_rooms(track_info, started_str, rooms_list):
    """v2.50: when a grouped room coalesces into an existing buffered play, grow
    the matching ring entry's rooms string in place (match on title+artist+ts).
    NEVER raises — ring maintenance must not break history buffering."""
    try:
        for entry in _state_ring_buffer:
            if (entry.get("title") == track_info.get("title", "")
                    and entry.get("artist") == track_info.get("artist", "")
                    and entry.get("timestamp") == started_str):
                entry["rooms"] = ", ".join(rooms_list)
                _persist_state_ring_buffer()
                return
        log(f"[state-ring] coalesce update: no matching entry for '{track_info.get('title','')}' @ {started_str} (benign no-op)")
    except Exception as e:
        log(f"[state-ring] coalesce update failed: {e}")

# v2.57: stream-source URI prefixes (no queue to insert into). Shared by
# play_next's stream detection and _build_queue_summary. x-sonos-vli = live
# session source (Spotify Connect / AirPlay) — treated as a stream since v2.52.1.
STREAM_URI_PREFIXES = ("x-rincon-mp3radio:", "x-sonosapi-stream:", "x-sonosapi-radio:",
                       "x-sonos-htastream:", "x-rincon-stream:", "aac:", "x-sonosapi-hls:",
                       "x-sonos-vli:")
# v2.61: last-logged hidden-queue depth per coordinator during stream playback
# (change-only logging for the queue_rows_hidden watch; in-memory only).
_stream_qrows_seen = {}
# v2.57 boot marker (Rule 24 §3: verify a log line UNIQUE to the new version)
print("[queue-mgmt] v2.57 queue management active: replace_queue / truncate_queue / queue_summary")

def _build_queue_summary(groups=None, errors=None):
    """v2.57 queue management (design_queue_management_v2 §3.3, D7/MG4):
    per-coordinator queue map for the state file. Level-triggered — published on
    EVERY state push so it is self-healing (Rule 27: messages carry state).
    Keyed by coordinator name so multiple simultaneous group queues are each
    fully described (MG4). One entry per coordinator whose group is active
    (PLAYING/PAUSED) or STOPPED with a non-empty queue; streams get
    {"stream": true, "stream_label"} instead of queue fields.
    NEVER raises — a queue read failure must not break the state push."""
    # [fast-status v2.77] the SAME builder also answers "what is ONE group's queue right
    # now?" for the message sent after a tap (_fast_queue): `groups` = [{"coordinator",
    # "state"}] read a moment ago replaces the poll snapshot, and `errors` (a list) collects
    # every read that did not succeed, so that caller can say "unknown" instead of passing
    # off a partial entry as the truth. With both left at None (the state-file push) this
    # function behaves exactly as before.
    out = {}
    try:
        for g in (_poll_snapshot.get("groups", []) if groups is None else groups):
            cname = g.get("coordinator") or ""
            state = g.get("state", "")
            if not cname or state.startswith("ERROR"):
                continue
            dev = current_devices_by_name.get(cname)
            if not dev:
                continue
            active = state in ("PLAYING", "PAUSED_PLAYBACK", "TRANSITIONING")
            try:
                if state == "PLAYING_TV":
                    out[cname] = {"stream": True, "stream_label": "TV / line-in"}
                    continue
                if active:
                    # Stream check only for active groups — stopped groups render
                    # from their (possibly stale) queue, which is exactly what the
                    # sheet needs for the stale-queue scenario.
                    try:
                        mi = dev.avTransport.GetMediaInfo([("InstanceID", 0)])
                        cur_uri = (mi.get("CurrentURI") or "").lower()
                        if any(cur_uri.startswith(p) for p in STREAM_URI_PREFIXES):
                            # v2.63 Apple Music fork (backlog: "Live stream" misclassification):
                            # Apple Music playback can surface a stream-shaped CurrentURI while
                            # actually advancing through a real Sonos queue. Queue-backed ->
                            # classify as normal queue playback (track UI + queue verbs work);
                            # genuinely queue-less -> honest "Apple Music session" label instead
                            # of the generic "Live stream". Other stream types untouched
                            # (radio/vli casts legitimately retain hidden queues).
                            _is_apple = detect_service(cur_uri) == "sonos_apple_music"
                            _qb_apple = False
                            if _is_apple:
                                try:
                                    _am_pos = int(dev.get_current_track_info().get("playlist_position", 0))
                                    _qb_apple = int(dev.queue_size) > 0 and _am_pos >= 1
                                except Exception:
                                    _qb_apple = False
                                if _qb_apple and _stream_qrows_seen.get(cname) != -1:
                                    _stream_qrows_seen[cname] = -1
                                    log(f"[queue-summary] {cname}: Apple Music stream-shaped URI with "
                                        f"live queue position {_am_pos} -- classified QUEUE-BACKED, "
                                        f"normal track UI (v2.63)")
                            if not _qb_apple:  # v2.63: queue-backed Apple Music falls through
                                ti = (room_state.get(cname) or {}).get("track_info") or {}
                                _st_entry = {"stream": True,
                                             "stream_label": ("Apple Music session" if _is_apple
                                                              else (ti.get("title") or ti.get("service") or "stream"))}
                                # v2.61 watch (backlog "queue rows=0 during x-sonos-vli
                                # casts"): a live-session cast often coexists with a real
                                # queue the user wants back. Carry the hidden depth in
                                # state (Rule 27: state, not events); log only on change.
                                try:
                                    _st_q = int(dev.queue_size)
                                    if _st_q:
                                        _st_entry["queue_rows_hidden"] = _st_q
                                    if _stream_qrows_seen.get(cname) != _st_q:
                                        _stream_qrows_seen[cname] = _st_q
                                        log(f"[queue-summary] {cname}: stream active, "
                                            f"{_st_q}-row queue retained behind it")
                                except Exception:
                                    pass
                                out[cname] = _st_entry
                                continue
                    except Exception as _mi_err:
                        # can't read media info -> fall through to queue fields
                        if errors is not None:   # [fast-status v2.77] the file keeps its old behaviour (queue fields)
                            errors.append(f"{cname}: media info: {_mi_err}")
                qsize = dev.queue_size
                if not qsize and not active:
                    continue  # stopped + empty queue -> no entry (design §3.3)
                cur_pos = 0
                try:
                    cur_pos = int(dev.get_current_track_info().get("playlist_position", 0))
                except Exception as _cp_err:
                    if errors is not None:   # [fast-status v2.77] the file keeps its old behaviour (position 0)
                        errors.append(f"{cname}: position: {_cp_err}")
                upcoming = []
                try:
                    # get_queue start is 0-indexed; playlist_position is 1-indexed,
                    # so start=cur_pos yields the tracks AFTER the current one.
                    # v2.60: depth 4 -> 8, and items become {"title","artist"} objects
                    # (creator rides along free in the same queue read). Page p3.10+
                    # renders both shapes; older pages only ever saw strings.
                    for it in dev.get_queue(start=cur_pos, max_items=8):
                        t = getattr(it, "title", "") or ""
                        if t:
                            upcoming.append({"title": t,
                                             "artist": getattr(it, "creator", "") or ""})
                except Exception as _up_err:
                    if errors is not None:   # [fast-status v2.77] the file keeps its old behaviour (an empty list)
                        errors.append(f"{cname}: upcoming: {_up_err}")
                prov = _get_queue_provenance(cname) or {}
                _pname, _ptype = prov.get("name", ""), prov.get("type", "")
                _loaded = prov.get("loaded_at")
                out[cname] = {
                    # Absent/unknown provenance -> null label; the page renders
                    # "Queue: N tracks - source unknown" (honest, design §3.3).
                    "provenance_label": (f"{_pname} ({_ptype})" if _pname and _ptype
                                         else (_pname or None)),
                    "container_type": _ptype or None,
                    "container_uri": prov.get("uri") or None,
                    "loaded_at": (datetime.fromtimestamp(_loaded, tz=timezone.utc)
                                  .strftime("%Y-%m-%dT%H:%M:%SZ") if _loaded else None),
                    "track_count": qsize,
                    "current_pos": cur_pos,
                    "upcoming": upcoming,
                    # v2.60: additive sources chain (what our verbs put in this queue)
                    "sources": _get_queue_sources(cname),
                }
            except Exception as qe:
                log(f"[queue-summary] {cname}: {qe}")
                if errors is not None:       # [fast-status v2.77]
                    errors.append(f"{cname}: {qe}")
    except Exception as e:
        log(f"[queue-summary] build failed: {e}")
        if errors is not None:               # [fast-status v2.77]
            errors.append(f"build: {e}")
    return out

def _build_state_payload():
    """Build the state-{house}.json payload from current live state.
    v2.24: Reads from _poll_snapshot instead of calling get_rooms_playing()."""
    # Now playing: derive from room_state (same data source as SSE)
    np = None
    rp = list(_poll_snapshot.get("rooms_playing", []))
    for coord_name, rs in room_state.items():
        if rs and rs.get("track_info"):
            ti = rs["track_info"]
            rooms = ti.get("rooms", [coord_name])
            np = {
                "title": ti.get("title", ""),
                "artist": ti.get("artist", ""),
                "album": ti.get("album", ""),
                "rooms": rooms,
                "service": ti.get("service", ""),
                "uri": ti.get("uri", ""),
                "play_modes": dict(_poll_snapshot.get("play_modes", {})),
                "timestamp": now_iso(),
            }
            break  # first active coordinator

    # v2.51: version + boot_time stamp. state-{house}.json is pushed by the
    # client DIRECTLY to GitHub (bypassing webhooks), so it is the agent's only
    # true PULL channel while a session is open (standing rule 25: webhook
    # events queue behind open sessions). These two fields let the agent verify
    # a fleet update mid-session without waiting for a queued heartbeat.
    _boot_iso = (datetime.fromtimestamp(_service_start_ts, tz=timezone.utc)
                 .strftime("%Y-%m-%dT%H:%M:%SZ")) if _service_start_ts else None
    _sp = {
        "house": house,
        "version": SERVICE_VERSION,
        "boot_time": _boot_iso,
        "last_updated": now_iso(),
        "now_playing": np,
        "rooms_playing": rp,
        "rooms_paused": list(_poll_snapshot.get("rooms_paused", [])),
        "paused_at": dict(_poll_snapshot.get("paused_at", {})),  # v2.54 rider
        "rooms_all": list(_poll_snapshot.get("rooms_all", [])),
        # v2.58 A6: full group topology (coordinator + members + transport state)
        # so cold-load UIs stop falling back to now_playing.rooms for member
        # chips. Level-triggered: published on EVERY push (Rule 27).
        "groups": list(_poll_snapshot.get("groups", [])),
        "volumes": dict(_poll_snapshot.get("volumes", {})),  # v2.63 telemetry (playing rooms)
        "queue_summary": _build_queue_summary(),  # v2.57 queue management (§3.3)
        "recent_tracks": list(_state_ring_buffer),
        # v2.71 [net-fp]: 20-bit k-anonymous WAN IPv4 fingerprint + when it was last
        # observed (geo_house §8 N1/N2). fp null until the first hourly refresh on a
        # fresh install. The raw IP is NEVER published -- see _net_fp_refresh().
        "net": {"fp": _net_fp["fp"], "ts": _net_fp["ts"]},
    }
    # v2.74 [hold]: `delivery` is published ONLY while the webhook is rejecting posts
    # that carry plays (absent otherwise, so the normal file is byte-for-byte what
    # v2.73 wrote). This file goes straight to GitHub, so it is the one channel that
    # still works when the webhook address itself is dead: the agent can read "N
    # plays held since T, last answer HTTP 404" without any event arriving.
    try:
        if _hold["streak"] > 0:
            with pending_buffer_lock:
                _held_n = len(pending_buffer)
            _sp["delivery"] = {
                "held": _held_n,
                "rejections": _hold["streak"],
                "since": _hold_iso(_hold["since"]),
                "last_status": _hold["last_status"],
                "spilled": _hold["spilled"],
            }
    except Exception:
        pass
    return _sp

def _do_state_push():
    """Push state-{house}.json to GitHub. Two API calls: GET SHA + PUT content."""
    global _state_push_sha, _state_push_count
    if not gh_token:
        return  # skip without PAT (60 req/hr too tight for this)
    try:
        payload = _build_state_payload()
        content_json = json.dumps(payload, ensure_ascii=True, separators=(',', ':'))
        content_b64 = base64.b64encode(content_json.encode("utf-8")).decode("ascii")
        filename = f"state-{house}.json"
        url = f"{GITHUB_API_BASE}/{filename}"
        headers = gh_headers()

        # GET current SHA (needed for update; use cached SHA if available)
        sha = _state_push_sha
        if not sha:
            try:
                r = requests.get(url, headers=headers, timeout=10)
                if r.status_code == 200:
                    sha = r.json().get("sha")
                elif r.status_code == 404:
                    sha = None  # file doesn't exist yet, will create
                else:
                    log(f"[state] GET SHA failed: HTTP {r.status_code}")
                    return
            except Exception as e:
                log(f"[state] GET SHA error: {e}")
                return

        # PUT updated content
        body = {"message": "state", "content": content_b64}
        if sha:
            body["sha"] = sha
        try:
            r = requests.put(url, headers=headers, json=body, timeout=15)
            if r.status_code in (200, 201):
                _state_push_sha = r.json().get("content", {}).get("sha")
                _state_push_count += 1
                np_title = payload.get("now_playing", {}).get("title", "none") if payload.get("now_playing") else "none"
                log(f"[state] Pushed state-{house}.json (#{_state_push_count}, np={np_title}, ring={len(_state_ring_buffer)})")
            elif r.status_code == 409:
                # SHA conflict -- clear cached SHA so next push re-fetches
                _state_push_sha = None
                log(f"[state] SHA conflict on push -- will retry next change")
            else:
                log(f"[state] PUT failed: HTTP {r.status_code}")
                _state_push_sha = None  # force re-fetch
        except Exception as e:
            log(f"[state] PUT error: {e}")
            _state_push_sha = None
    except Exception as e:
        log(f"[state] Push error: {e}")

def schedule_state_push():
    """Debounced state push. Resets timer on each call; fires after STATE_PUSH_DEBOUNCE_S."""
    global _state_push_timer
    with _state_push_lock:
        if _state_push_timer:
            _state_push_timer.cancel()
        _state_push_timer = threading.Timer(STATE_PUSH_DEBOUNCE_S, _do_state_push)
        _state_push_timer.daemon = True
        _state_push_timer.start()

# --- NETWORK FINGERPRINT (v2.71) ---------------------------------------------
# [net-fp v2.71] design_geo_house_v1.md §8 (Rev 3, Andrew OK 2026-09-28 09:03 PT).
# WHY: a web page cannot see the Wi-Fi SSID, and Windows Location lies at Vashon
# (the Wi-Fi DB puts the house 2.5 km north, deterministically, on every PC that
# hears the same access points). The one network property every device behind
# this house's router shares AND a page can observe is the public IPv4 (NAT) --
# probe 2026-09-28: laptop on CocoNetz == Mind on the wire == 73.140.12.50; Cap
# Hill is a different Comcast lease. So "on the house Wi-Fi" == "same WAN IPv4".
# WHAT: publish a k-anonymous fingerprint in state-{house}.json (already fetched
# by the page on cold load): fp = sha256('lifelog-net-v1:' + ip)[:5] -- 20 bits.
# The salt is public (page source), so hashing is NOT secrecy -- ~4,100 IPv4s
# share every bucket, which is what keeps a usable house IP out of the public
# repo, while a false match on the page is ~1 in 1M and only consulted after geo
# has already failed. The raw IP stays in this machine's logs, never published.
# WHEN: refreshed hourly on the version-check tick (5 s timeout, fallback echo,
# keep last good); pushed only on change; persisted to net_fp.json so the boot
# state push already carries the last-known value with its honest timestamp.
NET_FP_SALT = "lifelog-net-v1:"
NET_FP_ECHO = ("https://api.ipify.org", "https://ipv4.icanhazip.com")
_net_fp = {"fp": None, "ts": None, "ip": None}   # ip is local-only (logs/health), never in the state file

def _net_fp_path():
    return INSTALL_DIR / "net_fp.json"

def _net_fp_load():
    """Boot: seed from the persisted last-known fingerprint so the boot push isn't blank for 2 min."""
    try:
        p = _net_fp_path()
        if not p.exists():
            log("[net-fp v2.71] no persisted fingerprint yet -- first refresh at boot+2min on the version tick")
            return
        d = json.loads(p.read_text(encoding="utf-8"))
        if d.get("fp") and d.get("ts"):
            _net_fp["fp"], _net_fp["ts"] = str(d["fp"]), str(d["ts"])
            log(f"[net-fp v2.71] loaded last-known fingerprint {_net_fp['fp']} from {_net_fp['ts']} (refresh at boot+2min)")
        else:
            log(f"[net-fp v2.71] persisted file lacks fp/ts -- starting blank: {str(d)[:80]}")
    except Exception as e:
        log(f"[net-fp v2.71] load failed (starting blank): {e}")

def _net_fp_refresh():
    """Fetch WAN IPv4 from an echo service, hash to the 20-bit fingerprint, persist, push state on change.
    Never raises (rides the version-check thread -- a crash here must not kill self-update)."""
    try:
        ip, notes = None, []
        for url in NET_FP_ECHO:
            try:
                r = requests.get(url, timeout=5)
                cand = (r.text or "").strip()
                if r.status_code == 200 and re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", cand):
                    ip = cand
                    break
                notes.append(f"{url} -> HTTP {r.status_code} '{cand[:40]}'")
            except Exception as e:
                notes.append(f"{url} -> {e}")
        if not ip:
            log(f"[net-fp v2.71] WAN IPv4 unavailable this tick ({'; '.join(notes)}) -- keeping last good fp={_net_fp['fp']} @ {_net_fp['ts']}")
            return
        fp = hashlib.sha256((NET_FP_SALT + ip).encode("utf-8")).hexdigest()[:5]
        changed = fp != _net_fp["fp"]
        _net_fp["fp"], _net_fp["ts"], _net_fp["ip"] = fp, now_iso(), ip
        try:
            _net_fp_path().write_text(json.dumps({"fp": fp, "ts": _net_fp["ts"]}), encoding="utf-8")
        except Exception as e:
            log(f"[net-fp v2.71] persist to net_fp.json failed: {e}")
        log(f"[net-fp v2.71] WAN IPv4 {ip} -> fp {fp} ({'CHANGED -- state push scheduled' if changed else 'unchanged'})"
            + (f" (via fallback; {'; '.join(notes)})" if notes else ""))
        if changed:
            schedule_state_push()
    except Exception as e:
        log(f"[net-fp v2.71] refresh ERROR (kept last good fp={_net_fp['fp']}): {e}")

# --- DIAGNOSTIC STATE -------------------------------------------------------
_service_start_ts        = 0.0
_last_command_at         = 0.0
_last_command_action     = ""
_last_command_source     = ""
_commands_received_count = 0
_track_changes           = []   # ring buffer of last 10 track changes [{room, at, track, commanded}]
_ntfy_connected          = False
_ntfy_reconnects         = 0
_ntfy_last_event_ts      = 0.0    # monotonic ts of last ntfy stream event (keepalive or message)
_ntfy_backoff_s          = 0.0    # v2.69: current reconnect backoff (0 = healthy); doubles 2s->60s on short-lived streams, resets on keepalive/message
_last_transport_states   = {}   # room -> state string (updated by get_rooms_playing)
_prev_diag_fingerprint   = ""   # for change detection

# --- UTILITIES --------------------------------------------------------------
# [ROLLBACK-UNSAFE] log(), gh_headers(), gh_get(), gh_decode() are all called by
# self_update_check(). A non-ASCII char in log() crashed v1.44. Keep these ASCII-clean.
def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

LOG_FILE        = INSTALL_DIR / "lifelog_service.log"
_log_write_count = 0
_log_lock        = threading.Lock()

# --- IN-MEMORY LOG RING BUFFER -----------------------------------------------
# DESIGN NOTE: Captures recent log lines so they can ride along on webhook POSTs.
# Last 50 lines included in every heartbeat; full 200-line buffer available via
# 'get_logs' ntfy command. Zero file I/O overhead (appends to deque only).
# ensure_ascii=True used when serializing to avoid cp1252 encoding issues on Windows.
_LOG_RING_MAX    = 500
_log_ring        = deque(maxlen=_LOG_RING_MAX)
_log_ring_lock   = threading.Lock()

# Error-only ring buffer — persists much longer than general logs since errors
# are infrequent. Captures lines containing ERROR, FAIL, Traceback, Exception,
# or similar keywords. Sent alongside recent_logs in every heartbeat.
_ERROR_RING_MAX  = 100
_error_ring      = deque(maxlen=_ERROR_RING_MAX)
_error_ring_lock = threading.Lock()
# v2.48: matching is CASE-INSENSITIVE. The old case-sensitive filter missed
# transport errors like "ntfy stream error" and "ConnectionResetError", so they
# never reached the error ring and were invisible to the watchdog audits.
_ERROR_KEYWORDS  = ("error", "fail", "traceback", "exception", "critical", "crash", "upnp", "http 4", "http 5", "timed out", "refused", "unreachable")
_ERROR_BENIGN    = ("errors: 0", "0 error", "no error", "recent_errors", "error_lines", "(benign no-op)",
                    # v2.50: crash-RECOVERY lines are informational successes, not errors --
                    # "Recovering N buffered track(s) from crash" and "[OK] Flushed ... [crash-recovery]"
                    # matched the "crash" keyword and polluted the error ring for days.
                    # NOTE: deliberately NO blanket "[ok]" token -- "[OK] Flushed ... -> HTTP 500"
                    # is a real error and must still reach the ring. "-> http 200" makes any
                    # success-status line benign regardless of other keyword matches.
                    "recovering ", "-> http 200")  # noise guards; v2.48.2: lines tagged '(benign no-op)' are deliberate non-events, never errors

# Command results ring buffer — structured outcomes for agent-side correlation
_CMD_RESULTS_MAX = 50  # v2.48: 20 -> 50 so command bursts survive until the debounced heartbeat delivers them
_command_results = deque(maxlen=_CMD_RESULTS_MAX)
_command_results_lock = threading.Lock()

def record_command_result(action, success, message, cmd_ts=None, detail=None, queue_op=None, shortcut=None, reconcile=None):
    """Append a structured command outcome to the ring buffer.
    v2.58 A7: queue_op (optional dict) carries coordinator / group_members /
    transport_state / queue_before / queue_after / pos_landed / converted_from
    for queue-affecting verbs, so heartbeat command_results are self-describing
    about WHOSE queue was touched (silent verbs never POST a full result).
    v2.72: shortcut (optional dict) is the run_shortcut PARENT summary --
    {shortcut_id,label,origin,steps[],rooms_played[],elapsed_s,stale_data} --
    read by the webhook handler for its one-line '📱 Shortcuts app · …' report.
    v2.73: reconcile (optional dict) is the topology-ledger row (R10): one per
    reconcile() call -- cause/case/rule/changed/ops/settle_s/converged/before/after --
    persisted agent-side into command_results_log (regroup_class='reconcile')."""
    entry = {
        "action": action,
        "status": "ok" if success else "error",
        "message": message,
        "at": now_iso(),
    }
    if cmd_ts:
        entry["cmd_ts"] = cmd_ts
    if detail:
        entry["detail"] = detail
    if queue_op:
        entry["queue_op"] = queue_op
    if shortcut:
        entry["shortcut"] = shortcut
    if reconcile:
        entry["reconcile"] = reconcile
    # v2.58 A4 FIX (lost clear_queue result, 2026-08-04 03:12Z): seq is assigned
    # AND the entry appended under ONE _delta_lock hold, so build_delta_fields
    # (which snapshots counters + deque under the same lock) can never observe a
    # counted-but-absent entry. Root cause of the loss: the delta builder sliced
    # the deque by COUNT (all_cmds[-cship:]) -- a result appended between the
    # counter snapshot and the deque read displaced an older undelivered entry,
    # which was then committed as delivered without ever shipping.
    global _cmd_total
    with _delta_lock:
        _cmd_total += 1
        entry["seq"] = _cmd_total
        with _command_results_lock:
            _command_results.append(entry)

def get_command_results():
    """Return recent command results for embedding in heartbeats."""
    with _command_results_lock:
        return list(_command_results)

# --- DELTA DELIVERY (v2.49) ---------------------------------------------------
# DESIGN NOTE: deliver-once piggyback payloads. Before v2.49 every webhook POST
# re-shipped 100 log lines + 50 errors + 50 command results (the same ones, over
# and over) — ~64% of every payload was duplicate piggyback. Now each ring has a
# monotonic "total appended" counter and a "delivered" high-water mark; POSTs
# carry only lines/results the agent has NOT yet seen (capped), and the mark
# advances ONLY after an HTTP 2xx (failed POSTs lose nothing — items re-ship on
# the next attempt). Boot/ready heartbeats are exempt for logs (standing rule:
# raw console visibility on boot). get_logs full dump is untouched.
_delta_lock      = threading.Lock()
_log_total       = 0   # incremented in log() for every ring append
_err_total       = 0   # incremented in log() for every error-ring append
_cmd_total       = 0   # incremented in record_command_result()
_log_delivered   = 0
_err_delivered   = 0
_cmd_delivered   = 0
_LOG_DELTA_MAX   = 60  # cap per POST; overflow reported via delta.logs_suppressed
_ERR_DELTA_MAX   = 10
_CMD_DELTA_MAX   = 10
_BOOT_LOG_LINES  = 50  # boot/ready heartbeats always carry last 50 lines (standing rule)
_delta_boot_logged = False

def build_delta_fields(boot=False):
    """Return (fields, snap): piggyback fields containing only undelivered
    log lines / errors / command results, plus a snapshot to pass to
    _delta_commit() after the POST succeeds (HTTP 2xx). If boot=True, logs are
    the last _BOOT_LOG_LINES lines regardless of delivery state."""
    global _delta_boot_logged
    if not _delta_boot_logged:
        _delta_boot_logged = True
        # NOTE: wording avoids _ERROR_KEYWORDS substrings ("err" not "errors")
        # so this info line never lands in the error ring as a false positive.
        log(f"[delta] deliver-once payloads active (caps: logs {_LOG_DELTA_MAX} / err {_ERR_DELTA_MAX} / cmd {_CMD_DELTA_MAX}; boot exempt {_BOOT_LOG_LINES} lines)")
    with _delta_lock:
        lt, et, ct = _log_total, _err_total, _cmd_total
        ld, ed, cd = _log_delivered, _err_delivered, _cmd_delivered
        # v2.58 A4: snapshot the results deque under the SAME lock hold as the
        # counters -- entries are appended with their seq under this lock, so
        # every seq <= ct is guaranteed present in this snapshot.
        with _command_results_lock:
            _cmds_snapshot = list(_command_results)
    fields = {}
    delta_meta = {}
    # Logs
    log_new = max(0, lt - ld)
    if boot:
        fields["recent_logs"] = get_recent_logs(_BOOT_LOG_LINES)
        delta_meta["logs_new"] = log_new
        delta_meta["boot_full_logs"] = True
    else:
        ship = min(log_new, _LOG_DELTA_MAX)
        fields["recent_logs"] = get_recent_logs(ship) if ship else []
        delta_meta["logs_new"] = log_new
        if log_new > ship:
            delta_meta["logs_suppressed"] = log_new - ship  # evicted or over cap; get_logs has the ring
    # Errors
    err_new = max(0, et - ed)
    eship = min(err_new, _ERR_DELTA_MAX)
    fields["recent_errors"] = get_recent_errors(eship) if eship else []
    delta_meta["errors_new"] = err_new
    if err_new > eship:
        delta_meta["errors_suppressed"] = err_new - eship
    # Command results -- v2.58 A4: seq-windowed selection replaces count-based
    # slicing. Only entries with cd < seq <= ct ship; entries appended DURING
    # payload assembly (seq > ct) are excluded here and excluded from the
    # commit, so they ship on the next POST instead of being silently skipped.
    cmd_new = max(0, ct - cd)
    _cmd_undelivered = [e for e in _cmds_snapshot if cd < e.get("seq", 0) <= ct]
    cship = min(len(_cmd_undelivered), _CMD_DELTA_MAX)
    fields["command_results"] = _cmd_undelivered[-cship:] if cship else []
    delta_meta["cmds_new"] = cmd_new
    if cmd_new > cship:
        delta_meta["cmds_suppressed"] = cmd_new - cship
        log(f"[delta] command results over cap or evicted: shipping {cship} of {cmd_new} undelivered (get_logs dump has the full ring)")
    fields["delta"] = delta_meta
    return fields, (lt, et, ct)

def _delta_commit(snap):
    """Advance delivered high-water marks after a successful (2xx) POST.
    Monotonic (max) so out-of-order commits can never move marks backward."""
    global _log_delivered, _err_delivered, _cmd_delivered
    # v2.74: all five 2xx sites (keepalive, flush, flush-cmd result, command result,
    # ready heartbeat) call this and nothing else does, so it is the one place that
    # knows "the webhook just accepted a post". Stamp it for the idle-skip safety
    # net, and end any hold wait early -- the address works, so the next automatic
    # flush may try at once instead of sitting out the rest of a retry step.
    try:
        _hold["last_ok"] = time.time()
        _hold["next_try"] = 0.0
    except Exception:
        pass
    if not snap:
        return
    try:
        lt, et, ct = snap
        with _delta_lock:
            _log_delivered = max(_log_delivered, lt)
            _err_delivered = max(_err_delivered, et)
            _cmd_delivered = max(_cmd_delivered, ct)
    except Exception as _dc_err:
        log(f"[delta] commit failed (payloads will re-ship, no data lost): {_dc_err}")

def delta_pending_counts():
    """Return (undelivered_cmds, undelivered_errors) — used by the purposeful
    debounced-heartbeat gate (v2.49): no undelivered payload = no POST."""
    with _delta_lock:
        return max(0, _cmd_total - _cmd_delivered), max(0, _err_total - _err_delivered)

def _rotate_log_if_needed():
    """Trim log file to last 800 lines if it exceeds 500 KB."""
    try:
        if LOG_FILE.stat().st_size > 500_000:
            lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
            LOG_FILE.write_text("\n".join(lines[-800:]) + "\n", encoding="utf-8")
    except Exception:
        pass

# [honest v2.78 H2] SONG TEXT IS NOT AN ALARM. log() copies every line that holds an alarm
# word (_ERROR_KEYWORDS: error, fail, crash, ...) into the list of problems that rides in
# every check-in. A song called "Even to Win is to Fail" (25 Sept 2026) put ten ordinary
# lines there: the room line, the status block, the state push, "+ Buffered", "+ Coalesced".
# _h2_alarm_text() returns the part of a line the alarm-word test should look at. It knows
# the FEW FIXED SHAPES in which this program prints a song, album or playlist name, and
# takes the name out of the text under test; everything else on the line is still tested
# (a "+ Coalesced" line that ends "(persist FAILED: ...)" is still a problem).
# WHY BY SHAPE AND NOT BY VALUE: hiding "whatever the current title is" anywhere on a line
# would hide a real problem line whenever a song called "Error" or "Crash" is playing.
# A line that does not match its shape EXACTLY is tested whole, as before v2.78 -- so the
# worst this can do is what v2.77 did. Lines NOT covered (they still test the whole line):
# tile labels in [run_shortcut] lines, play_album / search lines, the Bach / Garage pick.
# ASCII only, and it never raises: log() is called by the self-update path.
_H2_ROOM = r"[^|\"\n]{1,80}"
_H2_SHAPES = (
    # (what the line starts with, the exact shape, the groups that are NOT a name)
    ("> ", re.compile(r"^> " + _H2_ROOM + r": \".*\" - .* \[[^\[\]\n]*\]$", re.S), ()),
    ("+ Buffered: \"", re.compile(r"^\+ Buffered: \".*\" - .* \| " + _H2_ROOM + r" \(\d+s\) \[buffer: \d+\]$", re.S), ()),
    # non-greedy on purpose: when in doubt MORE of the line is tested, never less
    ("+ Coalesced: \"", re.compile(r"^\+ Coalesced: \".*?\" - .*? \| \+" + _H2_ROOM + r"? \(rooms: \d+\) \[buffer: \d+\](.*)$", re.S), (1,)),
    ("[state] Pushed state-", re.compile(r"^(\[state\] Pushed state-[\w.-]+ \(#\d+, )np=.*(, ring=\d+\))$", re.S), (1, 2)),
    ("[queue-prov] ", re.compile(r"^(\[queue-prov\] " + _H2_ROOM + r": queue loaded from \w+ )'.*'( \(\S*\))$", re.S), (1, 2)),
    ("[queue-sources] ", re.compile(r"^(\[queue-sources\] " + _H2_ROOM + r": range \[\d+,\d+\] recorded for )'.*'( \(\w+\))$", re.S), (1, 2)),
    ("[queue-sources] ", re.compile(r"^(\[queue-sources\] " + _H2_ROOM + r": \+\w+ )'.*'( \(\d+ entry\(ies\)\))$", re.S), (1, 2)),
    ("[update] retiring in-flight track on ", re.compile(r"^(\[update\] retiring in-flight track on " + _H2_ROOM + r": ).*$", re.S), (1,)),
    ("[history] play_next retiring previous track on ", re.compile(r"^(\[history\] play_next retiring previous track on " + _H2_ROOM + r": ).*$", re.S), (1,)),
)
_H2_STATUS_HEAD = "\n--- Sonos Status ("
_H2_STATUS_SONG = re.compile(r"^  " + _H2_ROOM + r": [A-Z_]+ \| \"")

def _h2_alarm_text(msg, mlow):
    """[honest v2.78 H2] The lower-cased text log() tests for alarm words: `mlow` (the
    whole line) unless the line has one of the fixed shapes that carry a song, album or
    playlist name -- then the line without that name. Never raises (returns `mlow`)."""
    try:
        if msg.startswith(_H2_STATUS_HEAD):
            # the status block is ONE log call of many lines: drop its song lines
            # ('  Room: PLAYING | "title" - artist - album [service]') and the detail
            # line under each ('    -> From: <playlist> | ...'); test all the others
            keep = [ln for ln in msg.split("\n")
                    if not (_H2_STATUS_SONG.match(ln) or ln.startswith("    -> "))]
            return "\n".join(keep).lower()
        for head, shape, groups in _H2_SHAPES:
            if msg.startswith(head):
                m = shape.match(msg)
                if m:
                    return " ".join((m.group(g) or "") for g in groups).lower()
        return mlow
    except Exception:
        return mlow

def log(msg):
    global _log_write_count, _log_total, _err_total
    line = f"[{now_iso()}] {msg}"
    print(line, flush=True)
    # Append to in-memory ring buffer (lock-free deque is thread-safe for appends,
    # but we use a lock for the snapshot reads in get_recent_logs/get_full_logs)
    with _log_ring_lock:
        _log_ring.append(line)
    # v2.49 delta delivery: count every ring append
    with _delta_lock:
        _log_total += 1
    # Also capture to error ring if line matches any error keyword (v2.48: case-insensitive)
    # v2.48.1: skip [DIDL-*] debug dumps — the DIDL XML contains "xmlns:upnp", which
    # matched the case-insensitive "upnp" keyword and flooded the error ring with
    # metadata dumps that aren't errors.
    _mlow = msg.lower()
    # [honest v2.78 H2] the alarm words are looked for in the line WITHOUT the song / album /
    # playlist name it carries (see _h2_alarm_text): "Even to Win is to Fail" is a song.
    # The benign list still sees the whole line, as before.
    _alarm_text = _h2_alarm_text(msg, _mlow)
    if (not _mlow.startswith("[didl-")) and any(kw in _alarm_text for kw in _ERROR_KEYWORDS) and not any(b in _mlow for b in _ERROR_BENIGN):
        with _error_ring_lock:
            _error_ring.append(line)
        # v2.49 delta delivery: count every error-ring append
        with _delta_lock:
            _err_total += 1
    try:
        with _log_lock:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            _log_write_count += 1
            if _log_write_count % 500 == 0:
                _rotate_log_if_needed()
    except Exception:
        pass


def get_recent_logs(n=50):
    """Return last n log lines from ring buffer (for embedding in heartbeats)."""
    with _log_ring_lock:
        lines = list(_log_ring)
    return lines[-n:]


def get_full_logs():
    """Return all log lines in ring buffer (for on-demand get_logs command)."""
    with _log_ring_lock:
        return list(_log_ring)

def get_recent_errors(n=50):
    """Return last n error lines from dedicated error ring buffer."""
    with _error_ring_lock:
        lines = list(_error_ring)
    return lines[-n:]

def gh_headers():
    h = {"Accept": "application/vnd.github.v3+json", "User-Agent": "LifeLog-Service"}
    if gh_token:
        h["Authorization"] = f"token {gh_token}"
    return h

def gh_get(path, retries=1):
    """GET a file from GitHub API. Returns response object or None. Retries once on failure."""
    url = f"{GITHUB_API_BASE}/{path}"
    for attempt in range(retries + 1):
        try:
            r = requests.get(url, headers=gh_headers(), timeout=15)
            if r.status_code == 200:
                return r
            log(f"gh_get {path}: HTTP {r.status_code}{' (retrying)' if attempt < retries else ''}")
        except Exception as e:
            log(f"gh_get error ({path}): {e}{' (retrying)' if attempt < retries else ''}")
        if attempt < retries:
            time.sleep(30)
    return None

def gh_decode(r):
    """Decode base64 GitHub API file content."""
    b64 = r.json().get("content", "").replace("\n", "")
    return base64.b64decode(b64).decode("utf-8")

# --- ERROR REPORTING --------------------------------------------------------
# [ROLLBACK-UNSAFE] post_error() is called by self_update_check() on failure.
_last_error_post = {}  # module -> timestamp of last posted error
ERROR_THROTTLE_SECONDS = 1800  # 30 minutes

def post_error(message, context="", module="service"):
    """POST error to webhook so agent sees it immediately. Throttled: same module suppressed for 30 min."""
    now = time.time()
    last = _last_error_post.get(module, 0)
    if now - last < ERROR_THROTTLE_SECONDS:
        log(f"[error-throttle] Suppressed {module} error (last posted {int(now - last)}s ago)")
        return
    _last_error_post[module] = now
    payload = {
        "type":     "sonos_error",
        "house":    house,
        "computer": computer,
        "message":  message,
        "context":  str(context)[:500],
        "module":   module,
        "version":  SERVICE_VERSION,
        "timestamp": now_iso(),
        # v2.49: trimmed 100->30 / 50->15. Error posts stay OUTSIDE delta
        # accounting on purpose — error context deserves redundant delivery.
        "recent_logs": get_recent_logs(30),
        "recent_errors": get_recent_errors(15),
    }
    try:
        requests.post(WEBHOOK, json=payload, timeout=10)
    except Exception:
        pass

# --- SELF-UPDATE ------------------------------------------------------------
# [ROLLBACK-UNSAFE] *** MOST CRITICAL SECTION ***
# This entire function runs in the OLD version. It downloads the new file, overwrites
# itself, releases the mutex, spawns the new process, and monitors for crash-rollback.
# ANY bug here (encoding, syntax, logic) runs in the currently deployed code, NOT the
# new version. The v1.44 crash was caused by a non-ASCII arrow in a log() call here.
# Rules: (1) 100% ASCII, (2) wrap in try/except, (3) test with OLD version in mind.
def self_update_check():
    """Check VERSION file on GitHub; download + restart if version changed."""
    import ast as _ast
    try:
        r = gh_get("VERSION", retries=1)
        if not r:
            log("Version check: GitHub unavailable (will retry next cycle)")
            return
        latest = gh_decode(r).strip()
        log(f"Version check: GitHub={latest} running={SERVICE_VERSION}")
        if latest == SERVICE_VERSION:
            # Clear any skip_version file if we are now running the target version
            # (e.g. user deployed it via installer)
            skip_path = Path(sys.argv[0]).resolve().parent / "skip_version"
            if skip_path.exists():
                skip_path.unlink(missing_ok=True)
                log("Cleared skip_version (now running target)")
            return
        # -- Skip-version guard: don't retry a version that already crashed --
        skip_path = Path(sys.argv[0]).resolve().parent / "skip_version"
        if skip_path.exists():
            try:
                skip_data = skip_path.read_text(encoding="utf-8").strip()
                # Format: "version|fail_count"
                parts = skip_data.split("|")
                skip_ver = parts[0]
                skip_count = int(parts[1]) if len(parts) > 1 else 1
                if skip_ver == latest:
                    if skip_count >= 2:
                        log(f"Skipping v{latest}: crashed {skip_count}x. Manual restart or new version required.")
                        return
                    else:
                        log(f"Retrying v{latest} (attempt {skip_count + 1}/2)")
                # Different version on GitHub now -- clear the skip file
                elif skip_ver != latest:
                    skip_path.unlink(missing_ok=True)
                    log(f"Cleared skip_version (was {skip_ver}, now trying {latest})")
            except Exception as _se:
                log(f"Warning: bad skip_version file, removing: {_se}")
                skip_path.unlink(missing_ok=True)
        log(f"Update: v{SERVICE_VERSION} -> v{latest}. Downloading...")
        r2 = gh_get("lifelog_service.py", retries=1)
        if not r2:
            log("Download failed -- will retry next cycle")
            post_error(f"Failed to download update v{latest}", module="update")
            return
        new_code = gh_decode(r2)
        # Sanity checks before overwriting
        import hashlib as _hl
        new_hash = _hl.sha256(new_code.encode("utf-8")).hexdigest()[:12]
        log(f"Downloaded: {len(new_code)} bytes, sha256={new_hash}")
        if len(new_code) < 10_000:
            log(f"Update aborted: downloaded file too small ({len(new_code)} bytes) -- likely partial")
            post_error(f"Update v{latest} aborted: file too small ({len(new_code)} bytes)", module="update")
            return
        try:
            _ast.parse(new_code)
        except SyntaxError as se:
            log(f"Update aborted: syntax error in downloaded v{latest}: {se}")
            post_error(f"Update v{latest} aborted: syntax error: {se}", module="update")
            return
        # No version-mismatch check needed: VERSION file IS the source of truth.
        # The .py no longer contains a hardcoded version — it reads VERSION at startup.
        # Compare with current file to detect no-op updates
        try:
            _cur_code = Path(sys.argv[0]).resolve().read_text(encoding="utf-8")
            _cur_hash = _hl.sha256(_cur_code.encode("utf-8")).hexdigest()[:12]
            if _cur_hash == new_hash:
                log(f"[!] Downloaded code is IDENTICAL to running code (both {new_hash}). Possible wrong-file push or stale cache.")
            else:
                log(f"Code diff confirmed: running={_cur_hash} -> new={new_hash}")
        except Exception:
            pass  # non-fatal
        this_path = Path(sys.argv[0]).resolve()
        bak_path = this_path.with_suffix(".py.bak")
        tmp_path = this_path.with_suffix(".py.tmp")
        flag_dir = this_path.parent
        # Save backup of current working version before overwriting
        try:
            import shutil
            shutil.copy2(str(this_path), str(bak_path))
            (flag_dir / "update_in_progress").write_text(
                f"{SERVICE_VERSION}|{latest}", encoding="utf-8"
            )
            log(f"Saved backup: {bak_path}")
        except Exception as be:
            log(f"Warning: couldn't save backup: {be}")
        # Atomic write: write to .tmp then os.replace() -- no partial files
        tmp_path.write_text(new_code, encoding="utf-8")
        os.replace(str(tmp_path), str(this_path))
        # Write VERSION file alongside the .py so the new process reads it at startup
        ver_path = flag_dir / "VERSION"
        ver_path.write_text(latest + "\n", encoding="utf-8")
        log(f"Wrote VERSION file: {ver_path} = {latest}")
        log(f"Updated to v{latest} -- restarting in new window...")
        # v2.44 CRITICAL FIX: flush buffered + in-flight history BEFORE handing off.
        # Previously os._exit(0) discarded pending_buffer and the currently-playing
        # room_state tracks -- guaranteed data loss on every self-update.
        try:
            _now = datetime.now(timezone.utc)
            _h7_close_all(_now)   # [honest v2.78 H7] from here on every record is written at once, as in v2.77
            for _room, _st in list(room_state.items()):
                try:
                    if _st and _st.get("track_key") and _st.get("started_at"):
                        log(f"[update] retiring in-flight track on {_room}: {_st['track_key'][:80]}")
                        _h7_post(_st, _room, _now)   # [honest v2.78 H7] with the rooms that left this song earlier
                except Exception as _rerr:
                    log(f"[update] WARNING: retire failed for {_room}: {_rerr}")
            _h7_sweep(everything=True)   # [honest v2.78 H7] nothing remembered may stay behind in memory
            flush_buffer("pre-update")
            log("[update] pre-update history flush complete")
        except Exception as _ferr:
            log(f"[update] WARNING: pre-update flush failed: {_ferr}")
        # Release the single-instance mutex BEFORE spawning so the new process
        # can acquire it immediately (avoids race where new process starts fast,
        # sees ERROR_ALREADY_EXISTS, and exits with "another instance running").
        global _mutex_handle
        if _mutex_handle is not None:
            try:
                import ctypes as _ctypes
                _ctypes.windll.kernel32.CloseHandle(_mutex_handle)
                _mutex_handle = None
                log("Mutex released for handoff to new process")
            except Exception as _me:
                log(f"Warning: couldn't release mutex: {_me}")
        child = subprocess.Popen(
            [sys.executable, str(this_path)] + sys.argv[1:],
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
        )
        # Monitor the child for 15 seconds -- if it crashes fast, rollback here
        import time as _t
        _t.sleep(15)
        if child.poll() is not None and child.returncode != 0:
            log(f"NEW VERSION CRASHED (exit {child.returncode}) -- rolling back!")
            try:
                import shutil as _sh
                _sh.copy2(str(bak_path), str(this_path))
                (flag_dir / "update_in_progress").unlink(missing_ok=True)
                (flag_dir / "update_started").unlink(missing_ok=True)
                bak_path.unlink(missing_ok=True)
                # Write skip_version to prevent retry loop
                skip_path = flag_dir / "skip_version"
                skip_count = 1
                if skip_path.exists():
                    try:
                        parts = skip_path.read_text(encoding="utf-8").strip().split("|")
                        if parts[0] == latest and len(parts) > 1:
                            skip_count = int(parts[1]) + 1
                    except Exception:
                        pass
                skip_path.write_text(f"{latest}|{skip_count}", encoding="utf-8")
                log(f"Rollback complete -- wrote skip_version={latest} (fail #{skip_count})")
                log("Restarting with previous version...")
                post_error(f"Update v{latest} crashed on startup (exit {child.returncode}). Rolled back to v{SERVICE_VERSION}. Fail #{skip_count}/2.", module="update")
                subprocess.Popen(
                    [sys.executable, str(this_path)] + sys.argv[1:],
                    creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
                )
            except Exception as _rbe:
                log(f"Rollback after spawn-crash failed: {_rbe}")
        os._exit(0)
    except Exception as e:
        log(f"Self-update error: {e}")
        post_error(f"Self-update error: {e}", module="update")

# --- HEARTBEAT HELPERS ------------------------------------------------------
def _build_poll_snapshot(coordinators):
    """Build a single poll snapshot from the coordinator list. Called once per cycle.
    Replaces the old get_rooms_playing() which was called 3x per cycle (~99 HTTP calls).
    Now: one pass over coordinators only (~5-25 calls total)."""
    global _current_play_modes, _current_mute_states, _current_room_volumes, _poll_snapshot, _poll_snapshot_started_ts
    # [fast-status v2.77] a group read made by a command AFTER this moment is newer than
    # anything this snapshot will hold for that group; _fast_flush_decorate compares the two.
    _t_snap0 = time.time()
    if "sonos" not in modules:
        _poll_snapshot = {"rooms_playing": [], "rooms_paused": [], "rooms_all": sorted(current_devices_by_name.keys()),
                          "play_modes": {}, "mute_states": {}, "volumes": {}, "transport_states": {}, "timestamp": now_iso()}
        return
    playing = []
    states = {}
    modes = {}
    mutes = {}
    # v2.63 volume telemetry: per-room volume for PLAYING rooms only (coordinator
    # + visible members). Organic volume changes (Sonos app, hardware buttons)
    # were never captured anywhere — 2 weeks of observations feed per-room
    # medians-while-playing to auto-tune shortcuts.json defaults (D8). Playing
    # rooms only keeps the extra SOAP reads proportional to actual listening.
    vols = {}
    def _read_vol(_d, _n):
        try:
            vols[_n] = int(_d.volume)
        except Exception:
            if _n in _current_room_volumes:  # carry over on transient read failure
                vols[_n] = _current_room_volumes[_n]
    for dev in coordinators:
        name = dev.player_name
        try:
            info = dev.get_current_transport_info()
            state = info.get("current_transport_state", "STOPPED")
            states[name] = state
            # Capture mute state for all coordinators (not just playing ones)
            try:
                mutes[name] = bool(dev.mute)
            except Exception:
                # v2.47.2: carry over last known mute on transient read failure.
                # A vanishing dict key made mute_states != last cycle's dict,
                # firing a spurious status_update SSE every poll (idle chatter bug).
                if name in _current_mute_states:
                    mutes[name] = _current_mute_states[name]
            if state == "PLAYING":
                # Skip TV/line-in passthrough -- soundbars report PLAYING for external audio
                try:
                    track_uri = dev.get_current_track_info().get("uri", "")
                    if track_uri.startswith(("x-sonos-htastream:", "x-rincon-stream:")):
                        states[name] = "PLAYING_TV"
                        continue
                except Exception:
                    pass  # If we can't check, include it
                # Capture play mode for this coordinator (repeat/shuffle status)
                try:
                    mode = dev.play_mode
                    modes[name] = mode
                except Exception:
                    pass
                # v2.58 Phase B: observed PLAYING transport counts as a queue
                # touch (a playing queue is by definition not stale). persist=False
                # -> in-memory stamp every poll, disk write throttled to 60s.
                _touch_queue(name, persist=False)
                # Coordinator is playing -- add it and all grouped members.
                # v2.36: Simplified — use dev.group.members directly (same as get_track_info).
                # Old IP-verification code silently dropped members when SoCo cache was stale.
                playing.append(name)
                _read_vol(dev, name)  # v2.63 volume telemetry (playing coordinator)
                if dev.group:
                    try:
                        for member in dev.group.members:
                            # v2.54 rider: bonded/invisible units (Sub, stereo-pair
                            # slaves) leak into rooms lists via group membership —
                            # discovery excludes them but group.members does not.
                            if not getattr(member, "is_visible", True):
                                continue
                            mname = member.player_name
                            if mname == name:
                                continue
                            playing.append(mname)
                            _read_vol(member, mname)  # v2.63 volume telemetry (playing member)
                            if mname not in current_devices_by_name:
                                current_devices_by_name[mname] = member
                    except Exception as e:
                        log(f"[snapshot] group member enumeration error for {name}: {e}")
            elif state == "PAUSED_PLAYBACK":
                pass  # captured in states dict, used for rooms_paused below
        except Exception as e:
            states[name] = f"ERROR:{e}"
            # v2.47.2: transport-info failure also skipped the mute read —
            # carry over last known mute so the key doesn't flap out of the dict.
            if name in _current_mute_states:
                mutes[name] = _current_mute_states[name]

    _last_transport_states.clear()
    _last_transport_states.update(states)
    _current_play_modes = modes
    _current_mute_states = mutes

    rooms_playing = sorted(set(playing))
    rooms_paused = sorted(
        name for name, st in states.items()
        if st == "PAUSED_PLAYBACK" and name not in rooms_playing
    )

    # v2.54 rider: stamp WHEN each room entered paused state, so the UI can show
    # real pause ages on cold load instead of history-approximated ones. A room
    # keeps its original stamp while it stays paused; leaving paused clears it.
    _now_stamp = now_iso()
    for _pr in rooms_paused:
        if _pr not in _paused_at_by_room:
            _paused_at_by_room[_pr] = _now_stamp
    for _pr in list(_paused_at_by_room.keys()):
        if _pr not in rooms_paused:
            del _paused_at_by_room[_pr]

    # v2.53: capture FULL group topology for ALL coordinators, regardless of
    # transport state. Before this, group members were only enumerated for
    # PLAYING coordinators — a paused/stopped group degraded to its bare
    # coordinator name on the wire, so the UI showed 2 chips when 5 rooms were
    # grouped (2026-07-22 bug). groups = [{"coordinator", "members", "state"}].
    groups = []
    for dev in coordinators:
        name = dev.player_name
        members = [name]
        try:
            if dev.group:
                # v2.54 rider: filter invisible bonded units (Sub/pair slaves) and
                # dedupe — bonded pairs share a player_name, producing the
                # "Garage, Garage" duplicate chips seen in the relay payload.
                _vis = [m for m in dev.group.members if getattr(m, "is_visible", True)]
                members = sorted(set(m.player_name for m in _vis))
                for m in _vis:
                    if m.player_name not in current_devices_by_name:
                        current_devices_by_name[m.player_name] = m
        except Exception as e:
            log(f"[snapshot] group topology enumeration error for {name}: {e}")
        groups.append({
            "coordinator": name,
            "members": members,
            "state": states.get(name, "UNKNOWN"),
        })
    groups.sort(key=lambda g: g["coordinator"])

    # [fast-status v2.77] stamp first, snapshot second: a live message built between the two
    # lines then shows the older snapshot uncorrected (as v2.76 did) rather than a newer
    # snapshot "corrected" by a read that is older than it.
    _poll_snapshot_started_ts = _t_snap0
    _poll_snapshot = {
        "rooms_playing": rooms_playing,
        "rooms_paused": rooms_paused,
        "paused_at": dict(_paused_at_by_room),  # v2.54 rider
        "rooms_all": sorted(current_devices_by_name.keys()),
        "groups": groups,
        "play_modes": dict(modes),
        "mute_states": dict(mutes),
        "volumes": dict(vols),    # v2.63: playing rooms only
        "transport_states": dict(states),
        "timestamp": now_iso(),
    }
    _current_room_volumes = vols  # v2.63: carry-over source for transient read failures

    # v2.53: topology change detection — any regroup (from ANY controller:
    # native Sonos app, us, Alexa) fires a "topology" SSE event so every open
    # page updates its chips without a manual refresh. Signature deliberately
    # ignores transport state (play/pause is status_update's job, Rule 5).
    global _last_topology_sig
    try:
        sig = json.dumps([[g["coordinator"], g["members"]] for g in groups])
        if _last_topology_sig is not None and sig != _last_topology_sig:
            log(f"[topology] group change detected -> SSE topology event")
            publish_ui_event("topology", {})
        _last_topology_sig = sig
    except Exception as e:
        log(f"[topology] change detection error: {e}")


def get_rooms_playing():
    """Returns rooms_playing from the cached poll snapshot.
    v2.24: No longer queries speakers directly — reads from _poll_snapshot
    built once per cycle by _build_poll_snapshot()."""
    return list(_poll_snapshot.get("rooms_playing", []))


# --- DAILY VOLUME RESET (v2.66, D10 — Andrew 2026-08-22) ----------------------
# Once per day (first poll cycle at/after 04:00 Seattle time), every room that is
# NOT actively playing is set back to its default volume from the published
# shortcuts.json defaults.volume_by_room table — the same single source of truth
# used by play.ts, the page's D10 tap-time inheritance, and join-volume. Between
# sessions, "default" actually means something again: yesterday's cranked room
# doesn't ambush today's first play.
# Design is level-triggered (Rule 27): the enforced STATE is "idle rooms sit at
# their defaults today". [honest v2.78 H6] A mid-day restart used to re-run the sweep
# (the day flag lived in memory only) and that was NOT harmless: it put back every idle
# room's volume that had been changed since 4 AM. The completed day is now also kept in
# vol_reset_done.json and read once after a start. Fetch failure = quiet retry next poll cycle (the day
# flag is only stamped after a completed sweep). Rooms in a PLAYING/TRANSITIONING
# group are never touched (no mid-listen volume yanks); they get caught the next
# day if idle then.
_VOL_RESET_HOUR = 4          # Seattle-local hour the daily window opens
_vol_reset_done_date = None  # Seattle date str of last COMPLETED sweep (in-memory)

def _fetch_volume_defaults():
    """Fetch defaults.volume_by_room (+ volume_fallback) from published
    shortcuts.json. Returns (dict, fallback) or (None, None) on any failure."""
    try:
        r = requests.get("https://shumania.github.io/lifelog/shortcuts.json",
                         params={"t": int(time.time())}, timeout=10)
        r.raise_for_status()
        d = r.json().get("defaults") or {}
        vbr = d.get("volume_by_room") or {}
        fb = int(d.get("volume_fallback") or 18)
        if not vbr:
            log("[vol-reset] shortcuts.json has no defaults.volume_by_room -- skipping")
            return None, None
        return vbr, fb
    except Exception as e:
        log(f"[vol-reset] defaults fetch failed ({e}) -- will retry next cycle")
        return None, None

def maybe_daily_volume_reset():
    """Called once per Sonos poll cycle. No-op except the first cycle at/after
    04:00 America/Los_Angeles each day (and any retry cycles after a fetch fail)."""
    global _vol_reset_done_date
    try:
        if "sonos" not in modules or not _poll_snapshot or not current_devices_by_name:
            return
        try:
            from zoneinfo import ZoneInfo
            now_local = datetime.now(ZoneInfo("America/Los_Angeles"))
        except Exception:
            import pytz
            now_local = datetime.now(pytz.timezone("America/Los_Angeles"))
        if now_local.hour < _VOL_RESET_HOUR:
            return
        today = now_local.strftime("%Y-%m-%d")
        if _vol_reset_done_date is None:
            # [honest v2.78 H6] first look after a start: did today's sweep run before the restart?
            _vol_reset_done_date = _h6_load_done_date(today)
        if _vol_reset_done_date == today:
            return
        vbr, fb = _fetch_volume_defaults()
        if vbr is None:
            return  # level-triggered: retry next poll cycle until the fetch lands
        # Busy = every member (and coordinator) of any PLAYING/TRANSITIONING group.
        busy = set()
        for g in (_poll_snapshot.get("groups") or []):
            if g.get("state") in ("PLAYING", "TRANSITIONING"):
                busy.update(g.get("members") or [])
                busy.add(g.get("coordinator"))
        changed, skipped_busy, already, errors = [], [], 0, 0
        for room, dev in sorted(current_devices_by_name.items()):
            if room in busy:
                skipped_busy.append(room)
                continue
            target = int(vbr.get(room, fb))
            try:
                cur = int(dev.volume)
                if cur == target:
                    already += 1
                    continue
                dev.volume = target
                changed.append(f"{room} {cur}->{target}")
            except Exception as e:
                errors += 1
                log(f"[vol-reset] {room}: ERROR {e}")
        _vol_reset_done_date = today  # stamp only after a completed sweep
        _h6_save_done_date(today)     # [honest v2.78 H6] ...and on disk, so a restart later today does not run it again
        log(f"[vol-reset] daily sweep done ({today}): {len(changed)} reset"
            + (f" [{'; '.join(changed)}]" if changed else "")
            + f" | {already} already at default"
            + (f" | busy skipped: {', '.join(sorted(skipped_busy))}" if skipped_busy else "")
            + (f" | {errors} error(s)" if errors else ""))
    except Exception as e:
        log(f"[vol-reset] sweep error: {e}")


# --- DIAGNOSTIC STATUS BLOCK ------------------------------------------------
def _format_age(seconds):
    """Format age in human-readable form."""
    if seconds is None:
        return "never"
    s = int(seconds)
    if s < 60:
        return f"{s}s ago"
    elif s < 3600:
        return f"{s // 60}m ago"
    else:
        h = s // 3600
        m = (s % 3600) // 60
        return f"{h}h{m}m ago" if m else f"{h}h ago"


def _format_service(svc):
    """Short service label for display."""
    if not svc:
        return ""
    MAP = {"sonos_spotify": "Spotify", "sonos_apple_music": "Apple Music",
           "sonos_qobuz": "Qobuz", "sonos_tunein": "TuneIn", "sonos_radio": "Radio"}
    return MAP.get(svc, svc.replace("sonos_", "").title())


def build_status_snapshot():
    """Build structured diagnostic snapshot from current module state.
    Returns a dict suitable for JSON serialization (future webhook upload)
    or console formatting. Makes ZERO soco calls -- reads only from
    module-level state populated by the normal poll loop."""
    now = time.time()

    # Build room details from room_state + transport states
    active_rooms = []
    stopped_names = []
    grouped_members = set()  # rooms shown as part of a group (skip in stopped)

    all_rooms = sorted(set(room_state.keys()) | set(_last_transport_states.keys()))

    for room_name in all_rooms:
        rs = room_state.get(room_name)
        transport = _last_transport_states.get(room_name, "UNKNOWN")

        entry = {"room": room_name, "state": transport}

        if rs and rs.get("track_info"):
            ti = rs["track_info"]
            entry["track"] = ti.get("title", "")
            entry["artist"] = ti.get("artist", "")
            entry["album"] = ti.get("album", "")
            entry["service"] = ti.get("service", "")
            entry["uri"] = (ti.get("uri", "") or "")[:80]
            ctx = ti.get("container")
            if ctx and isinstance(ctx, dict) and ctx.get("container_name"):
                entry["container"] = ctx["container_name"]
            members = ti.get("rooms", [room_name])
            entry["rooms_in_group"] = members
            entry["coordinator"] = ti.get("coordinator", room_name)
            for m in members:
                if m != room_name:
                    grouped_members.add(m)

        if room_name in _current_play_modes:
            entry["play_mode"] = _current_play_modes[room_name]

        if transport in ("PLAYING", "PAUSED_PLAYBACK", "PLAYING_TV", "TRANSITIONING"):
            active_rooms.append(entry)
        elif transport == "GROUPED_MEMBER_SKIP":
            grouped_members.add(room_name)
        else:
            stopped_names.append(room_name)

    # Remove grouped members from stopped list (they are shown with their coordinator)
    stopped_names = [n for n in stopped_names if n not in grouped_members]

    # Buffer state
    with pending_buffer_lock:
        buf_count = len(pending_buffer)

    snapshot = {
        "diag_version": 1,
        "timestamp": now,
        "uptime_s": now - _service_start_ts if _service_start_ts else 0,
        "active_rooms": active_rooms,
        "stopped_rooms": stopped_names,
        "last_command": {
            "action": _last_command_action,
            "at": _last_command_at,
            "age_s": now - _last_command_at if _last_command_at else None,
            "source": _last_command_source,
        },
        "commands_total": _commands_received_count,
        "buffer": {
            "count": buf_count,
            "last_added_age_s": now - last_track_added_ts if last_track_added_ts else None,
            "last_post_age_s": now - last_post_ts if last_post_ts else None,
        },
        "sse": {
            "last_publish_age_s": now - _sse_last_send_ts if _sse_last_send_ts else None,
            "consecutive_429": _sse_consecutive_429,
            "backoff_remaining_s": max(0, int(_sse_backoff_until - now)) if _sse_backoff_until else 0,
            "topic": ntfy_ui_topic,
            "send_attempts": _sse_send_attempts,
        },
        "speakers": {
            "offline_names": list(speaker_offline_since.keys()),
            "offline_ips": len(_offline_ips),
        },
        "ntfy": {
            "connected": _ntfy_connected,
            "reconnects": _ntfy_reconnects,
            # v2.45: populate staleness age so the [STALE] diagnostic can actually fire
            "last_event_age_s": int(time.time() - _ntfy_last_event_ts) if _ntfy_last_event_ts else None,
            # v2.69: current reconnect backoff — 0 when healthy; >0 means connections are dying young (Rule 27: state, not events)
            "backoff_s": int(_ntfy_backoff_s),
        },
        # v2.71 [net-fp]: fingerprint as published + the raw WAN IP (heartbeat/DB only,
        # never the public state file) so the agent can audit a page mismatch report.
        "net": {"fp": _net_fp["fp"], "ts": _net_fp["ts"], "ip": _net_fp["ip"]},
        "track_changes": list(_track_changes[-5:]),
    }

    # Check skip_version file
    skip_path = INSTALL_DIR / "skip_version"
    if skip_path.exists():
        try:
            snapshot["skip_version"] = skip_path.read_text(encoding="utf-8").strip()
        except Exception:
            snapshot["skip_version"] = "exists"

    return snapshot


def format_status_log(snapshot):
    """Render structured snapshot as pretty console text for local debugging."""
    lines = []

    # Header with Seattle time + uptime
    try:
        from zoneinfo import ZoneInfo
        seattle = datetime.now(ZoneInfo("America/Los_Angeles"))
        time_str = seattle.strftime("%H:%M:%S %Z")
    except Exception:
        time_str = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")

    uptime_s = snapshot.get("uptime_s", 0)
    if uptime_s < 3600:
        up_str = f"{int(uptime_s) // 60}m"
    else:
        h = int(uptime_s) // 3600
        m = (int(uptime_s) % 3600) // 60
        up_str = f"{h}h{m}m"
    lines.append(f"--- Sonos Status ({time_str}) | up {up_str} ---")

    # Active rooms with detail
    for r in snapshot.get("active_rooms", []):
        state = r["state"]
        room = r["room"]

        if state == "PLAYING_TV":
            lines.append(f"  {room}: PLAYING_TV (HDMI)")
            continue

        state_label = "PLAYING" if state == "PLAYING" else "PAUSED" if "PAUSE" in state else state
        track = r.get("track", "?")
        artist = r.get("artist", "?")
        album = r.get("album", "")
        svc = _format_service(r.get("service", ""))

        line = f'  {room}: {state_label} | "{track}" - {artist}'
        if album:
            line += f" - {album}"
        if svc:
            line += f" [{svc}]"
        lines.append(line)

        # Second line: container + play mode + group
        details = []
        if r.get("container"):
            details.append(f"From: {r['container']}")
        mode = r.get("play_mode", "NORMAL")
        if mode and mode != "NORMAL":
            details.append(mode)
        members = r.get("rooms_in_group", [])
        if len(members) > 1:
            others = [m for m in members if m != room]
            if others:
                details.append(f"Group: +{', +'.join(others)}")
        if details:
            lines.append(f"    -> {' | '.join(details)}")

    # Stopped rooms (collapsed)
    stopped = snapshot.get("stopped_rooms", [])
    if stopped:
        lines.append(f"  ({len(stopped)} rooms stopped)")

    # Command summary
    cmd = snapshot.get("last_command", {})
    if cmd.get("action"):
        cmd_str = f"Last cmd: {cmd['action']} {_format_age(cmd.get('age_s'))} ({cmd.get('source', '?')})"
    else:
        cmd_str = "Last cmd: none"
    cmd_str += f" | Total: {snapshot.get('commands_total', 0)}"
    lines.append(f"  {cmd_str}")

    # Buffer + SSE summary
    buf = snapshot.get("buffer", {})
    buf_str = f"Buffer: {buf.get('count', 0)} pending"
    if buf.get("last_added_age_s") is not None:
        buf_str += f", added {_format_age(buf['last_added_age_s'])}"
    if buf.get("last_post_age_s") is not None:
        buf_str += f" | POST {_format_age(buf['last_post_age_s'])}"
    sse = snapshot.get("sse", {})
    if sse.get("last_publish_age_s") is not None:
        buf_str += f" | SSE {_format_age(sse['last_publish_age_s'])}"
    lines.append(f"  {buf_str}")

    # Speaker health (only if issues)
    speakers = snapshot.get("speakers", {})
    offline = speakers.get("offline_names", [])
    if offline:
        lines.append(f"  [WARN] Speakers offline: {', '.join(offline)}")

    # ntfy health — always show
    ntfy = snapshot.get("ntfy", {})
    if ntfy.get("connected"):
        age = ntfy.get("last_event_age_s")
        age_str = _format_age(age) if age is not None else "?"
        ntfy_str = f"  ntfy: connected | last event {age_str}"
        if age is not None and age > 120:
            ntfy_str += " [STALE]"
        lines.append(ntfy_str)
    else:
        lines.append(f"  [WARN] ntfy disconnected (reconnects: {ntfy.get('reconnects', 0)})")

    # skip_version warning
    if snapshot.get("skip_version"):
        lines.append(f"  [WARN] skip_version: {snapshot['skip_version']}")

    # Recent track changes (last 3)
    changes = snapshot.get("track_changes", [])
    if changes:
        recent = changes[-3:]
        change_parts = []
        now = time.time()
        for c in recent:
            age = _format_age(now - c["at"])
            tag = "cmd" if c.get("commanded") else "organic"
            change_parts.append(f"{c['room']} {age} ({tag})")
        lines.append(f"  Changes: {' | '.join(change_parts)}")

    return "\n".join(lines)


def _diag_fingerprint(snapshot):
    """Generate a fingerprint for change detection."""
    parts = []
    for r in snapshot.get("active_rooms", []):
        parts.append(f"{r['room']}:{r['state']}:{r.get('track','')}")
    parts.append(f"stopped:{len(snapshot.get('stopped_rooms', []))}")
    parts.append(f"buf:{snapshot.get('buffer', {}).get('count', 0)}")
    parts.append(f"cmd:{snapshot.get('commands_total', 0)}")
    parts.append(f"tc:{len(snapshot.get('track_changes', []))}")
    return "|".join(parts)


def _log_diagnostic_status():
    """Build snapshot, check for changes, log if changed."""
    global _prev_diag_fingerprint
    try:
        snapshot = build_status_snapshot()
        fp = _diag_fingerprint(snapshot)
        if fp != _prev_diag_fingerprint:
            _prev_diag_fingerprint = fp
            log("\n" + format_status_log(snapshot))
    except Exception as e:
        log(f"[diag] Error building status: {e}")

# Module-level var: room that was just commanded (set by play handler, cleared after heartbeat)
_just_commanded_room = None

def heartbeat_fields(boot=False):
    """Return standard heartbeat dict to embed in any outbound payload."""
    boot_iso = datetime.fromtimestamp(_service_start_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    fields = {
        "client_id":       client_id,
        "client_type":     "lifelog_service",
        "house":           house,
        "version":         SERVICE_VERSION,
        "boot_time":       boot_iso,
        "modules":         modules,
        "computer":        computer,
        "sonos_capable":   "sonos" in modules,
        "sonos_commander": sonos_commander if "sonos" in modules else False,
        "timestamp":       now_iso(),
    }
    if "sonos" in modules:
        # v2.24: Read from poll snapshot instead of querying speakers
        fields["rooms_playing"] = list(_poll_snapshot.get("rooms_playing", []))
        fields["rooms_paused"] = list(_poll_snapshot.get("rooms_paused", []))
        fields["paused_at"] = dict(_poll_snapshot.get("paused_at", {}))  # v2.54 rider
        fields["rooms_all"] = list(_poll_snapshot.get("rooms_all", []))
    # SSE diagnostic state — visible in webhook heartbeats
    fields["sse_state"] = {
        "consecutive_429": _sse_consecutive_429,
        "backoff_remaining_s": max(0, int(_sse_backoff_until - time.time())) if _sse_backoff_until else 0,
        "last_send_age_s": int(time.time() - _sse_last_send_ts) if _sse_last_send_ts else None,
        "send_attempts": _sse_send_attempts,
        "topic": ntfy_ui_topic,
    }
    # Now-playing tracks — same data as SSE, for webhook consumers (wellness check, etc.)
    np_tracks = []
    for coord_name in list(_last_ui_track.keys()):
        rs = room_state.get(coord_name)
        if rs and rs.get("track_info"):
            ti = rs["track_info"]
            np_tracks.append({
                "title": ti.get("title", ""),
                "artist": ti.get("artist", ""),
                "album": ti.get("album", ""),
                "rooms": ti.get("rooms", [coord_name]),
                "service": ti.get("service", ""),
                "uri": ti.get("uri", ""),
            })
    if np_tracks:
        fields["now_playing_tracks"] = np_tracks
    # v2.49: piggyback payloads are DELTAS — only lines/results the agent hasn't
    # seen yet ride along (boot=True ships last 50 log lines per standing rule).
    # POST sites must pop fields["_delta_snap"] before sending and pass it to
    # _delta_commit() after HTTP 2xx; skipping the commit only means re-shipping.
    _dfields, _dsnap = build_delta_fields(boot=boot)
    fields.update(_dfields)
    fields["_delta_snap"] = list(_dsnap)
    return fields

# v2.49: the v2.48 pure-idle trimming state is gone — delta delivery makes every
# idle payload near-empty by construction. hb_light survives as a flag only.

def _send_heartbeat(idle_keepalive=False):
    """POST one standalone heartbeat. Returns "sent" | "skipped" | "failed".
    v2.74 [idle-skip]: idle_keepalive=True is passed ONLY by the 4-h keepalive in
    _heartbeat_thread_inner(); then a pure-idle payload is not POSTed unless
    _idle_keepalive_decision() says so. Every other caller (the debounced state
    heartbeat) posts exactly as before."""
    sse_relay = build_sse_relay_payload()
    payload = {"type": "heartbeat"}
    fields = heartbeat_fields()
    snap = fields.pop("_delta_snap", None)  # v2.49: never ship the snapshot
    try:
        _pend_cmds, _pend_errs = delta_pending_counts()
        if (not (fields.get("rooms_playing") or []) and not fields.get("now_playing_tracks")
                and _pend_cmds == 0 and _pend_errs == 0):
            fields["hb_light"] = True
            log("* Heartbeat: pure-idle (delta payload near-empty)")
    except Exception as _le:
        log(f"* Heartbeat: light-flag check failed ({_le}) -- sending anyway")
    # v2.74 [idle-skip]: the test below is the old webhook filter, clause for clause,
    # evaluated on the very payload that would have been POSTed: hb_light, nothing
    # playing, no now-playing tracks, no undelivered error lines, no undelivered
    # command results, not a boot heartbeat. (The Seattle-hour clause lives in
    # _idle_keepalive_decision.) Nothing is committed on a skip, so undelivered log
    # lines simply ride on the next real POST.
    if idle_keepalive:
        try:
            _pure_idle = (fields.get("hb_light") is True
                          and not (fields.get("rooms_playing") or [])
                          and not fields.get("now_playing_tracks")
                          and not fields.get("recent_errors")
                          and not fields.get("command_results")
                          and not (fields.get("delta") or {}).get("boot_full_logs"))
            if _pure_idle:
                _post, _why = _idle_keepalive_decision()
                if not _post:
                    log(f"[idle-skip v2.74] pure-idle keepalive NOT posted ({_why}) -- nothing to report; next look in {HEARTBEAT_FALLBACK_SECS // 3600}h")
                    return "skipped"
                log(f"[idle-skip v2.74] pure-idle keepalive posted ({_why})")
        except Exception as _ie:
            log(f"[idle-skip v2.74] skip check raised ({_ie}) -- sending anyway")
    payload.update(fields)
    if sse_relay:
        payload["sse_relay"] = sse_relay
    try:
        r = requests.post(WEBHOOK, json=payload, timeout=10)
        log(f"* Heartbeat (standalone) -> HTTP {r.status_code}")
        if 200 <= r.status_code < 300:
            _delta_commit(snap)  # v2.49: mark piggyback delivered
            return "sent"
        return "failed"
    except Exception as e:
        log(f"Heartbeat failed: {e}")
        return "failed"

# --- BUFFER FLUSH ------------------------------------------------------------
# --- NTFY UI PUSH (real-time browser SSE) — v1.70 bundled architecture ------
# DESIGN NOTE: Option B bundler — multiple events within a debounce window
# merge into a single ntfy message. Every outbound message carries full state
# (rooms_playing, play_modes, now_playing_tracks). Track changes are urgent
# (3s debounce), periodic snapshots provide keepalive (15 min).
# Budget: ~50 track events/day + ~96 snapshots/day = ~146/day (within ntfy 250/day).
_sse_bundle       = {}                # accumulated payload fields
_sse_bundle_lock  = threading.Lock()
_sse_flush_timer  = None              # threading.Timer for debounced flush
_sse_last_send_ts = 0.0               # epoch of last actual ntfy POST
_sse_backoff_until = 0.0              # epoch — skip all sends until this time (429 backoff)
_sse_consecutive_429 = 0              # count consecutive 429 failures for exponential backoff
_sse_send_attempts = 0                # total flush attempts since startup (diagnostic)
SSE_DEBOUNCE_S    = 3.0               # merge window — events within 3s collapse into one message
SSE_MIN_GAP_S     = 15.0              # absolute floor between sends — 240/hr max, under ntfy 250/hr limit
SSE_BACKOFF_STEPS = [30, 120, 300, 600, 900, 1800]  # 30s, 2m, 5m, 10m, 15m, 30m (caps at 30m)

# --- [sse-urgent v2.76] ANSWERS TO A TAP SKIP THE FLOOR (Andrew 2026-12-03) ------------
# WHY: a tile's verdict (shortcut_result) and a failed command (command_error) rode the
# bundler like any state wiggle: 3 s debounce, then up to 15 s behind the previous send.
# 2026-12-03 Cap Hill: KCRW ran 4.8 s, its verdict left 11.3 s after the tap, and the
# page kept every tile locked until it arrived ("A shortcut is already running").
# WHAT: publish_ui_event(..., urgent=True) arms a flush SSE_URGENT_DEBOUNCE_S out that a
# later non-urgent event cannot push back (the tile worker publishes shortcut_result and
# status_update back to back). An urgent send does NOT advance _sse_last_send_ts, so the
# poller's own now_playing push keeps its normal slot instead of waiting 15 s behind the
# verdict. Rule 11 budget: at most SSE_URGENT_MAX_PER_MIN urgent sends per rolling 60 s;
# past that an "urgent" event simply rides the normal schedule. 429 backoff and the
# quiet-hours gate apply unchanged. The 15 s floor itself dates from the free ntfy tier
# (250 messages/day); the account is on a 20,000/day tier (read 2026-12-03), so six
# extra sends a minute at the very worst are well inside it.
SSE_URGENT_DEBOUNCE_S  = 0.4
SSE_URGENT_MAX_PER_MIN = 6
_sse_urgent_sends = deque(maxlen=64)  # epochs of urgent sends (rolling budget)
_sse_urgent_due   = 0.0               # epoch an armed urgent flush is due; 0 = none armed
_sse_sched_lock   = threading.Lock()  # guards _sse_flush_timer / _sse_urgent_due

# --- v2.56 SSE LIVE HISTORY (design_sse_live_history_v1.md Rev 2, Rule 27) ---
# D1: every SSE push carries pending_session — a compact STATE SNAPSHOT of the
#     history buffer (never deltas: any push may be lost; the next carries all).
# D2: trim ladder under SSE_BODY_BUDGET — (1) strip art, (2) cap rows stepwise,
#     floor = freshness fields only. Verbose log at every step (no silent trims).
# D8: pending_count / buffer_head_ts / boot_id ride EVERY push, never trimmed.
# Measured 2026-07-30 (design step 0): ntfy.sh flips body->attachment at 4096
# bytes (4079 = body, 4183 = attachment). Budget = 3072 (25% headroom).
SSE_BODY_BUDGET   = 3072
_SSE_PENDING_CAPS = (12, 8, 6, 4, 3, 2, 1)  # D2 step-2 row caps, tried in order

def _compact_pending_rows():
    """Map pending_buffer items to compact wire rows (design §4). Never raises."""
    with pending_buffer_lock:
        items = list(pending_buffer)
    rows = []
    for it in items:
        try:
            row = {"t": it.get("title", ""), "a": it.get("artist", ""),
                   "al": it.get("album", "")}
            try:
                row["s"] = int(datetime.strptime(it.get("started_at", ""), "%Y-%m-%dT%H:%M:%SZ")
                               .replace(tzinfo=timezone.utc).timestamp())
            except Exception:
                row["s"] = int(it.get("_buffered_at") or time.time())
            row["d"] = int(it.get("duration_played_seconds") or 0)
            row["rm"] = it.get("rooms") or ([it.get("room")] if it.get("room") else [])
            uri = it.get("uri") or ""
            if uri:
                row["u"] = uri
            if uri.startswith("spotify:track:"):
                row["id"] = uri.rsplit(":", 1)[-1]
            art = it.get("didl_album_art_uri") or ""
            if art.startswith("https://"):
                row["art"] = art  # public URLs only; speaker-LAN getaa URLs are dead off-LAN
            cx = it.get("container_name") or ""
            # v2.59 V-2 (C2/Q4): prefer the decoded spotify_context as cu so the
            # page's stale-container guard can judge x-rincon-cpcontainer loads
            # (S1: real Enqueued containers are x-* and were dropped from the
            # wire, blinding the guard). Never send raw x-* URIs as cu.
            cu = it.get("spotify_context") or it.get("container_uri") or ""
            if cx: row["cx"] = cx
            if cu and not cu.startswith("x-"): row["cu"] = cu
            rows.append(row)
        except Exception as e:
            log(f"[sse-pending] row compact failed (skipping item): {e}")
    return rows

def _attach_pending_session(payload):
    """v2.56 D1/D2/D8: attach the pending_session snapshot + always-on freshness
    fields to an outbound SSE payload, trimming to SSE_BODY_BUDGET. Never raises —
    live-history decoration must never break the push that carries it."""
    try:
        rows = _compact_pending_rows()
        # D8 freshness fields FIRST — they survive every trim and any row failure.
        payload["pending_count"] = len(rows)
        payload["buffer_head_ts"] = (min(r.get("s", 0) for r in rows) if rows else None)
        payload["boot_id"] = int(_service_start_ts) if _service_start_ts else None
        if not rows:
            payload["pending_session"] = []
            return
        def _sz(p):
            try: return len(json.dumps(p).encode("utf-8"))
            except Exception: return SSE_BODY_BUDGET + 1
        payload["pending_session"] = rows
        sz = _sz(payload)
        if sz <= SSE_BODY_BUDGET:
            log(f"[sse-pending] snapshot: {len(rows)} rows, {sz}B (fits)")
            return
        # D2 step 1: strip art (cosmetic; page renders an initials placeholder)
        for r in rows: r.pop("art", None)
        sz = _sz(payload)
        log(f"[sse-pending] trim step 1 (art stripped): {len(rows)} rows, {sz}B")
        if sz <= SSE_BODY_BUDGET: return
        # D2 step 2: cap rows (newest kept), stepping down until it fits
        for cap in _SSE_PENDING_CAPS:
            if cap >= len(rows): continue
            payload["pending_session"] = rows[-cap:]
            sz = _sz(payload)
            log(f"[sse-pending] trim step 2 (cap {cap}): {sz}B")
            if sz <= SSE_BODY_BUDGET: return
        # Floor: freshness fields only — the chip still tells the truth (D8).
        payload["pending_session"] = []
        log(f"[sse-pending] trim FLOOR: 0 rows kept, {_sz(payload)}B — chip carries pending_count={payload['pending_count']}")
    except Exception as e:
        payload.setdefault("pending_count", None)
        payload.setdefault("boot_id", None)
        payload.setdefault("pending_session", [])
        log(f"[sse-pending] attach FAILED (push continues without rows): {e}")

def _sse_enrich_state(payload):
    """Inject full state snapshot into any outbound SSE payload.
    v2.24: Reads from _poll_snapshot instead of querying speakers."""
    payload["rooms_playing"] = list(_poll_snapshot.get("rooms_playing", []))
    payload["rooms_paused"] = list(_poll_snapshot.get("rooms_paused", []))
    payload["paused_at"] = dict(_poll_snapshot.get("paused_at", {}))  # v2.54 rider
    payload["rooms_all"] = list(_poll_snapshot.get("rooms_all", []))
    payload["groups"] = list(_poll_snapshot.get("groups", []))  # v2.53: full group topology
    payload["play_modes"] = dict(_poll_snapshot.get("play_modes", {}))
    payload["mute_states"] = dict(_poll_snapshot.get("mute_states", {}))
    payload["volumes"] = dict(_poll_snapshot.get("volumes", {}))  # v2.63 telemetry (playing rooms)
    payload["house"] = house
    payload["client_id"] = client_id
    payload["version"] = SERVICE_VERSION
    # Include now_playing_tracks from room_state
    np_tracks = []
    for coord_name in list(_last_ui_track.keys()):
        rs = room_state.get(coord_name)
        if rs and rs.get("track_info"):
            ti = rs["track_info"]
            np_tracks.append({
                "title": ti.get("title", ""),
                "artist": ti.get("artist", ""),
                "album": ti.get("album", ""),
                "rooms": ti.get("rooms", [coord_name]),
                "service": ti.get("service", ""),
                "uri": ti.get("uri", ""),
            })
    if np_tracks:
        payload["now_playing_tracks"] = np_tracks

def publish_ui_event(event_type, data, urgent=False):
    """Queue event data for bundled SSE publish (v1.70).
    Multiple events within the debounce window merge into one ntfy message.
    Every message includes full state snapshot for the browser.
    v2.76: urgent=True marks the ANSWER to a tap (shortcut_result, command_error) --
    it flushes SSE_URGENT_DEBOUNCE_S out instead of waiting for the 15 s floor; see
    the [sse-urgent v2.76] block above for the budget and why the floor is not advanced."""
    if not ntfy_ui_topic:
        return
    log(f"SSE queue: {event_type}{' [urgent]' if urgent else ''}")
    with _sse_bundle_lock:
        _sse_bundle.update(data)
        evts = _sse_bundle.setdefault("_event_types", [])
        if event_type not in evts:
            evts.append(event_type)
    _sse_schedule_flush(urgent=urgent)

def _sse_schedule_flush(urgent=False):
    """Schedule a debounced flush. Respects SSE_MIN_GAP_S between sends -- except for an
    urgent event inside its budget, which arms a flush SSE_URGENT_DEBOUNCE_S out. While an
    urgent flush is armed (_sse_urgent_due != 0; cleared only by _sse_do_flush) no later
    call, urgent or not, can move it later."""
    global _sse_flush_timer, _sse_urgent_due
    with _sse_sched_lock:
        now = time.time()
        wait = max(SSE_DEBOUNCE_S, SSE_MIN_GAP_S - (now - _sse_last_send_ts))
        if urgent:
            recent = [t for t in list(_sse_urgent_sends) if now - t < 60.0]
            if len(recent) < SSE_URGENT_MAX_PER_MIN:
                if not _sse_urgent_due:
                    _sse_urgent_due = now + SSE_URGENT_DEBOUNCE_S
                log(f"[sse-urgent v2.76] flush armed in {max(0.0, _sse_urgent_due - now):.1f}s "
                    f"(normal schedule: {wait:.1f}s; {len(recent)}/{SSE_URGENT_MAX_PER_MIN} urgent sends in the last 60s)")
            else:
                log(f"[sse-urgent v2.76] budget spent ({len(recent)} urgent sends in the last 60s) -- "
                    f"this one rides the normal schedule ({wait:.1f}s)")
        if _sse_urgent_due:
            wait = min(wait, max(0.05, _sse_urgent_due - now))
        if _sse_flush_timer:
            _sse_flush_timer.cancel()
        _sse_flush_timer = threading.Timer(wait, _sse_do_flush)
        _sse_flush_timer.daemon = True
        _sse_flush_timer.start()

def _sse_schedule_recovery(delay_s):
    """Schedule a flush after backoff expires so queued data eventually sends."""
    global _sse_flush_timer
    if _sse_flush_timer:
        _sse_flush_timer.cancel()
    _sse_flush_timer = threading.Timer(delay_s, _sse_do_flush)
    _sse_flush_timer.daemon = True
    _sse_flush_timer.start()
    log(f"SSE recovery scheduled in {delay_s}s")

def _sse_do_flush():
    """Direct ntfy push -- re-enabled in v1.83.
    v1.75-v1.82: disabled due to IP rate-limiting. v1.80 fixed the root cause
    (stopped rooms polling at ~240 pushes/hr). Organic rate is ~10-15/hr,
    well within ntfy free tier (250/hr). Backoff logic retained as safety net."""
    global _sse_send_attempts, _sse_last_send_ts, _sse_consecutive_429, _sse_backoff_until, _sse_urgent_due
    _sse_send_attempts += 1
    # [sse-urgent v2.76] this flush consumes any armed urgent slot -- whatever happens
    # below (backoff, empty bundle, POST error), the next event schedules afresh.
    with _sse_sched_lock:
        _was_urgent = bool(_sse_urgent_due)
        _sse_urgent_due = 0.0
    if not ntfy_ui_topic:
        log(f"SSE flush: no ntfy_ui_topic configured, dropping")
        return
    # Backoff check — BEFORE draining so data stays in bundle
    if _sse_backoff_until and time.time() < _sse_backoff_until:
        remaining = int(_sse_backoff_until - time.time())
        # Only log every ~5 minutes to reduce noise
        if remaining % 300 < 20 or remaining < 30:
            log(f"SSE flush skipped: backoff ({remaining}s remaining)")
        return
    # Drain the bundle
    with _sse_bundle_lock:
        if not _sse_bundle:
            return
        payload = dict(_sse_bundle)
        _sse_bundle.clear()
    event_types = payload.pop("_event_types", [])
    # v2.48: quiet-hours idle gate — during Seattle quiet hours (22:00-07:00)
    # with nothing playing, drop pure status wiggles. Nobody is watching, and
    # every SSE message carries full state, so dropped bundles lose nothing.
    if not is_active_hours():
        _rp_q = list(_poll_snapshot.get("rooms_playing", []))
        _urgent = [et for et in event_types if et != "status_update"]
        if not _rp_q and not _urgent:
            log(f"SSE flush skipped: quiet hours + idle (dropped {event_types})")
            return
        # v2.63: quiet-hours TRICKLE — the second half of the v2.48 item
        # ("pause relay pushes, or trickle to keepalive-only, during quiet
        # hours"). Even while PLAYING, pure status wiggles are throttled to
        # one per 15 min at night. Urgent events (now_playing, queue ops,
        # topology) always flow -- a late-night listener still sees track
        # changes instantly; they just don't get per-poll pause-age/mute
        # wiggles. Safe because every SSE message carries FULL state (Rule 27)
        # -- the next send tells the whole truth.
        if not _urgent and _sse_last_send_ts and (time.time() - _sse_last_send_ts) < 900:
            _q_age = int(time.time() - _sse_last_send_ts)
            log(f"SSE flush skipped: quiet-hours trickle (status-only, last send {_q_age}s ago, "
                f"next status slot in {900 - _q_age}s) (v2.63)")
            return
    # Enrich with full state snapshot
    try:
        _sse_enrich_state(payload)
    except Exception as e:
        log(f"SSE enrich failed: {e}")
        return
    payload["events"] = event_types
    payload["ts"] = time.time()
    # [fast-status v2.77] step 1 of 2: correct the snapshot fields (groups, rooms_playing,
    # rooms_paused, now_playing_tracks) with the group reads a play/queue command made after
    # the last poll began. BEFORE the live-history rows on purpose: their trim ladder then
    # counts the corrected fields. Never raises.
    _fast_recs = _fast_flush_overlay(payload)
    # v2.56 D1/D8: every push carries the pending-session snapshot + freshness fields
    _attach_pending_session(payload)
    # [fast-status v2.77] step 2 of 2: attach `fast` (group state + queue summary). LAST on
    # purpose: it is cut first when the body would pass 3,800 bytes. Never raises.
    _fast_flush_attach(payload, _fast_recs)
    # POST as plain text body (JSON string) -- browser does JSON.parse(event.data)
    url = f"https://ntfy.sh/{ntfy_ui_topic}"
    body = json.dumps(payload)
    # v2.76 body guard: ntfy turns a body of 4096+ bytes into an attachment the page cannot
    # read (measured 2026-07-30). _attach_pending_session trims the live-history rows to
    # SSE_BODY_BUDGET, but a list of tile verdicts (sc_results) is not trimmable there. If the
    # body is still over the cliff margin, keep only the newest verdict, then none -- the flat
    # sc_* keys always carry the newest one. Never silent.
    _SSE_BODY_HARD = 3900
    if len(body.encode("utf-8")) > _SSE_BODY_HARD and isinstance(payload.get("sc_results"), list):
        _bg_before = len(body.encode("utf-8"))
        if len(payload["sc_results"]) > 1:
            payload["sc_results"] = payload["sc_results"][-1:]
            body = json.dumps(payload)
        if len(body.encode("utf-8")) > _SSE_BODY_HARD:
            payload.pop("sc_results", None)
            body = json.dumps(payload)
        log(f"[sse-urgent v2.76] body guard: {_bg_before}B -> {len(body.encode('utf-8'))}B "
            f"(verdict list cut to {len(payload.get('sc_results') or [])}; flat sc_* keys keep the newest)")
    ntfy_headers = {"Authorization": f"Bearer {NTFY_TOKEN}"} if NTFY_TOKEN else {}
    try:
        r = requests.post(url, data=body.encode("utf-8"), headers=ntfy_headers, timeout=10)
        if r.status_code == 429:
            _sse_consecutive_429 += 1
            step = min(_sse_consecutive_429 - 1, len(SSE_BACKOFF_STEPS) - 1)
            backoff_s = SSE_BACKOFF_STEPS[step]
            _sse_backoff_until = time.time() + backoff_s
            log(f"SSE 429 (#{_sse_consecutive_429}): backing off {backoff_s}s")
            # Re-queue the payload so data isn't lost
            with _sse_bundle_lock:
                # Merge back — current bundle may have newer data, so
                # only restore keys not already present
                for k, v in payload.items():
                    if k not in _sse_bundle:
                        _sse_bundle[k] = v
                    elif k == "sc_results" and isinstance(v, list) and isinstance(_sse_bundle.get(k), list):
                        # v2.76: tile verdicts are answers, not state -- the unsent ones go back
                        # in FRONT of any that arrived meanwhile (newest 4 kept)
                        _sse_bundle[k] = (v + _sse_bundle[k])[-4:]
                evts = _sse_bundle.setdefault("_event_types", [])
                for et in event_types:
                    if et not in evts:
                        evts.append(et)
            # Schedule a retry after backoff expires
            _sse_schedule_recovery(backoff_s + 2)
        else:
            _sse_consecutive_429 = 0
            _sse_backoff_until = 0.0
            if _was_urgent:
                # the answer to a tap: counted against its own budget, and the normal
                # floor is NOT advanced (the poller's now_playing keeps its usual slot)
                _sse_urgent_sends.append(time.time())
                log(f"SSE push [urgent v2.76]: {event_types} -> HTTP {r.status_code} (floor not advanced)")
            else:
                _sse_last_send_ts = time.time()
                log(f"SSE push: {event_types} -> HTTP {r.status_code}")
            _fast_note_sent(payload, len(body.encode("utf-8")), r.status_code)   # [fast-status v2.77] timing proof line
    except Exception as e:
        log(f"SSE push failed: {e}")

def build_sse_relay_payload():
    """Build SSE data for inclusion in webhook POSTs. Server relays this to ntfy.
    Returns a dict with the same structure the browser expects from ntfy SSE messages."""
    payload = {}
    try:
        _sse_enrich_state(payload)
    except Exception as e:
        log(f"SSE relay enrich failed: {e}")
        return None
    # v2.56 D1/D8: relay path carries the same pending-session snapshot (the server
    # re-posts this to the browser ntfy topic — same 4096B attachment cliff applies)
    _attach_pending_session(payload)
    # Determine event types from current state
    events = []
    rp = payload.get("rooms_playing", [])
    if rp:
        events.append("status_update")
        # Check if there's a now-playing track
        npt = payload.get("now_playing_tracks", [])
        if npt:
            events.append("now_playing")
            # Include title/artist at top level for browser compat
            payload["title"] = npt[0].get("title", "")
            payload["artist"] = npt[0].get("artist", "")
            payload["album"] = npt[0].get("album", "")
            payload["uri"] = npt[0].get("uri", "")
            payload["service"] = npt[0].get("service", "")
            if len(npt[0].get("rooms", [])) > 0:
                payload["rooms"] = npt[0]["rooms"]
    else:
        events.append("status_update")
    payload["events"] = events
    payload["ts"] = time.time()
    payload["topic"] = ntfy_ui_topic
    return payload

# --- v2.74: IDLE-KEEPALIVE SKIP + HOLD-ON-REJECT ------------------------------
# [idle-skip v2.74] WHY: a pure-idle 4-h keepalive carries nothing the agent needs
# (machine liveness is read from the 15-min ntfy status snapshots by the nightly
# fleet check), yet every POST that reaches the webhook starts an agent run (~250
# credits each, measured Oct 28 - Nov 24). From 2026-10-27 a platform-side webhook
# filter dropped them. On 2026-11-24 that filter "exceeded evaluation timeout"
# and the platform deleted the WHOLE automation: every POST answered 404 until
# v2.73.3 repointed the fleet. v2.74 makes the same decision here, at the source,
# so the automation carries no filter at all.
# RULE: a one-to-one port of the old filter. Skip only when the payload is the
# standalone keepalive AND hb_light AND nothing is playing AND there are no
# undelivered errors / command results AND it is not a boot heartbeat AND the
# Seattle hour is not IDLE_KEEPALIVE_SEND_HOUR. The 07:xx keepalive still goes out:
# it is the daily proof that the webhook path works (nightly WEBHOOK-PATH alert).
# SAFETY NET (level-triggered, Rule 27): if no post at all has been delivered for
# IDLE_KEEPALIVE_MAX_SILENCE_SECS -- the PC slept through hour 7, say -- the next
# keepalive is posted whatever the hour. Any doubt => post (fail-open).
# RELEASE (Rule 11): the skip ends by the clock (hour 7), by silence (26 h), and
# the moment anything real is pending (the payload is then no longer pure-idle).
#
# [hold v2.74] WHY: before v2.74 a play left the buffer as soon as the webhook gave
# ANY HTTP answer. A 404 (the 2026-11-24 dead address), a 429 or a 5xx therefore
# dropped it for good -- only a network exception put it back. Now a play leaves
# the buffer ONLY on a 2xx answer. Both exits are covered: flush_buffer() and the
# command-result piggyback in execute_command(); both end in _hold_settle().
#   * Rejected (non-2xx): plays go back to the FRONT of the buffer (oldest first)
#     and the whole buffer is re-saved to pending_history.json. The ingest on the
#     agent side is idempotent, so a resend can never double-count (Rule 27.4).
#   * Retry: the automatic flush triggers wait out HOLD_RETRY_STEPS_S (60 s ...
#     hourly) instead of re-posting every minute; explicit flushes (pre-update,
#     pre-restart, crash-recovery, the Sync button) always try. Any 2xx from the
#     webhook ends the wait at once (_delta_commit).
#   * Network exceptions keep their pre-v2.74 cadence (retry about every minute):
#     no wait is armed for them, on purpose -- that path has worked for months.
#   * Backlog: at most HOLD_MAX_ITEMS_PER_POST plays per POST, oldest first, so a
#     recovered address is fed batches the agent's handler is used to.
#   * Bound: more than HOLD_MAX_BUFFER held plays => the oldest overflow is
#     APPENDED to pending_history_overflow.jsonl (the service never deletes it).
#     Nothing is thrown away; that file needs a manual recovery.
#   * Flag: every rejection logs a FAIL line (-> error ring -> the next delivered
#     post), and state-{house}.json carries `delivery` while a streak is open.
# KNOWN LIMIT (not new): a deterministic 4xx on one batch would block the plays
# behind it; they stay held and flagged until a fix ships -- never dropped.
def _hold_iso(ts):
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ts else None
    except Exception:
        return None

def _idle_keepalive_decision():
    """(post?, why) for a pure-idle 4-h keepalive. Never raises; any doubt -> post."""
    try:
        if not IDLE_KEEPALIVE_SKIP:
            return True, "skip switched off"
        _h = seattle_hour()
        if _h == IDLE_KEEPALIVE_SEND_HOUR:
            return True, f"daily path-proof tick, Seattle hour {_h:02d}"
        _ok = _hold.get("last_ok") or 0
        if not _ok:
            return True, "no post delivered yet since this start"
        _silent = time.time() - _ok
        if _silent >= IDLE_KEEPALIVE_MAX_SILENCE_SECS:
            return True, f"no post delivered for {int(_silent // 3600)}h (safety net {IDLE_KEEPALIVE_MAX_SILENCE_SECS // 3600}h)"
        return False, f"Seattle hour {_h:02d}, last delivered post {int(_silent // 60)} min ago"
    except Exception as _e:
        return True, f"decision raised ({_e}) -- fail-open"

def _hold_defer_secs(reason):
    """Seconds an AUTOMATIC flush must still wait after a rejection (0 = go). Never raises."""
    try:
        if _hold["streak"] <= 0 or reason not in HOLD_BACKOFF_REASONS:
            return 0
        return max(0, _hold["next_try"] - time.time())
    except Exception:
        return 0

def _hold_persist():
    """Rewrite pending_history.json with exactly what is buffered now (remove it when
    empty). v2.48 rule kept: never blind-unlink -- a play added during a POST survives."""
    try:
        with pending_buffer_lock:
            _buf = list(pending_buffer)
        if _buf:
            PENDING_PATH.write_text(json.dumps(_buf), encoding="utf-8")
        else:
            PENDING_PATH.unlink(missing_ok=True)
    except Exception as _pe:
        try: log(f"[buffer] WARNING: buffer persist failed: {_pe}")
        except Exception: pass

def _hold_enforce_cap():
    """Bound the held backlog (Rule 11). Overflow is moved to disk, never deleted."""
    try:
        with pending_buffer_lock:
            _over = len(pending_buffer) - HOLD_MAX_BUFFER
            if _over <= 0:
                return
            _spill = list(pending_buffer[:_over])
            del pending_buffer[:_over]
        _opath = INSTALL_DIR / "pending_history_overflow.jsonl"
        try:
            with open(_opath, "a", encoding="utf-8") as _of:
                for _it in _spill:
                    _of.write(json.dumps(_it) + "\n")
            _hold["spilled"] += len(_spill)
            log(f"[hold v2.74] FAIL: more than {HOLD_MAX_BUFFER} plays held -- moved the {len(_spill)} oldest to {_opath.name} (kept on disk, {_hold['spilled']} there since this start; needs a manual recovery)")
        except Exception as _we:
            with pending_buffer_lock:
                pending_buffer[:0] = _spill  # could not write them out -> keep them in memory
            log(f"[hold v2.74] FAIL: overflow file write did not complete ({_we}) -- all plays stay in memory")
    except Exception as _e:
        try: log(f"[hold v2.74] FAIL: buffer cap check raised: {_e}")
        except Exception: pass

def _hold_note_reject(status, where, n_items, body=""):
    """Count a non-2xx answer to a POST that carried plays; arm the next retry step."""
    try:
        _now = time.time()
        _hold["streak"] += 1
        _first = _hold["streak"] == 1
        if _first:
            _hold["since"] = _now
        _hold["last_status"] = status
        _step = HOLD_RETRY_STEPS_S[min(_hold["streak"] - 1, len(HOLD_RETRY_STEPS_S) - 1)]
        _hold["next_try"] = _now + _step
        with pending_buffer_lock:
            _held = len(pending_buffer)
        log(f"[hold v2.74] FAIL: webhook answered HTTP {status} to {where} -- NOT delivered; {n_items} play(s) put back, {_held} held (saved to disk). Rejection #{_hold['streak']} since {_hold_iso(_hold['since'])}; automatic retry in {_step}s. Answer: {str(body)[:120]!r}")
        if _first:
            schedule_state_push()  # publish the `delivery` flag -- the webhook itself may be dead
    except Exception as _e:
        try: log(f"[hold v2.74] FAIL: rejection bookkeeping raised (plays are already back in the buffer): {_e}")
        except Exception: pass

def _hold_note_delivered(where):
    """A POST that carried plays got a 2xx: close any open rejection streak."""
    try:
        if _hold["streak"] <= 0:
            return
        _n, _since = _hold["streak"], _hold["since"]
        _hold["streak"] = 0
        _hold["since"] = 0.0
        _hold["next_try"] = 0.0
        _hold["last_status"] = None
        with pending_buffer_lock:
            _left = len(pending_buffer)
        log(f"[hold v2.74] delivery RESTORED by {where} after {_n} rejected attempt(s) over {int((time.time() - _since) // 60)} min; {_left} play(s) still buffered (they follow, at most {HOLD_MAX_ITEMS_PER_POST} per post)")
        schedule_state_push()  # clear the published `delivery` flag
    except Exception as _e:
        try: log(f"[hold v2.74] streak close raised: {_e}")
        except Exception: pass

def _hold_settle(items, delivered, where, status=None, err=None, body=""):
    """The ONE exit for both paths that take plays out of pending_buffer
    (flush_buffer and the command-result piggyback). Never raises.
      delivered            -> re-save the buffer file (whatever is buffered now), close any streak
      rejected (non-2xx)   -> plays back to the front, cap, re-save, count the rejection
      exception (err set)  -> plays back to the front, cap, re-save; NO retry wait (pre-v2.74 cadence)"""
    if delivered:
        _hold_persist()
        _hold_note_delivered(where)
        return
    try:
        with pending_buffer_lock:
            pending_buffer[:0] = items  # prepend back, oldest first (items keep their internal _fields)
    except Exception as _re:
        try: log(f"[hold v2.74] FAIL: could not put {len(items)} play(s) back into the buffer: {_re} (they are still in {PENDING_PATH.name} from the pre-POST save)")
        except Exception: pass
        return
    _hold_enforce_cap()
    _hold_persist()
    if err is None:
        _hold_note_reject(status, where, len(items), body)

def _hold_piggyback_ok(n_buffered, action=""):
    """May a command result carry the buffered plays? Called UNDER pending_buffer_lock
    (must not take it). No while the webhook is rejecting posts, and no while a backlog
    is larger than one post -- flush_buffer() owns both (retry steps, chunks)."""
    try:
        if _hold["streak"] > 0:
            log(f"[hold v2.74] piggyback skipped for '{action}': the webhook is rejecting posts -- {n_buffered} play(s) stay buffered for the flush retry")
            return False
        if n_buffered > HOLD_MAX_ITEMS_PER_POST:
            log(f"[hold v2.74] piggyback skipped for '{action}': {n_buffered} buffered is more than {HOLD_MAX_ITEMS_PER_POST} per post -- the flush path drains the backlog in chunks")
            return False
        return True
    except Exception:
        return True

def flush_buffer(reason=""):
    """POST buffered plays to the webhook. Returns "empty" | "ok" | "rejected" |
    "error" | "deferred" (new in v2.74; older callers ignore the value).
    v2.74 [hold]: plays leave the buffer ONLY on a 2xx answer -- see the block above."""
    global last_post_ts
    if _hold_defer_secs(reason) > 0:
        return "deferred"  # a rejection's retry step is still running; explicit reasons never land here
    with pending_buffer_lock:
        if not pending_buffer:
            return "empty"
        # v2.74: oldest HOLD_MAX_ITEMS_PER_POST only. In normal running the buffer never
        # exceeds BATCH_SIZE, so this takes everything, exactly as before.
        items = list(pending_buffer[:HOLD_MAX_ITEMS_PER_POST])
        del pending_buffer[:len(items)]
        _waiting = list(pending_buffer)

    # Persist to disk before POSTing (crash safety). v2.74: the file holds the
    # in-flight chunk AND whatever is still waiting behind it.
    try:
        PENDING_PATH.write_text(json.dumps(items + _waiting), encoding="utf-8")
    except Exception as e:
        log(f"Warning: couldn't persist buffer: {e}")
    if _waiting:
        log(f"[hold v2.74] backlog: posting the oldest {len(items)} of {len(items) + len(_waiting)} buffered play(s) [{reason}]; the rest follow on the next flush")

    _status, _err, _body, _snap = None, None, "", None
    try:
        sse_relay = build_sse_relay_payload()
        _hb = heartbeat_fields()
        _snap = _hb.pop("_delta_snap", None)  # v2.49: never ship the snapshot
        # v2.50: strip internal coalesce bookkeeping fields from the wire copy
        # (the persisted buffer file KEEPS them so a crash-restore can still coalesce).
        wire_items = [{k: v for k, v in it.items() if not k.startswith("_")} for it in items]
        payload = {
            "type":      "sonos_history_batch",
            "format":    2,   # v2.50 room-factored items (rooms lists, roomless dedup keys)
            "flush_reason": reason or "unknown",
            "house":     house,
            "items":     wire_items,
            "heartbeat": _hb,
        }
        if sse_relay:
            payload["sse_relay"] = sse_relay
        r = requests.post(WEBHOOK, json=payload, timeout=20)
        _status = r.status_code
        try: _body = (r.text or "")[:120]
        except Exception: _body = ""
    except Exception as e:
        _err = e
    _delivered = _status is not None and 200 <= _status < 300
    try:
        if _err is not None:
            log(f"[FAIL] Flush failed [{reason}]: {_err} -- restoring {len(items)} item(s) to buffer")
        elif _delivered:
            _room_plays = sum(len(it.get("rooms") or [1]) for it in items)
            log(f"[OK] Flushed {len(items)} play(s) ({_room_plays} room-plays, format 2) [{reason}] -> HTTP {_status}")
            _delta_commit(_snap)  # v2.49: mark piggyback delivered
        if _status is not None:
            last_post_ts = time.time()  # any HTTP answer restarts the keepalive clock (as before v2.74)
    except Exception as _be:
        try: log(f"[hold v2.74] FAIL: flush bookkeeping raised (the plays are not affected): {_be}")
        except Exception: pass
    # v2.74 [hold]: single exit. 2xx -> the buffer file is rewritten with whatever is
    # buffered now (a play added during the POST survives; v2.48 rule). Anything else
    # -> the plays go back to the front of the buffer and to disk; a non-2xx answer
    # also arms the retry step and logs the FAIL line.
    _hold_settle(items, _delivered, f"flush [{reason}]", status=_status, err=_err, body=_body)
    return "ok" if _delivered else ("error" if _err is not None else "rejected")

# --- DEBOUNCED STATE HEARTBEAT (v2.48) ---------------------------------------
# After ANY state-changing command (silent or not), schedule ONE heartbeat POST
# ~75s later. New commands in the burst reset the timer -> one agent run per
# interaction burst. Refreshes the agent-side mirror (client_status, now_playing)
# and delivers command_results promptly. Per-command acks stay rejected (v1.57).
_debounce_hb_timer = None
_debounce_hb_lock  = threading.Lock()
DEBOUNCE_HB_DELAY_S = 75

def _schedule_debounced_heartbeat(action):
    global _debounce_hb_timer
    with _debounce_hb_lock:
        if _debounce_hb_timer:
            _debounce_hb_timer.cancel()
        _debounce_hb_timer = threading.Timer(DEBOUNCE_HB_DELAY_S, _fire_debounced_heartbeat)
        _debounce_hb_timer.daemon = True
        _debounce_hb_timer.start()
    log(f"[debounce-hb] state heartbeat in {DEBOUNCE_HB_DELAY_S}s (after '{action}'; new commands reset timer)")

def _fire_debounced_heartbeat():
    global last_post_ts
    try:
        with pending_buffer_lock:
            _has_pending = len(pending_buffer) > 0
        if _has_pending:
            log("[debounce-hb] firing post-command state heartbeat (history pending)")
            flush_buffer(reason="debounce-post-command")
            last_post_ts = time.time()
            return
        # v2.49 PURPOSEFUL GATE: only POST if the agent has something to collect —
        # undelivered command results (e.g. silent commands never POST their own
        # result) or undelivered errors. Non-silent commands POST + commit their
        # result immediately, so this debounce firing 75s later would be a pure
        # duplicate agent run. Browser state needs no POST either way (direct SSE).
        # Gate self-expires by definition (Rule 11): any new result/error makes
        # counts non-zero and the next debounce fires normally.
        _pend_cmds, _pend_errs = delta_pending_counts()
        if _pend_cmds == 0 and _pend_errs == 0:
            log("[debounce-hb] skipped -- nothing undelivered (purposeful gate, v2.49); SSE carries state (benign no-op)")
            return
        # NOTE: "err-delta" wording avoids the "error" keyword -> error-ring false positive
        log(f"[debounce-hb] firing post-command state heartbeat ({_pend_cmds} result(s), {_pend_errs} err-delta undelivered)")
        _send_heartbeat()
        last_post_ts = time.time()
    except Exception as _e:
        log(f"[debounce-hb] FAILED: {_e}")

# --- HEARTBEAT THREAD -------------------------------------------------------
def heartbeat_thread():
    """60-min keepalive: fires only if no other POST has gone out in 60 min.
    During active sessions, every flush/command result carries heartbeat fields inline,
    so this thread mostly sleeps. Exists for staleness monitor to detect 'service alive'."""
    try:
        _heartbeat_thread_inner()
    except Exception as e:
        log(f"[FATAL] heartbeat_thread crashed: {e}")
        log(traceback.format_exc())
        try: post_error(f"heartbeat_thread crashed: {e}", context=traceback.format_exc()[:500], module="heartbeat")
        except: pass

def _heartbeat_thread_inner():
    global last_post_ts

    # v2.45: no startup send here -- the ready heartbeat (sent after Sonos
    # discovery, ~3s after boot) is the single startup heartbeat. Sending
    # here too made every boot cost 2-3 redundant webhook runs.
    last_post_ts = time.time()

    _quiet_entry_flushed = False
    while True:
        time.sleep(60)  # check every minute

        # v2.48.5: MAX-BUFFER-AGE FLUSH — if the OLDEST buffered track has been
        # sitting > BUFFER_MAX_AGE_SECS (30 min), flush regardless of ongoing
        # playback. Without this, a long continuous session (each new track
        # resetting the trailing timer) could hold plays client-side for hours,
        # letting the roaming Spotify backstop poll publish them first with a
        # wrong "Roaming" location label. Runs BEFORE the quiet-hours gate so
        # late-night listens also land within ~30 min (quiet loop = 30 min cadence).
        try:
            with pending_buffer_lock:
                _oldest_ts = pending_buffer[0].get("_buffered_at", 0) if pending_buffer else None
            # v2.74 [hold]: while a rejection's retry step is running, stay quiet here (no
            # per-minute "max-buffer-age flush" line, no POST); the step itself is the retry.
            if _oldest_ts and (time.time() - _oldest_ts) >= BUFFER_MAX_AGE_SECS and _hold_defer_secs("max-age") <= 0:
                log(f"* Heartbeat: max-buffer-age flush (oldest item {int((time.time()-_oldest_ts)//60)} min old)")
                flush_buffer(reason="max-age")
                last_post_ts = time.time()
        except Exception as _ma_err:
            log(f"* Heartbeat: max-age flush check failed: {_ma_err}")

        if not is_active_hours():
            # v2.45: flush once on entry into quiet hours so evening listens
            # don't sit buffered until 7 AM (S-M4). Lands within ~1 min of
            # 22:00, inside the wellness-check grace window.
            if not _quiet_entry_flushed:
                _quiet_entry_flushed = True
                with pending_buffer_lock:
                    has_pending = len(pending_buffer) > 0
                if has_pending:
                    log("* Heartbeat: quiet-hours entry -- flushing pending buffer before pause")
                    try:
                        flush_buffer(reason="quiet-hours-entry")
                        last_post_ts = time.time()
                    except Exception as e:
                        log(f"* Heartbeat: quiet-hours entry flush failed: {e}")
                # v2.54 B3: nightly auth canary — piggybacks on the once-per-night
                # quiet-hours entry gate (~22:00 Seattle). One cheap SMAPI search
                # per service; expiry -> error ring badge (once per episode).
                try:
                    _run_auth_canary()
                except Exception as _can_err:
                    log(f"[canary] run failed: {_can_err}")
            log(f"* Heartbeat: quiet hours (Seattle {seattle_hour():02d}:xx) -- paused")
            time.sleep(HEARTBEAT_QUIET_SLEEP)
            continue
        _quiet_entry_flushed = False

        since_last = time.time() - last_post_ts
        if since_last < HEARTBEAT_FALLBACK_SECS:
            continue  # a flush or command result posted recently -- no heartbeat needed

        # Nothing sent in 60 min -- flush pending buffer (carries heartbeat) or send standalone
        with pending_buffer_lock:
            has_pending = len(pending_buffer) > 0
        if has_pending:
            # v2.74 [hold]: a flush that a retry step is holding back must not re-fire
            # this fallback every minute -- restart the keepalive clock instead.
            if flush_buffer(reason="heartbeat-fallback") == "deferred":
                last_post_ts = time.time()
        else:
            # v2.74 [idle-skip]: the ONLY caller that passes idle_keepalive=True. A
            # skipped keepalive restarts the 4-h clock exactly as a posted one does,
            # so the cadence (and the 07:xx tick) is what it was under the old filter.
            _send_heartbeat(idle_keepalive=True)
            last_post_ts = time.time()
        log(f"* Heartbeat: fallback fired (idle {int(since_last//60)} min) -- next check in 60s")

# --- BUFFER MONITOR THREAD (REMOVED) -----------------------------------------
# buffer_monitor_thread was unwired in v1.83 (direct SSE replaced the relay need)
# but its dead body lingered here until v2.48.5 and misled debugging (it looked
# like a live 30s max-age / 30-min trailing-edge flusher). Its useful job — the
# max-age flush — now lives in heartbeat_thread above. Do not resurrect.

# --- VERSION CHECK THREAD ---------------------------------------------------
# [ROLLBACK-UNSAFE] Calls self_update_check() every 60 min. This is the periodic
# trigger path for self-update (vs. ntfy instant trigger below).
def version_check_thread():
    try:
        time.sleep(120)  # wait 2 min after start
        while True:
            # v2.71 [net-fp]: the hourly WAN-fingerprint refresh rides this tick, BEFORE
            # self_update_check() so a version restart can't skip it. Never raises.
            _net_fp_refresh()
            self_update_check()
            time.sleep(VERSION_CHECK_INTERVAL)
    except Exception as e:
        log(f"[FATAL] version_check_thread crashed: {e}")
        log(traceback.format_exc())
        try: post_error(f"version_check_thread crashed: {e}", context=traceback.format_exc()[:500], module="version")
        except: pass

# --- BACKUP MODULE THREAD ---------------------------------------------------
# v2.64: on-demand extract trigger (Data-service `run_extract` command — see
# home-bridge/request-run-extract.md). The wake Event lets execute_command nudge
# the backup thread without a second code path: the on-demand run executes on
# the SAME thread/loop as the hourly timer, so runs are naturally serialized.
# _EXTRACT_STATE powers the command guards (module inactive / already running).
_BACKUP_WAKE = threading.Event()
_EXTRACT_STATE = {"module_active": False, "running": False}

def backup_thread():
    """Run lifelog_extract.py every hour; it handles cursor/hash dedup internally."""
    try:
        _backup_thread_inner()
    except Exception as e:
        log(f"[FATAL] backup_thread crashed: {e}")
        log(traceback.format_exc())
        try: post_error(f"backup_thread crashed: {e}", context=traceback.format_exc()[:500], module="backup")
        except: pass

def _backup_thread_inner():
    _EXTRACT_STATE["module_active"] = True   # v2.64: run_extract command guard
    extract = INSTALL_DIR / "lifelog_extract.py"
    # v2.58 A5: the iPhone-backup pipeline is on hold (2026-07-28), so
    # lifelog_extract.py prints "ERROR: No iPhone backup found" EVERY hourly run
    # -- pure log noise that lands in the error ring. Demote to a once-per-boot
    # informational note (worded to dodge _ERROR_KEYWORDS). The extractor itself
    # (cursor/hash/mtime/config) is protected and deliberately untouched; we
    # only filter the echo on the service side.
    _no_backup_noted = {"done": False}

    def run_extract():
        if not extract.exists():
            log("Backup: lifelog_extract.py not found -- skipping")
            return
        _EXTRACT_STATE["running"] = True   # v2.64: concurrency guard for run_extract
        log("Backup: running lifelog_extract.py...")
        try:
            result = subprocess.run(
                [sys.executable, str(extract)],
                capture_output=True, text=True, timeout=900,
                encoding="utf-8", errors="replace"
            )
            output = ((result.stdout or "") + (result.stderr or "")).strip()
            for line in output.split("\n"):
                if not line.strip():
                    continue
                if "No iPhone backup found" in line:
                    # v2.58 A5: hourly noise -> once-per-boot note (see above)
                    if not _no_backup_noted["done"]:
                        _no_backup_noted["done"] = True
                        log("  [extract] note: no iPhone backup present -- extractor idle (further hourly repeats suppressed this boot)")
                    continue
                log(f"  [extract] {line}")
            if result.returncode not in (0, 1):
                post_error(
                    f"lifelog_extract.py exited {result.returncode}",
                    context=output[-500:], module="backup"
                )
        except subprocess.TimeoutExpired:
            post_error("lifelog_extract.py timed out after 5 min", module="backup")
        except Exception as e:
            post_error(f"Backup run error: {e}",
                       context=traceback.format_exc()[:500], module="backup")
        finally:
            _EXTRACT_STATE["running"] = False   # v2.64: always clear guard

    time.sleep(30)   # let service settle
    run_extract()    # immediate run on start
    while True:
        # v2.64: interruptible wait — the `run_extract` command sets _BACKUP_WAKE
        # for an immediate on-demand run; otherwise fire on the hourly timer.
        # A wake that lands mid-run is not lost: wait() returns immediately on
        # the next loop pass, and the extractor's cursor/hash dedup makes the
        # extra run a cheap no-op if nothing changed.
        woke = _BACKUP_WAKE.wait(timeout=BACKUP_INTERVAL)
        _BACKUP_WAKE.clear()
        if woke:
            log("Backup: on-demand wakeup (run_extract command)")
        run_extract()

# --- DEV LOOP THREAD --------------------------------------------------------
def dev_loop_thread():
    """Poll GitHub for dev_next.ps1; run if SHA changed; post output to webhook."""
    try:
        _dev_loop_thread_inner()
    except Exception as e:
        log(f"[FATAL] dev_loop_thread crashed: {e}")
        log(traceback.format_exc())
        try: post_error(f"dev_loop_thread crashed: {e}", context=traceback.format_exc()[:500], module="dev")
        except: pass

def _dev_loop_thread_inner():
    last_sha = ""
    while True:
        try:
            r = gh_get("dev_next.ps1")
            if r:
                data       = r.json()
                sha        = data.get("sha", "")[:12]
                if sha and sha != last_sha:
                    script = gh_decode(r)
                    first_line = script.split("\n")[0].strip()
                    log(f"[dev] New SHA: {sha} | {first_line}")
                    tmp = Path(os.environ.get("TEMP", "/tmp")) / "dev_next_run.ps1"
                    tmp.write_text(script, encoding="utf-8")
                    proc = subprocess.run(
                        ["powershell", "-ExecutionPolicy", "Bypass", "-File", str(tmp)],
                        capture_output=True, text=True, timeout=120,
                        encoding="utf-8", errors="replace"
                    )
                    output   = (proc.stdout or "") + (proc.stderr or "")
                    last_sha = sha
                    if output.strip():
                        body = json.dumps({
                            "computer": computer,
                            "sha":      sha,
                            "version":  first_line,
                            "output":   output,
                        })
                        try:
                            requests.post(DEV_WEBHOOK, data=body.encode("utf-8"),
                                          headers={"Content-Type": "application/json"}, timeout=15)
                            log(f"[dev] Output sent ({len(output)} chars)")
                        except Exception as e:
                            log(f"[dev] Failed to post output: {e}")
                    else:
                        log(f"[dev] No-op script ({sha}), skipping webhook post")
        except Exception as e:
            log(f"[dev] Poll error: {e}")
        time.sleep(DEV_POLL_INTERVAL)

# --- SONOS: SERVICE DETECTION -----------------------------------------------
def detect_service(uri, metadata=""):
    import re
    s = (uri + metadata).lower()
    if "spotify"  in s: return "sonos_spotify"
    if "apple"    in s or "itunes" in s or "music.apple" in s: return "sonos_apple_music"
    if "qobuz"    in s: return "sonos_qobuz"
    if "tunein"   in s or "radiotime" in s or "kexp" in s or "kcrw" in s: return "sonos_tunein"
    if "x-rincon-mp3radio" in s or "x-sonosapi-radio" in s or "x-rincon-stream" in s:
        return "sonos_radio"
    SID_MAP = {9:"sonos_spotify",31:"sonos_qobuz",52:"sonos_apple_music",
               204:"sonos_apple_music",254:"sonos_tunein",2:"sonos_amazon",
               13:"sonos_pandora",38:"sonos_siriusxm"}
    m = re.search(r'[?&]sid=(\d+)', uri)
    if m:
        sid = int(m.group(1))
        if sid in SID_MAP: return SID_MAP[sid]
    return "sonos_unknown"

# --- v2.54 PLAYBACK-TRUST HELPERS --------------------------------------------
def _verified_queue_add(coord, add_fn, intended_pos, label="", num_tracks=1):
    """v2.54 B1: AddURIToQueue's DesiredFirstTrackNumberEnqueued is ADVISORY —
    Sonos sometimes ignores it and silently APPENDS to the end of a long/stale
    queue while the call succeeds (2026-07-29: 'Gravity's Angel' landed at the
    tail of a 16-item stale Bach queue; green toast, wrong slot). Never trust
    the request; verify the response.

    add_fn() performs the add and must RETURN the raw SoCo return value
    (int FirstTrackNumberEnqueued for ShareLinkPlugin.add_share_link_to_queue,
    soco.add_uri_to_queue, and soco.add_to_queue alike).

    Returns (actual_pos, placement):
      placement = "direct"    — landed where intended (or append requested)
                  "reordered" — misfiled, ReorderTracksInQueue recovered it
                  "degraded"  — misfiled AND reorder failed/impossible; actual_pos
                                tells the caller where the track really lives.
                                Callers MUST surface this (no green lies) and
                                play from actual_pos rather than intended_pos.
    intended_pos=None means append-to-end (no verification possible/needed).
    num_tracks: container adds (albums) enqueue N tracks; reorder must move all
    N. Pass 0/None for unknown count -> mismatch becomes degraded (no blind move).
    """
    actual = add_fn()
    # v2.58 Phase B: any successful service queue add freshens the stale-guard
    # stamp for this coordinator (add_fn raises on failure, so we only get here
    # when the mutation landed).
    try:
        _touch_queue(coord.player_name)
    except Exception as _tq_err:
        log(f"[stale-guard] touch after add did not succeed (benign no-op): {_tq_err}")
    try:
        actual = int(actual)
    except (TypeError, ValueError):
        log(f"[queue-verify]{label} add returned non-int ({actual!r}); placement unverifiable")
        return None, "direct"
    if intended_pos is None or actual == int(intended_pos):
        log(f"[queue-verify]{label} landed at {actual} (intended {'append' if intended_pos is None else intended_pos}) -> direct")
        return actual, "direct"
    log(f"[queue-verify]{label} MISFILED: intended {intended_pos}, landed {actual} -- attempting reorder")
    if not num_tracks:
        log(f"[queue-verify]{label} unknown track count for container; NOT reordering -> degraded")
        return actual, "degraded"
    # v2.58 A9: container adds expand ASYNCHRONOUSLY -- FirstTrackNumberEnqueued
    # can return before all N rows exist, and a reorder issued then moves a
    # PARTIAL span. Verify the expansion is complete (queue holds rows through
    # actual+num_tracks-1) before reordering; on timeout skip the reorder and
    # say so, rather than guessing.
    if int(num_tracks) > 1:
        _want_end = actual + int(num_tracks) - 1
        _exp_deadline = time.time() + 5.0
        _got_size = None
        while time.time() < _exp_deadline:
            try:
                _got_size = int(coord.queue_size)
            except Exception as _qs_err:
                log(f"[queue-verify]{label} expansion check read of queue_size did not succeed: {_qs_err}")
                _got_size = None
            if _got_size is not None and _got_size >= _want_end:
                break
            time.sleep(0.5)
        if _got_size is None or _got_size < _want_end:
            _have = max(0, (_got_size or 0) - actual + 1)
            log(f"[queue-op] reorder skipped: expansion incomplete ({_have}/{num_tracks})")
            return actual, "degraded"
    try:
        coord.avTransport.ReorderTracksInQueue([
            ("InstanceID", 0),
            ("StartingIndex", actual),
            ("NumberOfTracks", int(num_tracks)),
            ("InsertBefore", int(intended_pos)),
            ("UpdateID", 0),
        ])
        log(f"[queue-verify]{label} reordered {actual} -> {intended_pos} ({num_tracks} track(s))")
        return int(intended_pos), "reordered"
    except Exception as re_err:
        log(f"[queue-verify]{label} reorder FAILED ({re_err}); track(s) remain at {actual} -> degraded")
        return actual, "degraded"


def _queue_op_log(verb, target, coordinator, transport_state="", queue_before=None,
                  queue_after=None, pos_requested=None, pos_landed=None):
    """v2.58 A7 (coordinator transparency, awareness half): one consistent
    [queue-op] log line on every queue-affecting verb, and the same fields
    returned as a dict for the command-result payload. When target != acting
    coordinator (slaved room), the result SAYS so -- any future UX warning is a
    pure rendering decision over these fields (Rule 27: messages carry state).
    NEVER raises -- transparency must not break the verb."""
    try:
        cname = getattr(coordinator, "player_name", "?")
        members = [cname]
        try:
            if coordinator.group:
                members = sorted(set(m.player_name for m in coordinator.group.members
                                     if getattr(m, "is_visible", True)))
        except Exception as _gm_err:
            log(f"[queue-op] group member read did not succeed (using coordinator only): {_gm_err}")
        if not transport_state:
            try:
                transport_state = coordinator.get_current_transport_info().get("current_transport_state", "?")
            except Exception:
                transport_state = "?"
        log(f"[queue-op] verb={verb} target={target} coordinator={cname} group={members} "
            f"transport={transport_state} queue_before={queue_before} queue_after={queue_after} "
            f"pos_requested={pos_requested} pos_landed={pos_landed}")
        return {"coordinator": cname, "group_members": members,
                "transport_state": transport_state, "queue_before": queue_before,
                "queue_after": queue_after, "pos_requested": pos_requested,
                "pos_landed": pos_landed}
    except Exception as _qol_err:
        log(f"[queue-op] transparency logging did not succeed (benign no-op): {_qol_err}")
        return {}


def _clear_shuffle_for_queue_mutation(coordinator, label=""):
    """v2.62.2 SHUFFLE-SAFE REPLACE (2026-08-16 double-misfire): under any
    shuffle play mode, AddURIToQueue/ShareLink lands new content at a
    SHUFFLE-ORDER position INSIDE the old rows (observed: pos 7 of 28, then
    pos 2 of 26) instead of appending at the end. LOAD-THEN-TRIM's blind trim
    of rows 1..old_len then deletes most of the NEW content and leaves old
    remnants, and play-position-1 plays a remnant (Hallogallo/Aguirre
    incident). Fix is level-triggered (Rule 27): force the mode the mutation
    REQUIRES before mutating. Raises on failure -- caller's outer except
    reports E1 with the queue untouched (the add has not happened yet).
    Replace intent also adopts the house rule (Andrew, 2026-08-16): a replace
    is fresh intent -- shuffle resets to OFF; _enforce_repeat_default after
    play re-applies an EXPLICIT cmd['shuffle']/cmd['repeat'] request."""
    cur = coordinator.play_mode
    if cur in ("SHUFFLE", "SHUFFLE_NOREPEAT", "SHUFFLE_REPEAT_ONE"):
        coordinator.play_mode = "NORMAL"
        log(f"[play-mode]{label} {coordinator.player_name}: {cur} -> NORMAL "
            f"(PRE-ADD shuffle clear: shuffle-mode adds land mid-queue and corrupt load-then-trim)")


def _clear_then_load(coordinator, add_fn, label="", num_tracks=1):
    """v2.62.3 CLEAR-FIRST REPLACE (Andrew, 2026-08-16): resolve -> clear ->
    add -> play. Replaces the v2.57/v2.58 LOAD-THEN-TRIM pattern and the
    v2.62.2 misfile-aware trim entirely: no trim math, no misfile detection,
    new content lands deterministically at row 1 under any prior queue state.
    All URI resolution happens BEFORE any caller reaches this point, so the
    only failure left inside the destructive window is the Sonos add itself
    (accepted failure mode for a replace, which is destructive by intent:
    empty queue + clean error). Shuffle is force-cleared before mutating
    (house rule: replace = fresh intent, shuffle resets OFF; an explicit
    cmd['shuffle'] request is re-applied by _enforce_repeat_default after
    play). Returns (first_new_pos, placement, trim_failed) -- trim_failed is
    always False, kept for caller-signature compatibility. Raises if the
    clear or add fails (caller's outer except reports it)."""
    _clear_shuffle_for_queue_mutation(coordinator, label=label)
    old_len = coordinator.queue_size
    coordinator.clear_queue()
    log(f"[queue-op]{label} clear-then-load: cleared {old_len} old rows; adding new content")
    with _queue_mutation_timeout():
        pos, placement = _verified_queue_add(coordinator, add_fn, None,
                                             label=label, num_tracks=num_tracks)
    first_new = pos or 1
    coordinator.play_from_queue(first_new - 1)
    return first_new, placement, False


# v2.54 B2: Spotify Web API client-credentials app token.
# Used ONLY for catalog resolution (album/track name -> spotify:...:ID). It has
# no user scope, never touches user data, and self-refreshes — so it cannot
# expire the way Mind's per-device SoCo search token did on 2026-07-29 (three
# independent Spotify credentials exist: household Sonos link, browser PKCE
# token, per-device SMAPI search token — this is a FOURTH, and the most stable).
SPOTIFY_CC_ID     = "af7ca85939e74a2a961a6a44d199af4e"
SPOTIFY_CC_SECRET = "1f464a2283404a209752501b31af715e"
_spotify_cc_token = {"token": None, "expires": 0.0}

def _spotify_app_token():
    """Return a cached client-credentials bearer token, refreshing if <60s left."""
    now_t = time.time()
    if _spotify_cc_token["token"] and now_t < _spotify_cc_token["expires"] - 60:
        return _spotify_cc_token["token"]
    resp = requests.post("https://accounts.spotify.com/api/token",
                         data={"grant_type": "client_credentials"},
                         auth=(SPOTIFY_CC_ID, SPOTIFY_CC_SECRET), timeout=10)
    resp.raise_for_status()
    d = resp.json()
    _spotify_cc_token["token"] = d["access_token"]
    _spotify_cc_token["expires"] = now_t + int(d.get("expires_in", 3600))
    log("[spotify-cc] app token refreshed")
    return _spotify_cc_token["token"]


def _spotify_pick_album(items, want_title):
    """v2.54 B2: choose the best album from a Spotify Web API search result.
    Prefer full albums (total_tracks>1); among those prefer exact normalized
    title match, then substring, then API relevance order (mirrors the v2.47.1
    iTunes matcher — max-trackCount wrongly picked 'Decade' over 'Harvest')."""
    def _norm(s):
        return "".join(ch for ch in str(s).casefold() if ch.isalnum() or ch == " ").strip()
    full = [a for a in items if a.get("total_tracks", 0) > 1] or items
    want = _norm(want_title)
    exact = [a for a in full if _norm(a.get("name", "")) == want]
    sub   = [a for a in full if want and want in _norm(a.get("name", ""))]
    chosen = (exact or sub or full)[0]
    kind = "exact" if exact else ("substring" if sub else "first-full")
    log(f"play_album: Spotify Web-API title match={kind} for '{want_title}'")
    return chosen


# --- [resolve v2.76] THE HOUSE COMPUTER LOOKS IT UP (Andrew 2026-12-03) ---------------
# WHY: a History row without a playable address (radio finds, Shazam, Apple approximate
# rows) made the PAGE search Spotify first and only then send the play -- two steps in the
# browser. An iPhone that suspends the web app between them sends the play minutes later,
# on return (backlog 2026-11-23 sibling audit (d)). One tap = one message: the page now
# sends the verb with NO uri and resolve = {kind:"track"|"album", title, artist, album};
# this block finds the Spotify item and fills cmd["uri"] BEFORE anything touches a speaker
# (before group_first too -- nothing is regrouped for music that cannot be found), then the
# verb runs exactly as if the page had sent the uri: same queue semantics per verb.
# Search = the Web API with the self-refreshing app token (the v2.54 B2 path search_and_play
# already uses; independent of the per-speaker Sonos sign-in). Queries mirror the page's own:
# track -> "<artist> <title>", album -> "album:<album> artist:<artist>". Pick (the page's own
# Roaming rule, index.html _pickTrackMatch): best of the hits by title agreement (+ artist);
# the TITLE MUST AGREE -- same title once "(...)" / " - ..." suffixes are dropped, or one a
# cut-off form of the other (Sonos truncates long titles; AD-008, 10+ characters). A hit whose
# title does not agree is a different song: it is NOT played (Rule 30 -- wrong audio in a room
# is worse than a red toast). The page's old lookup took the first hit whatever it was.
# [artist-must-agree v2.76] When the row names an artist, a hit must ALSO be by that artist
# (any credited artist, either name containing the other on word boundaries, or equal once
# spaces are dropped). The same title by somebody else is a cover or another song -- the
# "Makita" class of mistake -- and is NOT played; the red toast names it. Rows with no
# artist, or a placeholder ("Various Artists", "Unknown"), go by title in Spotify's own order.
# Not found / no agreeing title / search failed = the verb is NOT run and fails honestly
# (red toast via command_error, naming the closest hit).
_RESOLVE_MARKER  = "[resolve v2.76]"
_RESOLVE_ACTIONS = ("play_next", "add_to_queue", "queue", "queue_next", "replace_queue")

def _resolve_spotify_ref(cmd, action):
    """Returns (ok, note, data). On ok, cmd['uri'] is set (and title/artist/album are
    filled where the caller left them empty). Never raises."""
    import unicodedata as _ud
    def _strict(s):
        # letters and digits only; case, accents and punctuation ignored ("&" = "and")
        s = _ud.normalize("NFKD", str(s or "").casefold())
        s = "".join(ch for ch in s if not _ud.combining(ch)).replace("&", " and ")
        return " ".join("".join(ch if ch.isalnum() else " " for ch in s).split())
    def _loose(s):
        # as _strict, after dropping "(Live)" / "[2011 Remaster]" / " - Remastered" suffixes
        s = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", " ", str(s or ""))
        s = re.sub(r"\s+-\s+.*$", " ", s)
        return _strict(s)
    def _agree(a, b):
        if not a or not b:
            return False
        if a == b:
            return True
        short, long_ = (a, b) if len(a) <= len(b) else (b, a)
        return len(short) >= 10 and long_.startswith(short)   # a cut-off title (AD-008)
    try:
        import urllib.parse as _up
        ref    = cmd.get("resolve") or {}
        kind   = "album" if str(ref.get("kind") or "track").lower().startswith("album") else "track"
        title  = str(ref.get("title") or "").strip()
        artist = str(ref.get("artist") or "").strip()
        album  = str(ref.get("album") or "").strip()
        if kind == "album":
            want = album or title
            q = str(ref.get("q") or "").strip() or (("album:" + want + (" artist:" + artist if artist else "")) if want else "")
        else:
            want = title
            q = str(ref.get("q") or "").strip() or " ".join(x for x in (artist, title) if x)
        if not q:
            note = f"Nothing to look up (no title/artist) -- {action} NOT run"
            log(f"{_RESOLVE_MARKER} ABORT {note}")
            return False, note, None
        t0 = time.time()
        try:
            resp = requests.get(
                "https://api.spotify.com/v1/search?q=" + _up.quote(q) + f"&type={kind}&limit={10 if kind == 'album' else 5}",
                headers={"Authorization": f"Bearer {_spotify_app_token()}"}, timeout=10)
            resp.raise_for_status()
            items = [i for i in (resp.json().get(kind + "s", {}).get("items") or []) if i]
        except Exception as e:
            note = f"Spotify lookup failed ({str(e)[:100]}) -- {action} NOT run"
            log(f"{_RESOLVE_MARKER} ABORT {note} q={q!r}")
            return False, note, None
        ms = int((time.time() - t0) * 1000)
        if not items:
            note = f"Not found on Spotify: '{q[:80]}' -- {action} NOT run"
            log(f"{_RESOLVE_MARKER} ABORT {note} ({ms}ms)")
            return False, note, None
        def _artist_hit(t, wa):
            names = [_strict((a or {}).get("name")) for a in (t.get("artists") or [])]
            return bool(wa) and any(n and (n == wa or (" " + n + " ") in (" " + wa + " ") or (" " + wa + " ") in (" " + n + " ")
                                           or n.replace(" ", "") == wa.replace(" ", "")) for n in names)
        def _closest(t):
            return f"'{t.get('name', '?')}' by {((t.get('artists') or [{}])[0] or {}).get('name', '?')}"
        if kind == "album":
            chosen = _spotify_pick_album(items, want)
            cl, wl = _loose(chosen.get("name")), _loose(want)
            if not (cl and wl and (cl == wl or wl in cl or cl in wl)):
                note = f"No matching album on Spotify for '{want[:60]}' (closest: {_closest(chosen)[:90]}) -- {action} NOT run"
                log(f"{_RESOLVE_MARKER} ABORT {note} q={q!r} ({len(items)} hit(s), {ms}ms)")
                return False, note, None
            match = "album title" + ("+artist" if _artist_hit(chosen, _strict(artist)) else "")
        else:
            wt, wl, wa = _strict(want), _loose(want), _strict(artist)
            if wa in ("various artists", "various", "unknown", "unknown artist", "va", "n a"):
                wa = ""   # a placeholder is not an artist to hold a hit to
            best = None   # (score, track, title_ok, exact, rank)
            for _rank, t in enumerate(items):
                tt, tl = _strict(t.get("name")), _loose(t.get("name"))
                t_exact = bool(wt) and tt == wt
                t_loose = _agree(wl, tl)
                a_hit = _artist_hit(t, wa)
                # With an artist to go on, an exact title outranks a "(Live)" / "- Remastered"
                # variant by the same artist. With NO artist, exactness must not outrank
                # Spotify's own order: "Song (feat. X)" by the original sits first and a
                # cover band's bare "Song" second (seen 2026-12-03, "Lose Yourself to Dance").
                if wa:
                    score = (4 if t_exact else 2 if t_loose else 0) + (3 if a_hit else 0)
                else:
                    score = 2 if (t_exact or t_loose) else 0
                if best is None or score > best[0]:
                    best = (score, t, t_exact or t_loose, t_exact and a_hit, _rank + 1, a_hit)
            chosen = best[1]
            if not best[2]:
                note = f"No matching track on Spotify for '{want[:60]}' (closest: {_closest(chosen)[:90]}) -- {action} NOT run"
                log(f"{_RESOLVE_MARKER} ABORT {note} q={q!r} ({len(items)} hit(s), {ms}ms)")
                return False, note, None
            if wa and not best[5]:
                # [artist-must-agree v2.76] right title, wrong artist: not played (Rule 30)
                note = f"Not on Spotify by {artist[:40]}: '{want[:60]}' (closest: {_closest(chosen)[:90]}) -- {action} NOT run"
                log(f"{_RESOLVE_MARKER} ABORT {note} q={q!r} ({len(items)} hit(s), {ms}ms) [artist-must-agree v2.76]")
                return False, note, None
            match = "exact" if best[3] else ("title+artist" if best[5] else "title")
            match += f", result {best[4]} of {len(items)}"
        uri = chosen.get("uri") or (f"spotify:{kind}:{chosen.get('id')}" if chosen.get("id") else "")
        if not uri:
            note = f"Spotify returned an item without an address for '{q[:80]}' -- {action} NOT run"
            log(f"{_RESOLVE_MARKER} ABORT {note}")
            return False, note, None
        got_artist = ((chosen.get("artists") or [{}])[0] or {}).get("name", "")
        got_title  = chosen.get("name", "")
        cmd["uri"] = uri
        if not cmd.get("title"):  cmd["title"] = got_title
        if not cmd.get("artist"): cmd["artist"] = got_artist
        if kind == "track" and not cmd.get("album"):
            cmd["album"] = (chosen.get("album") or {}).get("name", "")
        data = {"kind": kind, "query": q, "uri": uri, "title": got_title, "artist": got_artist, "match": match,
                "hits": len(items), "ms": ms}
        note = f"looked up '{q[:60]}' -> '{got_title}'{' by ' + got_artist if got_artist else ''} ({match}, {len(items)} hit(s), {ms}ms)"
        log(f"{_RESOLVE_MARKER} {action}: {note} uri={uri}")
        return True, note, data
    except Exception as e:
        note = f"Lookup raised ({str(e)[:100]}) -- {action} NOT run"
        log(f"{_RESOLVE_MARKER} ABORT {note}")
        return False, note, None


# --- v2.59 G8: CASE-INSENSITIVE MUSIC-SERVICE NAME RESOLUTION ------------------
# SoCo's MusicService(name) lookup is case-SENSITIVE against the subscribed
# service list — a caller's 'qobuz' matches nothing and fails with a confusing
# error (G8 gate finding, design_v258_release_plan.md T2). Resolve every
# caller-supplied service name to its canonical casing BEFORE use; WARN when
# normalization was needed so sloppy callers are visible in the logs.
_MUSIC_SERVICE_CANONICAL = {"qobuz": "Qobuz", "spotify": "Spotify",
                            "apple music": "Apple Music", "applemusic": "Apple Music",
                            "tunein": "TuneIn", "sonos radio": "Sonos Radio"}

def _resolve_music_service_name(name):
    """v2.59 G8: return the canonically-cased music service name for `name`.
    Order: exact match against the device's live service list wins; else
    case-insensitive match against that list; else the static canonical map;
    else return the input unchanged (fail-open — MusicService() then raises its
    own descriptive error, which is more useful than us guessing)."""
    if not name or not isinstance(name, str):
        return name
    raw = name.strip()
    # Fast path: already-canonical names skip the live SoCo service-list call
    # (one SMAPI/registry read per command otherwise — needless on every send).
    if raw in _MUSIC_SERVICE_CANONICAL.values():
        return raw
    try:
        available = []
        try:
            from soco.music_services import MusicService
            available = list(MusicService.get_all_music_services_names())
        except Exception as _ms_err:
            log(f"[svc-name] live service list unavailable ({_ms_err}); using static map")
        if raw in available:
            return raw
        low = raw.lower()
        for _cand in available:
            if _cand.lower() == low:
                log(f"[svc-name] WARN: normalized service name '{raw}' -> '{_cand}' (case-insensitive live match)")
                return _cand
        _canon = _MUSIC_SERVICE_CANONICAL.get(low)
        if _canon and _canon != raw:
            log(f"[svc-name] WARN: normalized service name '{raw}' -> '{_canon}' (static map)")
            return _canon
    except Exception as _rs_err:
        log(f"[svc-name] resolution failed for '{raw}' (fail-open): {_rs_err}")
    return raw

# v2.54 B3: nightly auth canary — one cheap SMAPI search per music service.
# Catches per-device service-token expiry while idle so expired credentials
# surface as an error-ring badge instead of a mystery toast days later.
# Alert once per expiry episode; reset on first success (Rule 11).
# v2.63: episode state PERSISTS across restarts (canary_state.json) — it was
# in-memory, so every service update re-alerted the SAME ongoing episode (14
# groundhog-day alerts 7/30–8/16 for one continuous Spotify expiry).
# v2.63: Spotify is DEMOTED to log-only — SMAPI Spotify search was retired
# from every play path in v2.54 B2 (relink provably can't fix its token,
# 2026-07-29; resolution = Web API app token, playback = ShareLink/direct URI,
# both self-refreshing). Its expiry is expected and non-actionable. Qobuz IS
# still on a play path (search action default + play_album native DIDL) and
# keeps alerting.
# Apple Music is NOT canaried — its SMAPI rejects soco search() entirely
# (SOAP-ENV:Server faults, see play_album v2.47.1 notes), so a failure there
# tells us nothing about auth.
_canary_expired = {}
_CANARY_LOG_ONLY = ("Spotify",)   # expected-expired services: log, never post_error
CANARY_STATE_PATH = INSTALL_DIR / "canary_state.json"
try:
    if CANARY_STATE_PATH.exists():
        _canary_expired.update(json.loads(CANARY_STATE_PATH.read_text(encoding="utf-8")))
        print(f"[canary] v2.63 persistent episodes loaded: {_canary_expired}")
except Exception as _cs_err:
    print(f"[canary] WARNING: failed to load canary_state.json: {_cs_err}")

def _save_canary_state():
    try:
        CANARY_STATE_PATH.write_text(json.dumps(_canary_expired), encoding="utf-8")
    except Exception as _cs_err:
        log(f"[canary] WARNING: persist failed: {_cs_err}")

def _run_auth_canary():
    if not sonos_commander:
        return
    from soco.music_services import MusicService
    for svc in ("Spotify", "Qobuz"):
        try:
            list(MusicService(svc).search("albums", "canary", 0, 1))
            if _canary_expired.get(svc):
                log(f"[canary] {svc} search token RECOVERED — clearing expiry episode")
            else:
                log(f"[canary] {svc} search token OK")
            if _canary_expired.get(svc) is not False:
                _canary_expired[svc] = False
                _save_canary_state()
        except Exception as e:
            msg = str(e)
            if "auth" in msg.lower() or "token" in msg.lower():
                if not _canary_expired.get(svc):
                    _canary_expired[svc] = True
                    _save_canary_state()
                    if svc in _CANARY_LOG_ONLY:
                        log(f"[canary] {svc} search token expired — EXPECTED (retired from "
                            f"play path v2.54 B2; Web API + direct URIs in use; not alerting) (v2.63)")
                    else:
                        post_error(f"Auth canary: {svc} search token expired on {computer}: {msg[:150]}",
                                   context=f"service={svc}", module="canary")
                else:
                    log(f"[canary] {svc} still expired (episode already noted; persisted)")
            else:
                log(f"[canary] {svc} search failed (non-auth, not alerting): {msg[:120]}")


# --- SONOS: DISCOVERY -------------------------------------------------------
def get_coordinators():
    """Single discovery + device map build (v2.24).
    One soco.discover(timeout=3) per cycle. Builds both:
    - coordinators list (returned)
    - current_devices_by_name (updated as side effect)
    Replaces the old pattern of discover(8) + separate discover(5) for device map."""
    global current_devices_by_name
    try:
        import soco
        devices = soco.discover(timeout=3)
        if not devices: return []
        coordinators = {}
        all_devices = {}
        now_t = time.time()
        for dev in devices:
            ip = dev.ip_address
            # Skip IPs that timed out recently (avoid hang per offline speaker)
            if ip in _offline_ips:
                if now_t - _offline_ips[ip] < OFFLINE_RECHECK_SECS:
                    continue
                else:
                    del _offline_ips[ip]
                    log(f"Retrying previously offline speaker at {ip}")
            try:
                # Build device map (replaces second soco.discover)
                all_devices[dev.player_name] = dev
                g = dev.group
                if g and dev == g.coordinator:
                    coordinators[dev.player_name] = dev
            except Exception as e:
                err_s = str(e).lower()
                if any(k in err_s for k in ("timed out", "max retries", "connection")):
                    _offline_ips[ip] = now_t
                    log(f"Speaker at {ip} unreachable -- skipping for {OFFLINE_RECHECK_SECS}s")
                else:
                    try:
                        all_devices[dev.player_name] = dev
                        coordinators[dev.player_name] = dev
                    except Exception:
                        pass
        # Atomic swap of device map
        current_devices_by_name = all_devices
        return list(coordinators.values())
    except Exception as e:
        log(f"Discovery error: {e}")
        return []


def _jit_discover(room_name):
    """JIT discovery fallback for commands targeting unknown rooms (v2.24).
    If a command targets a room not in current_devices_by_name, do a quick
    one-shot discover to find it. Returns the device or None."""
    global current_devices_by_name
    try:
        import soco
        log(f"[JIT] Room '{room_name}' not in cache -- running one-shot discovery")
        devices = soco.discover(timeout=3)
        if not devices:
            log(f"[JIT] Discovery found no devices")
            return None
        found = None
        for dev in devices:
            try:
                name = dev.player_name
                current_devices_by_name[name] = dev
                if name == room_name:
                    found = dev
                    # Clear offline status if it was quarantined
                    ip = dev.ip_address
                    if ip in _offline_ips:
                        del _offline_ips[ip]
                    if name in speaker_offline_since:
                        del speaker_offline_since[name]
                        speaker_failures[name] = 0
            except Exception:
                pass
        if found:
            log(f"[JIT] Found '{room_name}' via one-shot discovery")
        else:
            log(f"[JIT] Room '{room_name}' not found even after discovery")
        return found
    except Exception as e:
        log(f"[JIT] Discovery error: {e}")
        return None

# --- SONOS: TRACK INFO ------------------------------------------------------

def get_container_context(device):
    """Get the playlist/album/station context from Sonos position info.
    Uses GetPositionInfo which has the EnqueuedTransportURI -- the actual
    Spotify playlist/album/station URI (not the Sonos queue URI)."""
    try:
        pos = device.avTransport.GetPositionInfo(InstanceID=0)
        container_uri = ""
        container_name = ""
        container_type = ""

        # DEBUG: dump all position info keys
        debug_data = {"position_info": {}, "media_info": {}}
        for k, v in pos.items():
            val_str = str(v)[:500] if v else ""
            debug_data["position_info"][k] = val_str

        # Try GetMediaInfo for the queue-level container
        try:
            media = device.avTransport.GetMediaInfo(InstanceID=0)
            media_uri = media.get("CurrentURI", "")
            media_meta = media.get("CurrentURIMetaData", "")
            for k, v in media.items():
                val_str = str(v)[:500] if v else ""
                debug_data["media_info"][k] = val_str
        except Exception:
            media_uri = ""
            media_meta = ""

        # Write debug dump once (first track only)
        import json, os
        debug_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sonos_transport_debug.json")
        if not os.path.exists(debug_path):
            try:
                with open(debug_path, "w") as df:
                    json.dump(debug_data, df, indent=2, default=str)
                log(f"DEBUG: Wrote transport debug to {debug_path}")
            except Exception as e:
                log(f"DEBUG: Failed to write debug: {e}")

        # Get enqueued transport URI from position info
        enq_uri = pos.get("EnqueuedTransportURI", "") or ""
        enq_meta = pos.get("EnqueuedTransportURIMetaData", "") or ""

        # Prefer EnqueuedTransportURI -- it's the actual playlist/album
        if enq_uri and not enq_uri.startswith("x-rincon-queue:"):
            container_uri = enq_uri
            meta_xml = enq_meta
        elif media_uri and not media_uri.startswith("x-rincon-queue:") and not media_uri.startswith("x-rincon:"):
            container_uri = media_uri
            meta_xml = media_meta
        else:
            # Both are queue URIs -- try metadata anyway
            container_uri = enq_uri or media_uri
            meta_xml = enq_meta or media_meta

        # Parse metadata XML for name and type
        if meta_xml and meta_xml != "NOT_IMPLEMENTED":
            try:
                clean = re.sub(r'\sxmlns[^"]*"[^"]*"', '', meta_xml)
                root = ET.fromstring(clean)
                for elem in root.iter():
                    tag = elem.tag.split("}")[-1] if "}" in elem.tag else elem.tag
                    if tag == "title" and elem.text:
                        container_name = elem.text.strip()
                    elif tag == "class" and elem.text:
                        container_type = elem.text.strip()
            except ET.ParseError:
                pass

        # Skip if slave in group or no useful data
        if not container_uri or container_uri.startswith("x-rincon:"):
            return None

        # Decode Spotify URIs from container_uri for cleaner data
        spotify_context = ""
        if "spotify" in container_uri.lower():
            m = re.search(r'spotify[:%]3[aA]([^?&]+)', container_uri)
            if m:
                spotify_context = "spotify:" + m.group(1).replace("%3a", ":").replace("%3A", ":")

        return {
            "container_uri": container_uri,
            "container_name": container_name,
            "container_type": container_type,
            "spotify_context": spotify_context,
        }
    except Exception as _cc_err:
        # v2.44: was a silent `return None` -- it hid a NameError (missing import re)
        # for months, nulling container context on every track. Never swallow silently.
        log(f"[container] get_container_context failed: {type(_cc_err).__name__}: {_cc_err}")
        return None


# --- v2.59 C3: CAPTURE-SIDE CONTAINER SANITIZE (L1/L2/L3) ----------------------
# Sanitize ONCE, at the source (get_track_info, right after get_container_context)
# so every downstream consumer — history buffer, SSE pending rows, state ring
# (F9), room_state — receives the same cleaned container. Design:
# review_impl_v1.md §C3(c). Every layer FAILS OPEN: when it cannot judge
# (missing DIDL album — Qobuz; no marker; no cu) it keeps the container.
# Suppression nulls the whole ctx (including spotify_context — S2) and stamps
# archaeology fields so the first week of v2.59 is auditable via one SQL query
# over raw_metadata instead of a shadow-mode release.

def _norm_ctx_str(s):
    """Normalize a name for album/container comparison (mirrors the sessionizer
    read-guard's normStr semantics: lowercase, alnum runs only)."""
    return re.sub(r'[^a-z0-9]+', ' ', (s or '').lower()).strip()

def _ctx_names_match(container_name, track_album):
    """v2.61 FUZZY ctx-name match (Rule 10 class fix, 2026-08-08 Bettye LaVette
    incident): senders decorate display titles ('🎛️ Album (2005) — Artist') and
    that decorated string flows into queue provenance / stale-Enqueued markers /
    captured DIDL. A decorated-but-CORRECT name must never read as a MISMATCH
    in a staleness guard (the old strict equality skipped the overlay AND
    self-heal-cleared legit provenance -> organic album plays lost context).
    Match when: equal after normalization, OR either normalized name contains
    the other (>=4 chars on the contained side, so year fragments like '1989'
    inside '(1989)' decoration can't false-match short album titles).
    Missing either name -> True (fail open: absence is not proof of staleness;
    every call site separately requires both names present before suppressing).
    Used by: _overlay_prov_guard, sanitize_container L1 + L2."""
    a = _norm_ctx_str(container_name)
    b = _norm_ctx_str(track_album)
    if not a or not b:
        return True
    if a == b:
        return True
    if len(b) >= 4 and b in a:
        return True
    if len(a) >= 4 and a in b:
        return True
    return False

def _spotify_track_id(u):
    """Extract a spotify track id from either native (spotify:track:ID) or
    sonos-encoded (x-sonos-spotify:spotify%3atrack%3aID?...) URI forms."""
    if not u: return ""
    ul = u.replace("%3a", ":").replace("%3A", ":").lower()
    m = re.search(r'spotify:track:([a-z0-9]+)', ul)
    return m.group(1) if m else ""

def _same_track_uri(u1, u2):
    """True when two URIs name the same track (exact match, or same spotify id
    across native/sonos encodings)."""
    if not u1 or not u2: return False
    if u1 == u2: return True
    t1, t2 = _spotify_track_id(u1), _spotify_track_id(u2)
    return bool(t1) and t1 == t2

def _is_album_container(cu, ctype):
    """Album-typed container: upnp class mentions album, or the URI carries a
    spotify/encoded album id (x-rincon-cpcontainer:...album%3a... / spotify:album:)."""
    cul = (cu or "").lower()
    return ("album" in (ctype or "").lower()) or ("album%3a" in cul) or ("album:" in cul)

def _is_station_container(cu, ctype):
    """Station/broadcast container, or a container URI that is itself a stream
    URI (self-describing) — L3 must never strip these (T-C3.5 radio)."""
    ctl = (ctype or "").lower()
    if "audiobroadcast" in ctl or "radio" in ctl:
        return True
    cul = (cu or "").lower()
    return any(cul.startswith(p) for p in STREAM_URI_PREFIXES)

def _suppression_fields(ctx, reason):
    """Archaeology fields stamped onto track_info (and thus buffer rows /
    raw_metadata) whenever a layer suppresses a container."""
    return {"suppressed_container_name": (ctx or {}).get("container_name", ""),
            "suppressed_container_uri":  (ctx or {}).get("container_uri", ""),
            "suppressed_container_type": (ctx or {}).get("container_type", ""),
            "context_suppressed_reason": reason}

def sanitize_container(ctx, track_uri, track_album, coord_name):
    """v2.59 C3: decide whether the captured container context is STALE and must
    be suppressed. Returns (ctx_or_None, extra_track_fields).
    L1 — insert-marker: at insert-play time the command path recorded the exact
         Enqueued URI it knew had just gone stale (see _set_stale_enqueued).
         Album kind fires only while the observed track album MATCHES the
         inserted album — when the album ends and the old queue resumes, the
         old container is again correct and L1 releases (T-C3.4). Track kind
         (Q6) fires on the injected track itself and blocks the provenance
         overlay too (honest no-context).
    L2 — album-typed container whose name mismatches the track's own DIDL album
         (capture-side mirror of the shipped sessionizer read guard).
    L3 — stream playback (STREAM_URI_PREFIXES incl. x-sonos-vli) carrying a
         non-station container that isn't the stream itself: the container
         describes the WRONG thing (a leftover queue).
    Level-triggered (Rule 27): the marker is compared against observed state on
    EVERY poll, never consumed as a one-shot event. NEVER raises — any internal
    error fails open and keeps the container."""
    fields = {}
    try:
        cu    = (ctx or {}).get("container_uri", "") or ""
        cname = (ctx or {}).get("container_name", "") or ""
        ctype = (ctx or {}).get("container_type", "") or ""
        m = _get_stale_enqueued(coord_name)
        # Marker lifecycle: a genuinely NEW non-queue Enqueued URI means a real
        # load happened (ours or native-app) — the marker's staleness claim no
        # longer describes reality, so release it (Rule 11).
        if (m and cu and not cu.startswith("x-rincon-queue")
                and cu != m.get("uri", "") and not _same_track_uri(cu, m.get("uri", ""))):
            _clear_stale_enqueued(coord_name, f"new Enqueued observed ({cu[:60]})")
            m = None
        # L1 (Q6 kind) — injected one-off track: suppress with NO overlay
        # fallback. context_source='inserted_track' is the overlay-blocking flag
        # (post_history and _retire_to_state_ring both honor it). This check
        # runs even when ctx is None so the flag still blocks the overlay.
        if (m and m.get("kind") == "inserted_track"
                and _same_track_uri(track_uri, m.get("expected_uri", ""))):
            fields["context_source"] = "inserted_track"
            if ctx:
                fields.update(_suppression_fields(ctx, "inserted_track"))
                log(f"[sanitize] {coord_name}: SUPPRESSED container '{cname}' ({ctype}) "
                    f"reason=inserted_track (injected one-off, honest no-context)")
                return None, fields
            log(f"[sanitize] {coord_name}: inserted_track flag set (no container present) — overlay blocked")
            return ctx, fields
        if not ctx:
            return ctx, fields
        # L1 (album kind) — the exact stale URI we predicted, while the track's
        # album matches the album we insert-played: suppress; the v2.55
        # provenance overlay then stamps the CORRECT context (the album).
        if (m and m.get("kind") == "insert_album" and cu and cu == m.get("uri", "")
                and track_album and m.get("expected_album")
                # v2.61: fuzzy match — a decorated expected_album must still
                # fire the suppression while the inserted album plays (Rule 10).
                and _ctx_names_match(m.get("expected_album", ""), track_album)):
            fields.update(_suppression_fields(ctx, "stale_enqueued_after_insert"))
            log(f"[sanitize] {coord_name}: SUPPRESSED container '{cname}' ({ctype}) "
                f"reason=stale_enqueued_after_insert (insert-play marker, track_album='{track_album}')")
            return None, fields
        # L2 — album-typed container, name mismatch vs the track's own DIDL
        # album. Fails open when either name is missing (Qobuz empty DIDL).
        if (_is_album_container(cu, ctype) and track_album and cname
                # v2.61: fuzzy match (was strict) — decorated container names
                # must not suppress their own legit context (Rule 10).
                and not _ctx_names_match(cname, track_album)):
            fields.update(_suppression_fields(ctx, "album_name_mismatch"))
            log(f"[sanitize] {coord_name}: SUPPRESSED container '{cname}' ({ctype}) "
                f"reason=album_name_mismatch (track_album='{track_album}')")
            return None, fields
        # L3 — stream playback carrying a non-station container that isn't the
        # stream itself (e.g. leftover queue container during Spotify Connect /
        # AirPlay / line-in). Station containers and self-describing URIs pass.
        if (track_uri and any(track_uri.lower().startswith(p) for p in STREAM_URI_PREFIXES)
                and not _is_station_container(cu, ctype) and cu != track_uri):
            fields.update(_suppression_fields(ctx, "stream_playback_queue_container"))
            log(f"[sanitize] {coord_name}: SUPPRESSED container '{cname}' ({ctype}) "
                f"reason=stream_playback_queue_container (stream uri='{track_uri[:60]}')")
            return None, fields
        return ctx, fields
    except Exception as _san_err:
        # Fail open: a sanitize bug must never strip legitimate context.
        log(f"[sanitize] ERROR (fail-open, keeping container): {type(_san_err).__name__}: {_san_err}")
        return ctx, fields


def get_track_info(device):
    name = device.player_name
    now_epoch = time.time()
    if name in speaker_offline_since:
        if now_epoch - speaker_offline_since[name] < OFFLINE_RECHECK_SECS:
            return None
        log(f"Retrying offline speaker: {name}")
        del speaker_offline_since[name]
        speaker_failures[name] = 0
    try:
        # v2.24: Use snapshot transport state (already queried by _build_poll_snapshot)
        # to avoid race condition where snapshot and get_track_info disagree on state.
        cached_state = _last_transport_states.get(name)
        if cached_state:
            state = cached_state
        else:
            state = device.get_current_transport_info().get("current_transport_state", "STOPPED")
            log(f"[diag] get_track_info: cache miss for '{name}', live query returned '{state}'")
        if state not in ("PLAYING", "TRANSITIONING"):
            speaker_failures[name] = 0
            return None
        info  = device.get_current_track_info()
        title = info.get("title", "").strip()
        uri      = info.get("uri", "")
        metadata = info.get("metadata", "")
        # Radio/TuneIn streams often have empty or garbage titles.
        # Detect stream URIs and provide a synthetic title instead of discarding.
        _STREAM_PREFIXES = ("x-rincon-mp3radio:", "x-sonosapi-stream:", "x-sonosapi-radio:",
                            "x-rincon-stream:", "aac://", "x-sonosapi-hls:")
        _is_radio_stream = any(uri.lower().startswith(p) for p in _STREAM_PREFIXES)
        # Filter Sonos internal state strings that leak through during transitions
        _JUNK_TITLES = ("ZPSTR_CONNECTING", "ZPSTR_BUFFERING", "NOT_IMPLEMENTED", "x-sonosapi-stream:")
        if title.upper() in (j.upper() for j in _JUNK_TITLES):
            title = ""
        # v2.37: Enhanced DIDL metadata extraction with raw AVTransport fallback
        artist_raw = info.get("artist", "").strip()
        album_raw  = info.get("album", "").strip()
        import re as _re
        from html import unescape as _html_unescape
        # v2.39: Capture album identifiers from DIDL for album-level replay
        didl_parent_id = ""
        didl_album_art_uri = ""

        # --- Phase 1: Try SoCo's metadata field (TrackMetaData from GetPositionInfo) ---
        if metadata and (not artist_raw or not album_raw or not title):
            try:
                if not title or not artist_raw:
                    log(f"[DIDL-debug] SoCo metadata for {name} ({len(metadata)}b): {metadata[:500]}")
                # Try with and without HTML entity decoding
                for _src in [metadata, _html_unescape(metadata)]:
                    if not title:
                        _dc = _re.search(r'<dc:title>([^<]+)</dc:title>', _src)
                        if _dc:
                            title = _dc.group(1).strip()
                            log(f"[DIDL-fallback] Recovered title from DIDL XML: '{title}' for {name}")
                    if not artist_raw:
                        _cr = _re.search(r'<dc:creator>([^<]+)</dc:creator>', _src)
                        if _cr:
                            artist_raw = _cr.group(1).strip()
                            log(f"[DIDL-fallback] Recovered artist from DIDL XML: '{artist_raw}' for {name}")
                    if not album_raw:
                        _al = _re.search(r'<upnp:album>([^<]+)</upnp:album>', _src)
                        if _al:
                            album_raw = _al.group(1).strip()
                    # v2.39: Extract parentID (album container) and albumArtURI
                    if not didl_parent_id:
                        _pid = _re.search(r'parentID="([^"]*)"', _src)
                        if _pid:
                            didl_parent_id = _pid.group(1).strip()
                    if not didl_album_art_uri:
                        _aau = _re.search(r'<upnp:albumArtURI>([^<]+)</upnp:albumArtURI>', _src)
                        if _aau:
                            didl_album_art_uri = _aau.group(1).strip()
                    if title and artist_raw:
                        break  # Got what we need
            except Exception as _e:
                log(f"[DIDL-fallback] Parse error: {_e}")

        # --- Phase 2: If still missing, try raw AVTransport GetPositionInfo ---
        if not title or not artist_raw:
            try:
                _raw = device.avTransport.GetPositionInfo(InstanceID=0)
                _raw_meta = _raw.get("TrackMetaData", "")
                _enq_meta = _raw.get("EnqueuedTransportURIMetaData", "")
                # Log raw fields for diagnostics
                log(f"[DIDL-raw] GetPositionInfo for {name}:")
                log(f"[DIDL-raw]   TrackURI: {_raw.get('TrackURI', '')[:120]}")
                log(f"[DIDL-raw]   TrackMetaData type={type(_raw_meta).__name__} len={len(str(_raw_meta))}")
                if _raw_meta and isinstance(_raw_meta, str) and len(_raw_meta) > 10:
                    log(f"[DIDL-raw]   TrackMetaData: {str(_raw_meta)[:500]}")
                elif not isinstance(_raw_meta, str) and hasattr(_raw_meta, 'title'):
                    # SoCo may parse it into a DidlObject (but not a plain str — str.title is a method!)
                    log(f"[DIDL-raw]   TrackMetaData is DidlObject: title='{getattr(_raw_meta, 'title', '')}' creator='{getattr(_raw_meta, 'creator', '')}'")
                    if not title and getattr(_raw_meta, 'title', ''):
                        _t = _raw_meta.title
                        if isinstance(_t, str):
                            title = _t
                        log(f"[DIDL-raw] Recovered title from DidlObject: '{title}'")
                    if not artist_raw and getattr(_raw_meta, 'creator', ''):
                        artist_raw = _raw_meta.creator
                        log(f"[DIDL-raw] Recovered artist from DidlObject: '{artist_raw}'")
                    if not album_raw and getattr(_raw_meta, 'album', ''):
                        album_raw = getattr(_raw_meta, 'album', '')
                    # v2.39: Extract album identifiers from DidlObject
                    if not didl_parent_id and getattr(_raw_meta, 'parent_id', ''):
                        didl_parent_id = str(getattr(_raw_meta, 'parent_id', ''))
                    if not didl_album_art_uri and getattr(_raw_meta, 'album_art_uri', ''):
                        didl_album_art_uri = str(getattr(_raw_meta, 'album_art_uri', ''))
                else:
                    log(f"[DIDL-raw]   TrackMetaData: {repr(str(_raw_meta))[:200]}")
                    # v2.39: Try regex on raw string for parentID/albumArtURI
                    if not didl_parent_id:
                        _pid = _re.search(r'parentID="([^"]*)"', str(_raw_meta))
                        if _pid:
                            didl_parent_id = _pid.group(1).strip()
                    if not didl_album_art_uri:
                        _aau = _re.search(r'<upnp:albumArtURI>([^<]+)</upnp:albumArtURI>', str(_raw_meta))
                        if _aau:
                            didl_album_art_uri = _aau.group(1).strip()
                # Also try EnqueuedTransportURIMetaData
                if (_enq_meta and isinstance(_enq_meta, str) and len(_enq_meta) > 10
                        and (not title or not artist_raw)):
                    log(f"[DIDL-raw]   EnqueuedMeta: {str(_enq_meta)[:500]}")
                    for _src in [_enq_meta, _html_unescape(_enq_meta)]:
                        if not title:
                            _dc = _re.search(r'<dc:title>([^<]+)</dc:title>', _src)
                            if _dc:
                                title = _dc.group(1).strip()
                                log(f"[DIDL-raw] Recovered title from EnqueuedMeta: '{title}'")
                        if not artist_raw:
                            _cr = _re.search(r'<dc:creator>([^<]+)</dc:creator>', _src)
                            if _cr:
                                artist_raw = _cr.group(1).strip()
                                log(f"[DIDL-raw] Recovered artist from EnqueuedMeta: '{artist_raw}'")
                elif not isinstance(_enq_meta, str) and hasattr(_enq_meta, 'title'):
                    log(f"[DIDL-raw]   EnqueuedMeta is DidlObject: title='{getattr(_enq_meta, 'title', '')}'")
                    if not title and getattr(_enq_meta, 'title', ''):
                        _t = _enq_meta.title
                        if isinstance(_t, str):
                            title = _t
            except Exception as _e:
                log(f"[DIDL-raw] GetPositionInfo fallback error: {_e}")

        # v2.39: Extract album identifiers unconditionally from metadata string
        # (Phase 1/2 are gated on missing title/artist, but we need parentID/albumArtURI
        #  even when SoCo already gives us title/artist/album)
        if metadata and not didl_parent_id:
            try:
                _pid = _re.search(r'parentID="([^"]*)"', metadata)
                if _pid:
                    didl_parent_id = _pid.group(1).strip()
                if not didl_parent_id:
                    _pid = _re.search(r'parentID="([^"]*)"', _html_unescape(metadata))
                    if _pid:
                        didl_parent_id = _pid.group(1).strip()
            except Exception as _e:
                log(f"[DIDL-album] parentID parse error: {_e}")
        if metadata and not didl_album_art_uri:
            try:
                _aau = _re.search(r'<upnp:albumArtURI>([^<]+)</upnp:albumArtURI>', metadata)
                if _aau:
                    didl_album_art_uri = _aau.group(1).strip()
                if not didl_album_art_uri:
                    _aau = _re.search(r'<upnp:albumArtURI>([^<]+)</upnp:albumArtURI>', _html_unescape(metadata))
                    if _aau:
                        didl_album_art_uri = _aau.group(1).strip()
            except Exception as _e:
                log(f"[DIDL-album] albumArtURI parse error: {_e}")
        # Also try the raw DidlObject attributes if metadata is a parsed object
        if metadata and (not didl_parent_id or not didl_album_art_uri):
            try:
                if not isinstance(metadata, str) and not didl_parent_id and getattr(metadata, 'parent_id', ''):
                    didl_parent_id = str(getattr(metadata, 'parent_id', ''))
                if not isinstance(metadata, str) and not didl_album_art_uri and getattr(metadata, 'album_art_uri', ''):
                    didl_album_art_uri = str(getattr(metadata, 'album_art_uri', ''))
            except Exception:
                pass

        # v2.41: DIDL fields (parentID, albumArtURI) flow silently into ring buffer.
        # Per-poll logging removed — parentID is -1 for all services (Spotify/Qobuz/Apple Music).

        # --- Phase 3 (v2.37): URI metadata cache from play_next commands ---
        # Qobuz/Apple Music DIDL from Sonos is often empty. If we played the track
        # via play_next, we cached the metadata then. Look it up now.
        _URI_CACHE_TTL = 4 * 3600  # 4 hours
        if uri and (not title or not artist_raw) and uri in _uri_metadata_cache:
            _cached = _uri_metadata_cache[uri]
            if time.time() - _cached["ts"] < _URI_CACHE_TTL:
                if not title and _cached["title"]:
                    title = _cached["title"]
                    log(f"[DIDL-cache] Recovered title from play_next cache: '{title}' for {name}")
                if not artist_raw and _cached["artist"]:
                    artist_raw = _cached["artist"]
                    log(f"[DIDL-cache] Recovered artist from play_next cache: '{artist_raw}' for {name}")
                if not album_raw and _cached["album"]:
                    album_raw = _cached["album"]
                    log(f"[DIDL-cache] Recovered album from play_next cache: '{album_raw}' for {name}")
            else:
                del _uri_metadata_cache[uri]  # expired

        if not title:
            if _is_radio_stream:
                # Derive a synthetic title from the URI
                uri_lower = uri.lower()
                if "kcrw" in uri_lower:
                    title = "KCRW Eclectic 24"
                elif "kexp" in uri_lower:
                    title = "KEXP"
                else:
                    title = "Radio Stream"
            else:
                # v2.35: Last resort — use service name so Now Playing still fires
                _svc = detect_service(uri, metadata)
                if _svc and _svc not in ("unknown",):
                    _svc_label = _svc.replace("sonos_", "").replace("_", " ").title()
                    title = f"{_svc_label} Track"
                    log(f"[DIDL-fallback] Using synthetic title '{title}' for {uri[:80]} on {name}")
                    log(f"[DIDL-fallback] Raw info keys: title='{info.get('title','')}' artist='{info.get('artist','')}' uri='{uri[:80]}' meta_len={len(metadata)}")
                else:
                    log(f"[now-playing] Dropping empty-title track on {name}: uri={uri[:80]} meta_len={len(metadata)}")
                    speaker_failures[name] = 0
                    return None
        dur_str  = info.get("duration", "0:00:00")
        dur_secs = 0
        try:
            p = dur_str.split(":")
            if len(p) == 3:
                dur_secs = int(p[0])*3600 + int(p[1])*60 + int(p[2])
        except Exception: pass
        try:    members = list(dict.fromkeys(m.player_name for m in device.group.members if getattr(m, "is_visible", True)))  # v2.36: deduplicate (SoCo sometimes returns coordinator twice); v2.54: skip invisible bonded units
        except: members = [device.player_name]
        speaker_failures[name] = 0
        # v2.38: Safety net — ensure title/artist/album are plain strings (never method refs)
        for _field_name, _field_val in [("title", title), ("artist", artist_raw), ("album", album_raw)]:
            if _field_val and not isinstance(_field_val, str):
                log(f"[DIDL-safety] Non-string {_field_name} detected: {type(_field_val).__name__} = {repr(_field_val)[:100]} -- clearing")
                if _field_name == "title": title = None
                elif _field_name == "artist": artist_raw = None
                elif _field_name == "album": album_raw = None
        if not title:
            _svc = detect_service(uri, metadata)
            if _svc and _svc not in ("unknown",):
                _svc_label = _svc.replace("sonos_", "").replace("_", " ").title()
                title = f"{_svc_label} Track"
                log(f"[DIDL-safety] Used synthetic title '{title}' after clearing non-string")
            else:
                log(f"[DIDL-safety] No valid title after clearing non-string on {name}")
                return None
        ctx = get_container_context(device)
        # v2.59 C3: sanitize ONCE at the source — history buffer, SSE rows,
        # state ring (F9) and room_state all receive the same cleaned container.
        # _san_fields carries suppression archaeology (+ Q6 inserted_track flag)
        # onto track_info so buffer rows land them in raw_metadata.
        ctx, _san_fields = sanitize_container(ctx, uri, album_raw, device.player_name)
        # v2.62 [ctx-diag] field-study line lived here (v2.62.0–v2.67.0). Verdict
        # harvested 2026-08-25: organic Spotify/Sonos-app plays report NO container
        # name (empty string), only the spotify context URI; pre==post always.
        # Removed in v2.68.0 — container display names for radio/organic plays must
        # come from our own resolution, not the speaker.
        # v2.62 INSERT-RANGE ATTRIBUTION: sanitize left this row honest-blank
        # (typical for our own play_next/add_to_queue container inserts — the
        # speaker still reports the PREVIOUS load's Enqueued container, which
        # the stale-markers correctly suppress). If the row's queue position
        # falls inside exactly one verified insert range, we KNOW which
        # container put it there — receipt-based, not inferred. Stamp it.
        # Never overrides a real container that survived sanitize.
        try:
            # v2.62.1 FIX: honest-blank rows are NOT ctx=None — sanitize leaves
            # the bare queue container (x-rincon-queue:RINCON...#0, empty name,
            # no spotify_context). Field-verified 2026-08-15 bench: Ella row at
            # pos 4 showed post[kind=x-rincon-queue name=''] and the stamp never
            # fired. Treat that shape as blank too.
            _ctx_blankish = (ctx is None) or (
                (ctx.get("container_uri", "") or "").startswith("x-rincon-queue")
                and not (ctx.get("container_name", "") or "").strip()
                and not (ctx.get("spotify_context", "") or "")
            )
            if _ctx_blankish:
                _qpos = int(info.get("playlist_position", 0) or 0)
                _rng = _range_context(device.player_name, _qpos)
                if _rng:
                    _rng_uri = _rng.get("uri", "") or ""
                    ctx = {
                        "container_uri": _rng_uri,
                        "container_name": _rng.get("name", "") or "",
                        "container_type": ("object.container.playlistContainer"
                                           if _rng.get("type") == "playlist"
                                           else "object.container.album.musicAlbum"),
                        "spotify_context": _rng_uri if _rng_uri.startswith("spotify:") else "",
                    }
                    _san_fields = dict(_san_fields or {})
                    _san_fields["context_source"] = "insert_range"
                    log(f"[insert-range] {device.player_name}: STAMPED pos {_qpos} -> "
                        f"'{ctx['container_name']}' ({_rng.get('type')}) "
                        f"range [{_rng['pos_start']},{_rng['pos_end']}] (receipt-based)")
        except Exception as _ir_err:
            log(f"[insert-range] capture stamp failed (benign, row stays blank): {_ir_err}")
        _ti = {"title": title, "artist": artist_raw,
               "album": album_raw, "uri": uri,
               "service": detect_service(uri, metadata),
               "duration_seconds": dur_secs, "rooms": members,
               "coordinator": device.player_name,
               "container": ctx,
               "didl_parent_id": didl_parent_id,
               "didl_album_art_uri": didl_album_art_uri,
               # v2.54 rider: raw DIDL travels to history so per-service metadata
               # archaeology (containers, art, full titles) is possible later.
               # Capped at 4 KB — classical DIDL can be huge.
               "didl_raw": (metadata[:4096] if isinstance(metadata, str) else "")}
        if _san_fields:
            _ti.update(_san_fields)
        return _ti
    except Exception as e:
        failures = speaker_failures.get(name, 0) + 1
        speaker_failures[name] = failures
        if failures == OFFLINE_THRESHOLD:
            speaker_offline_since[name] = now_epoch
            msg = f"Speaker '{name}' offline after {failures} failures: {e}"
            log(f"[WARN] {msg}")
            post_error(msg, context=f"speaker={name}", module="sonos")
        elif failures < OFFLINE_THRESHOLD:
            log(f"Error from {name} (attempt {failures}): {e}")
        return None

# =====================================================================================
# [honest v2.78] SEVEN SMALL HONESTY FIXES (fix plan of 16 Dec 2026, Step 4).
# Each fix is marked H1..H7 where it lives and does not depend on the others
# (service_builds/build_v2780.py --skip and, from v2.79, build_v2790.py --skip leave fixes
# out; the start-up line names the ones that are in: "[honest v2.79] ready:" from v2.79,
# "[honest v2.78] ready:" in v2.78.0). This block holds the helpers; a
# helper whose fix was left out is simply never called. H2's helper sits above log().
#   H1  a replace that goes wrong says what the queue holds NOW (it said "queue untouched"
#       after the queue had been cleared)
#   H2  song, album and playlist names are kept out of the alarm-word test in log()
#   H3  a join that the speaker took but that is not visible in the group yet (a battery
#       speaker waking up) is looked at again for two minutes before it is called a
#       problem; a join whose answer was lost but which shows in the group is no problem
#   H4  plays found on disk at start are no longer described as left by a crash
#   H5  next / previous: no room named, or no such room, is not a success
#   H6  the daily volume reset remembers on disk that today's ran (a restart ran it again)
#   H7  a song keeps ONE record when a room leaves its group while the song plays on
# Everything here is ASCII. Lines logged here avoid the alarm words in _ERROR_KEYWORDS
# unless they describe a real problem.
_HONEST_MARKER = "[honest v2.78]"
_HONEST_FIXES = "H1 H2 H4 H5 H6 H7"
# v2.79: H3, H4 and H7 were written for v2.78 and went out in v2.78.0 as helpers that nothing
# called. v2.79.0 switches on the ones named in _HONEST_NEW_V279 (their call sites are added;
# the helpers are unchanged). Their log lines and comments KEEP the tag "[honest v2.78]" on
# purpose -- it is the text that was tested -- so in a log "[honest v2.78] H7 ..." is a v2.79
# line. Only the start-up line carries the v2.79 tag below: it is what tells a v2.79 log
# from a v2.78.0 one (Rule 24).
_HONEST_BOOT = "[honest v2.79]"
_HONEST_NEW_V279 = "H4 H7"

# ---- H1 ------------------------------------------------------------------------------
def _h1_after_failed_clear(coordinator, old_len, stage, label):
    """[honest v2.78 H1] A replace went wrong AFTER its clear_queue call was made.
    `stage`: "sent" = the clear call itself raised; "done" = the clear returned and the
    load that followed raised; "loaded" = the new music is in the queue and a later step
    (start playing, labels) raised. Since v2.62.3 a replace clears FIRST, so here the old
    queue is normally gone and the music has stopped -- the old message still said
    "queue untouched" (Vashon, 1 Dec 2026). This reads the speaker for what the queue
    holds NOW (Rule 27: say what IS), drops the old content's label when the old rows are
    gone (it would describe rows that no longer exist), and asks for a state push so the
    page's file and live channel agree with the speaker. Returns
    {"cleared": True|False|None, "after": int|None, "coordinator": str, "words": str}.
    Never raises."""
    out = {"cleared": None, "after": None, "coordinator": "?", "words": ""}
    try:
        out["coordinator"] = str(coordinator.player_name)
    except Exception:
        pass
    try:
        out["after"] = int(coordinator.queue_size)
    except Exception as e:
        log(f"{_HONEST_MARKER} H1{label}: the queue could not be read after the replace went wrong: {e}")
    n_old = old_len if isinstance(old_len, int) else None
    was = f"the old queue of {n_old} rows" if n_old is not None else "the old queue"
    after = out["after"]
    if stage == "loaded":
        out["cleared"] = True
        out["words"] = (f"{was} was cleared and the new music was loaded"
                        + (f" ({after} rows)" if after is not None else "")
                        + ", but a later step did not complete -- it may not be playing")
    elif stage == "done":
        out["cleared"] = True
        if after == 0:
            out["words"] = f"{was} was cleared and the new music did not load -- the queue is now empty"
        elif after is None:
            out["words"] = f"{was} was cleared and the new music did not load (the queue could not be read afterwards)"
        else:
            out["words"] = f"{was} was cleared and the new music did not load cleanly -- the queue now holds {after} rows"
    else:
        # the clear call itself raised: only the speaker knows whether it took
        if after is None:
            out["words"] = f"{was} may have been cleared -- the queue could not be read"
        elif n_old and after == n_old:
            out["cleared"] = False
            out["words"] = f"the clear did not go through -- the queue still holds its {after} rows"
        elif after == 0:
            out["cleared"] = True
            out["words"] = f"{was} was cleared and nothing was loaded -- the queue is now empty"
        else:
            out["words"] = f"the clear did not answer -- the queue now holds {after} rows (it held {n_old if n_old is not None else '?'})"
    if out["cleared"]:
        name = out["coordinator"]
        why = "replace did not complete after its clear"
        for _step, _fn in (("label", lambda: _clear_queue_provenance(name, why)),
                           ("sources", lambda: _reset_queue_sources(name, [], why)),
                           ("touch", lambda: _touch_queue(name, why)),
                           ("state push", schedule_state_push),
                           ("live message", lambda: publish_ui_event("status_update", {}))):
            try:
                _fn()
            except Exception as e:
                log(f"{_HONEST_MARKER} H1{label}: follow-up step '{_step}' did not complete (benign): {e}")
    log(f"{_HONEST_MARKER} H1{label}: {out['words']} (coordinator {out['coordinator']}, stage {stage})")
    return out

# ---- H3 ------------------------------------------------------------------------------
# WHY: reconcile() verifies a new group on cache-cleared reads for 5 s. A battery speaker
# that is waking up, or that has to leave another group first (Roam, Move), TAKES the
# join at once and shows up in the household's group list later (Vashon 22 Nov 2026:
# absent at 5 s, present in the next group list 110 s later; also 27 Sept, where the
# join's answer timed out and the speakers were grouped all the same). Before v2.78 both
# were written down as a speaker change that went wrong (a problem row, an alert line).
# NOW:
#   * ANSWER LOST, ROOM IN THE GROUP: a join call that raised but whose room IS in the
#     verified group is marked ok/late, exactly as v2.73.1 does for a lost delegation
#     answer. The group list is the truth, not the reply.
#   * STILL JOINING: when the ONLY thing missing after 5 s is one or more rooms whose own
#     join call was taken (or whose answer timed out), and nothing unexpected is in the
#     group, the result carries pending_join=[rooms] and ok=True, and nobody calls it a
#     problem yet. The poll (which reads every group anyway -- no extra speaker reads, no
#     timer, no thread) looks for the rooms on each pass for _H3_JOIN_GRACE_S:
#       seen in the group            -> one log line, one ordinary live message; done
#       someone else changed the group meanwhile -> dropped unsaid (nothing to judge)
#       still missing after the grace -> THEN it is reported (ring row, post_error, a
#                                        red message on the page)
#   * `converged` stays False for a pending join: this program has NOT seen the group
#     complete, and it does not say it has. So the + menu's verb (group_first) still
#     does NOT run while a room is joining (the v2.75 rule "the verb runs only if the
#     group formed"); its message now says the room is still joining and to tap again.
# A newer speaker change that names any room of a watched group replaces the watch
# (Rule 11: the newer command reports for itself).
_H3_JOIN_GRACE_S = 120.0
_h3_lock = threading.Lock()
_h3_watches = {}     # coordinator -> {"pending", "rooms", "cause", "cmd_ts", "t_asked"}

def _h3_reply_lost(op):
    """A join call whose reply timed out: the speaker may well have done it."""
    try:
        e = str(op.get("err") or "").lower()
        return op.get("ok") is False and ("timed out" in e or "timeout" in e)
    except Exception:
        return False

def _h3_review(res, ops, last, C, want_set, converged, cmd_ts):
    """[honest v2.78 H3] reconcile(), after its 5 s verify: (1) mark joins that raised
    but whose room is in the group as ok/late; (2) when the group is not complete, decide
    whether the shortfall is "taken, still joining" -- then set res["pending_join"], add
    a warning line and start the watch. Returns (late, pending): two lists of rooms, both
    empty when nothing here applies (then reconcile reports exactly as before v2.78).
    `last` = the last household read {coordinator: [members]}. Never raises."""
    late, pending = [], []
    try:
        seen = set((last or {}).get(C) or [])
        joins = {}
        for o in ops:
            if o.get("type") != "join" or o.get("target") != C:
                continue
            joins[o.get("room")] = o
            if o.get("ok") is False and o.get("room") in seen:
                o["err"] = f"{str(o.get('err'))[:80]} -- but the room is in the group (seen on the verify read)"
                o["ok"] = True
                o["late"] = True
                late.append(o.get("room"))
        if late:
            res["warnings"].append(f"join reply lost for {', '.join(late)} but the room(s) are in the group (seen on the verify read)")
            log(f"{_HONEST_MARKER} H3 join reply lost for {late} -- the group list shows them in {C}'s group; not a problem")
        if converged or not last or C not in last:
            return late, pending
        want = set(want_set)
        short = want - seen
        if not short or (seen - want):
            return late, pending                      # nothing missing, or a room that should not be there: as before
        for r in short:
            o = joins.get(r)
            if o is None or not (o.get("ok") is True or _h3_reply_lost(o)):
                return late, pending                  # a missing room that never took a join: as before
        for o in ops:
            if o.get("type") == "set_volume" or (o.get("type") == "join" and o.get("target") == C and o.get("room") in short):
                continue
            if not o.get("ok"):
                return late, pending                  # some other step went wrong: as before
        pending = sorted(short)
        for r in pending:
            joins[r]["h3_pending"] = True
        res["pending_join"] = list(pending)
        res["warnings"].append(f"still joining: {', '.join(pending)} took the join and {'is' if len(pending) == 1 else 'are'} "
                               f"not in the group yet; looked at again for {_H3_JOIN_GRACE_S:.0f}s")
        with _h3_lock:
            _h3_watches[C] = {"pending": list(pending), "rooms": set(want) | {C}, "cause": res.get("cause") or "?",
                              "cmd_ts": cmd_ts, "t_asked": time.time()}
        log(f"{_HONEST_MARKER} H3 {pending} took the join to {C} and {'is' if len(pending) == 1 else 'are'} not in its group after the verify "
            f"-- not called a problem yet; the poll looks again for {_H3_JOIN_GRACE_S:.0f}s (a battery speaker can take a while)")
        return late, pending
    except Exception as e:
        log(f"{_HONEST_MARKER} H3 review of the speaker change did not complete (reported as before v2.78): {e}")
        return late, []

def _h3_supersede(rooms):
    """reconcile() start: a new speaker change that names any room of a watched group
    replaces that watch. Never raises."""
    try:
        rs = set([rooms] if isinstance(rooms, str) else (rooms or []))
        with _h3_lock:
            gone = [c for c, w in _h3_watches.items() if rs & w["rooms"]]
            for c in gone:
                _h3_watches.pop(c, None)
        if gone:
            log(f"{_HONEST_MARKER} H3 slow-join watch on {gone} dropped: a newer speaker change names its rooms and reports for itself")
    except Exception as e:
        log(f"{_HONEST_MARKER} H3 could not drop an older watch (benign): {e}")

def _h3_poll_check(pass_t0):
    """Poll, once per pass, right after the pass has read every group: has a room that
    was still joining arrived? `pass_t0` = when this pass began reading the speakers; a
    watch started after that is left for the next pass (this pass's reads may be older
    than the speaker change). Reads nothing itself. Never raises."""
    try:
        with _h3_lock:
            if not _h3_watches:
                return
            items = [(c, w) for c, w in _h3_watches.items() if w["t_asked"] < pass_t0]
        if not items:
            return
        by_coord = {}
        for g in (_poll_snapshot.get("groups") or []):
            c = g.get("coordinator")
            if c:
                by_coord[c] = set(g.get("members") or []) | {c}
        now_t = time.time()
        if not by_coord:
            # This pass found no group at all (the speakers did not answer the scan): an empty
            # list says nothing about who has joined. Look again on the next pass. A watch is
            # not kept past three times the grace (Rule 11): it then ends unsaid, because a
            # house that cannot be read for six minutes is reported by other means.
            with _h3_lock:
                old = [c for c, w in _h3_watches.items() if now_t - w["t_asked"] > 3 * _H3_JOIN_GRACE_S]
                for c in old:
                    _h3_watches.pop(c, None)
            if old:
                log(f"{_HONEST_MARKER} H3 slow-join watch on {old} ended unsaid: no group list could be read for "
                    f"{3 * _H3_JOIN_GRACE_S:.0f}s, so nothing can be said about the join")
            return
        for C, w in items:
            grp = by_coord.get(C)
            waited = now_t - w["t_asked"]
            if grp is None:
                verdict = "moved"                   # C leads no group any more
            else:
                still = [r for r in w["pending"] if r not in grp]
                others = [r for r in w["rooms"] if r not in grp and r not in w["pending"]]
                if not still:
                    verdict = "joined"
                elif others:
                    verdict = "moved"               # a room that WAS in the group has gone: not ours to judge
                elif waited >= _H3_JOIN_GRACE_S:
                    verdict = "late"
                else:
                    continue
            with _h3_lock:
                if _h3_watches.get(C) is not w:
                    continue                        # replaced by a newer speaker change meanwhile
                _h3_watches.pop(C, None)
            if verdict == "joined":
                log(f"{_HONEST_MARKER} H3 slow join completed: {w['pending']} seen in {C}'s group {waited:.0f}s after being asked "
                    f"({w['cause']}) -- nothing to report")
                try:
                    publish_ui_event("status_update", {})
                    schedule_state_push()
                except Exception as e:
                    log(f"{_HONEST_MARKER} H3 live message not queued after the slow join (the next change sends one): {e}")
            elif verdict == "moved":
                log(f"{_HONEST_MARKER} H3 slow-join watch on {C} ended unsaid after {waited:.0f}s: the group was changed by someone else "
                    f"before {w['pending']} appeared ({w['cause']})")
            else:
                msg = (f"{', '.join(still)} took the join to {C} and {'is' if len(still) == 1 else 'are'} "
                       f"still not in its group {waited:.0f}s later ({w['cause']})")
                log(f"{_HONEST_MARKER} H3 slow join FAILED: {msg}")
                try:
                    record_command_result(action="reconcile", success=False, message=("slow join not completed: " + msg)[:600],
                                          cmd_ts=w["cmd_ts"], detail=w["cause"])
                except Exception as e:
                    log(f"{_HONEST_MARKER} H3 ring entry not written (benign): {e}")
                try:
                    post_error(f"reconcile {w['cause']}: {msg}", context=f"pending_join={still}", module="sonos")
                except Exception:
                    pass
                try:
                    publish_ui_event("command_error", {"cmd_action": "sync_rooms", "cmd_message": msg[:200],
                                                       "cmd_err_ts": w["cmd_ts"] or now_iso()})
                except Exception as e:
                    log(f"{_HONEST_MARKER} H3 live message not queued (benign): {e}")
    except Exception as e:
        log(f"{_HONEST_MARKER} H3 poll look did not complete (tried again on the next pass): {e}")

# ---- H5 ------------------------------------------------------------------------------
# _H5_ONE_SKIP_PER_GROUP: v2.77 sends ONE SKIP PER NAMED ROOM, so two named rooms of one
# group are sent two skips (pause / resume send one per group). That is LEFT AS IT IS here
# (False): changing how many skips a speaker gets is more than an honesty fix and has not
# been tried on a real group. build_v2780.py --h5-per-group sets it True (one skip per
# group); both settings are tested offline (tests/test_v2780_h1_h6.py, section H5).
_H5_ONE_SKIP_PER_GROUP = False
_H5_DECLINED_IS_FAILURE = False   # True = a speaker that declines a skip (UPnP 701 / 711) is a red message

def _h5_declined(e):
    """UPnP 701 "transition not available" / 711 "illegal seek target": the speaker had
    nothing to skip to (end of the queue, first song, a radio station, nothing loaded)."""
    try:
        if str(getattr(e, "error_code", "") or "") in ("701", "711"):
            return True
        return bool(re.search(r"UPnP Error (701|711)\b", str(e)))
    except Exception:
        return False

def _h5_skip(cmd, devices, which):
    """[honest v2.78 H5] `next` / `previous` for the rooms a command names. Returns
    (success, message, data). Before v2.78 these two verbs set success=True whatever
    happened: with no room named ("Next track: "), with a room that does not exist, and
    when the speaker raised (a bare `except: pass`). They also read only `rooms`, so the
    singular `room` every other verb accepts skipped nothing and still said ok.
    Now:
      * no room named, or none of the named rooms exists -> NOT a success, nothing sent;
      * `room` (singular) is accepted, as pause / resume / stop accept it (v2.45);
      * HOW MANY SKIPS IS NOT CHANGED: one per named room, as v2.77 (two named rooms of
        one group get two skips). _H5_ONE_SKIP_PER_GROUP = True sends one per group;
      * the speaker declining (UPnP 701 / 711) is "nothing skipped", said in the message.
        It stays a quiet ok like pausing an idle room (v2.48.1) unless
        _H5_DECLINED_IS_FAILURE -- the user sees nothing change either way;
      * any other exception (speaker not answering, another UPnP code) is NOT a success
        when no group was skipped, and is named in the message when some were."""
    rooms = cmd.get("rooms") or ([cmd.get("room")] if cmd.get("room") else [])
    if isinstance(rooms, str):
        rooms = [rooms]
    rooms = [r for r in rooms if isinstance(r, str) and r]
    word = "Next track" if which == "next" else "Previous track"
    if not rooms:
        # "No rooms specified" is the wording sync_rooms uses, and the one the page already
        # turns into plain words ("no speaker was named. Tap a speaker and try again.")
        return False, f"{which}: No rooms specified -- nothing skipped", None
    done, declined, failed, outcome = [], [], [], {}
    unknown = [r for r in rooms if devices.get(r) is None]
    for r in rooms:
        dev = devices.get(r)
        if dev is None:
            continue
        try:
            coord = dev.group.coordinator if dev.group and dev.group.coordinator else dev
            cname = coord.player_name
        except Exception as e:
            failed.append(f"{r}: {str(e)[:80]}")
            log(f"{which}: could not find the lead speaker for {r}: {e}")
            continue
        if _H5_ONE_SKIP_PER_GROUP and cname in outcome:   # same group as a room already handled: no second skip
            if outcome[cname] == "done":
                done.append(r)
            elif outcome[cname] == "declined":
                declined.append(r)
            continue
        try:
            if which == "next":
                coord.next()
            else:
                coord.previous()
            outcome[cname] = "done"
            done.append(r)
        except Exception as e:
            es = str(e)
            if _h5_declined(e):
                outcome[cname] = "declined"
                declined.append(r)
                log(f"{which}: {cname} had nothing to skip to (benign no-op): {es[:120]}")
            else:
                outcome[cname] = "failed"
                failed.append(f"{r}: {es[:80]}")
                log(f"{which}: {cname} did not take the skip: {es[:160]}")
    data = {"rooms_skipped": list(done), "rooms_declined": list(declined), "rooms_unknown": list(unknown),
            "groups": sorted(outcome.keys())}
    notes = []
    if declined:
        notes.append(f"nothing to skip to in {', '.join(declined)}")
    if failed:
        notes.append(f"not skipped: {'; '.join(failed)}")
    if unknown:
        notes.append(f"no such room: {', '.join(unknown)}")
    if done:
        return True, f"{word}: {', '.join(done)}" + (f" ({'; '.join(notes)})" if notes else ""), data
    if declined and not failed and not _H5_DECLINED_IS_FAILURE:
        return True, (f"{which}: nothing skipped -- {', '.join(declined)} had nothing to skip to "
                      f"(end of the queue, a radio station, or nothing loaded) (benign no-op)"
                      + (f" (no such room: {', '.join(unknown)})" if unknown else "")), data
    if not outcome and not failed:
        return False, f"{which}: no rooms matched (requested {rooms}, known: {sorted(devices.keys())})", data
    return False, f"{which}: nothing skipped ({'; '.join(notes)})", data

# ---- H6 ------------------------------------------------------------------------------
def _h6_path():
    return INSTALL_DIR / "vol_reset_done.json"

def _h6_load_done_date(today):
    """[honest v2.78 H6] First look after a start: did today's volume reset already run
    before this start? Returns `today` when the file on disk says so, else "" (run as
    usual; "" and not None so the file is read once per start, not once per poll). A
    missing, unreadable or odd file means "not run": the reset then runs exactly as it
    did before v2.78. The guard releases by itself (Rule 11): it holds one Seattle date
    and only an exact match with today's date stops a run. Never raises."""
    try:
        p = _h6_path()
        if not p.exists():
            log(f"{_HONEST_MARKER} H6 no volume-reset record on disk yet -- today's reset ({today}) runs as usual")
            return ""
        d = json.loads(p.read_text(encoding="utf-8"))
        done = str((d or {}).get("done_date") or "")
        if done == today:
            log(f"{_HONEST_MARKER} H6 today's volume reset ({today}) already ran at {d.get('at')} before this start -- not run again")
            return today
        log(f"{_HONEST_MARKER} H6 last volume reset on record is {done or 'none'} -- today's ({today}) runs as usual")
        return ""
    except Exception as e:
        log(f"{_HONEST_MARKER} H6 volume-reset record not readable ({e}) -- today's reset runs as it did before v2.78")
        return ""

def _h6_save_done_date(today):
    """[honest v2.78 H6] Remember on disk that today's sweep completed (written to a
    side file, then renamed over the old one). Never raises: if this write does not land,
    a restart later today runs the sweep again, exactly as before v2.78."""
    try:
        p = _h6_path()
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps({"done_date": today, "at": now_iso(), "version": SERVICE_VERSION}), encoding="utf-8")
        os.replace(str(tmp), str(p))
    except Exception as e:
        log(f"{_HONEST_MARKER} H6 volume-reset record not written ({e}) -- a restart later today would run the reset again")

# ---- H7 ------------------------------------------------------------------------------
# WHAT WAS WRONG: the poller keeps one record per ROOM (room_state) and wrote it the
# moment that room stopped hearing the song. When a room LEFT its group in the middle of
# a song while the rest played on, its piece (start .. leave) was buffered at once and
# the rest's full record later. Both carry the same song and the same start time, and
# the records' store keeps ONE row for that pair -- the first to arrive, the SHORT one
# (Vashon 24 Sept 2026: a 15 s piece kept, the 324 s listen dropped; Cap Hill 18 Oct:
# 263 s kept of a 371 s listen). So one regroup made the song's record end early.
# NOW: ONLY THIS CASE CHANGES. When a room's record ends at least _H7_MIN_PART_S after
# the song began, AND a room outside its group still holds that same song with that same
# start time, no piece is written. The room is remembered with the time it left and is
# added to the song's ONE record when the song really ends: full duration, the room that
# closes the record first, then the rooms that left, and
# "room_spans": {room: {"left_at": ...}} so what each room really heard stays on file
# (the records' store keeps the whole item, so the note is kept without any change there).
# HOW, AND WHY SO CAREFULLY: in a pass where no room outside the ending room's group
# holds the same song and start (every solo room, every ordinary song change of a whole
# group) _h7_end makes EXACTLY the v2.77 call at the v2.77 moment -- same order, same
# exception path. Only when such a room exists is the ended record NOTED instead, and
# decided at the END of the pass (_h7_settle), when every room has been read: either the
# song plays on elsewhere (remember the room, write nothing yet) or it does not (write
# it, as before). Once one record of a pass is noted, the later ones of that pass are
# noted too, so the order of the writes never changes.
# NOTHING IS HELD WITHOUT A LIVE RECORD TO CARRY IT: a remembered room whose song is no
# longer held by any room is written at once as the piece v2.77 would have written
# (_h7_sweep, every pass). The update path closes everything before it restarts.
# NOT changed: a room that JOINS mid-song still starts a record of its own at the join;
# a pause still ends a record; a room that left less than _H7_MIN_PART_S into the song
# is not counted (post_history's floor, as before). PARTLY COVERED: a song started by
# play_next in a group of several rooms -- that verb starts the lead room's record a few
# seconds before the poll starts the others', so the lead room's start time differs from
# theirs. A room leaving such a song is added to the record of the rooms that share ITS
# start time; when no room does, its piece is written as before.
# IF THE PROGRAM STOPS BEFORE THE SONG ENDS: the remembered rooms are also kept in a small
# file (h7_left_rooms.json, rewritten whenever the list changes, removed when it is
# empty). After any stop that is not an update (killed, power cut, a restart command)
# the next start finds the file and writes each room's piece exactly as v2.77 would have
# written it when the room left (_h7_recover) -- so no stop can cost a play that v2.77
# would have kept.
# IF A RECORD CANNOT BE WRITTEN (post_history raised): nothing is dropped on the first
# refusal. A record that ended is kept in memory and tried again at the top of the next
# pass (_h7_requeue); a remembered room's piece goes back with the others (_h7_put_back);
# each at most _H7_MAX_TRIES times (Rule 11), then it is given up with a loud
# "[history] WARNING ... FAILED" line. (v2.77 tried again on every pass without end,
# because the room's state had not moved on; where the state HAS moved on, the record
# itself is what is kept.) At start, a list holding rows that cannot be written is set
# aside whole as h7_left_rooms.<time>.bad.json and never read again by the program.
# _H7_ENABLED = False gives the v2.77 records back.
_H7_ENABLED = True
_H7_MIN_PART_S = 15
_H7_MAX_TRIES = 3
_h7_lock = threading.Lock()
_h7_save_lock = threading.Lock() # one writer of h7_left_rooms.json at a time (the poll and a command can both change the list)
_h7_ended = []                   # [(room, record, ended_at, tries)] noted by the poll, settled at the end of the pass
_h7_carried = {}                 # (track_key, start ISO) -> {room: {"prev": record, "left_at": datetime, "tries": int}}
_h7_closing = False              # True once the update path has begun closing records: nothing is noted or remembered any more

def _h7_iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

def _h7_pid(st):
    """One play = the song and the second it began: the same pair post_history uses to
    put grouped rooms on one buffered record (its fingerprint + started_at string)."""
    return (st.get("track_key"), _h7_iso(st["started_at"]))

def _h7_holds(st, pid):
    try:
        return bool(st and st.get("track_key") and st.get("started_at") and _h7_pid(st) == pid)
    except Exception:
        return False

def _h7_file():
    return INSTALL_DIR / "h7_left_rooms.json"

def _h7_save():
    """Keep the remembered rooms on disk as well as in memory (see IF THE PROGRAM STOPS
    above). Called after every change to the list; an empty list removes the file. The
    list is read and written as ONE step under _h7_save_lock, so when the poll and a
    command both change it, an older list can never land on top of a newer one.
    Never raises: if the file cannot be written the list is still in memory, and only a
    sudden stop before the song ends would then drop that room's piece."""
    try:
        with _h7_save_lock:
            rows = []
            with _h7_lock:
                for _pid, ent in _h7_carried.items():
                    for room, v in ent.items():
                        p = v["prev"]
                        row = {"room": room, "track_info": p["track_info"],
                               "started_at": p["started_at"].isoformat(), "left_at": v["left_at"].isoformat()}
                        if "prov_at_start" in p:
                            row["prov_at_start"] = p.get("prov_at_start")
                        rows.append(row)
            path = _h7_file()
            if rows:
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_text(json.dumps(rows, default=str), encoding="utf-8")
                os.replace(str(tmp), str(path))
            else:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
    except Exception as e:
        log(f"{_HONEST_MARKER} H7 the list of rooms that left could not be kept on disk ({e}) -- it is still in memory; "
            f"only a sudden stop before the song ends would drop it")

def _h7_set_aside(path, why):
    """Start-up: move a list that cannot be used out of the way, whole, under a name the
    program never reads (Rule 11: it must not be tried again at every start). A rename,
    not a new write, so it works on a full disk too. Returns True when the list is out
    of the way. Never raises."""
    try:
        dst = path.with_name("h7_left_rooms." + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + ".bad.json")
        os.replace(str(path), str(dst))
        log(f"[history] WARNING: {_HONEST_MARKER} H7 the list of rooms that left is set aside as {dst.name} ({why}); "
            f"the program does not read it again")
        return True
    except Exception as e:
        log(f"[history] WARNING: {_HONEST_MARKER} H7 FAILED to set the list of rooms that left aside ({e}; {why}) -- "
            f"it is read again at the next start; a piece written twice is kept once by the records' store")
        return False

def _h7_recover():
    """Start-up, once, AFTER the unsent plays on disk have been taken back into the buffer
    (post_history rewrites pending_history.json from the buffer: called before that, it
    would overwrite the plays waiting there). Rooms that had left a song which was still
    playing when the program last stopped (not through an update) each get the piece
    v2.77 would have written when they left. The list is removed only when every row was
    written; otherwise it is set aside whole (_h7_set_aside) for a person to read.
    Never raises."""
    try:
        path = _h7_file()
        if not path.exists():
            return
    except Exception as e:
        log(f"{_HONEST_MARKER} H7 could not look for the list of rooms that left at start ({e}) -- nothing written from it")
        return
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rows, list):
            raise ValueError("not a list")
    except Exception as e:
        log(f"[history] WARNING: {_HONEST_MARKER} H7 the list of rooms that left could not be read at start ({e}) -- nothing written from it")
        _h7_set_aside(path, "not readable")
        return
    n, bad = 0, 0
    for row in rows:
        try:
            prev = {"track_info": row["track_info"], "started_at": datetime.fromisoformat(row["started_at"])}
            if "prov_at_start" in row:
                prev["prov_at_start"] = row.get("prov_at_start")
            _h7_plain_post(prev, row["room"], datetime.fromisoformat(row["left_at"]))
            n += 1
        except Exception as e:
            bad += 1
            log(f"[history] WARNING: {_HONEST_MARKER} H7 FAILED to write a remembered piece at start ({e}): {str(row)[:160]}")
    if bad:
        _h7_set_aside(path, f"{bad} of {len(rows)} row(s) could not be written")
    else:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except Exception as e:
            log(f"[history] WARNING: {_HONEST_MARKER} H7 FAILED to remove the list of rooms that left after writing it ({e}) -- "
                f"it is read again at the next start; a piece written twice is kept once by the records' store")
    log(f"{_HONEST_MARKER} H7 start: {n} of {len(rows)} room piece(s) written for rooms that had left a song "
        f"which was still playing when the previous run stopped")

def _h7_plain_post(prev, room, ended_at):
    """The v2.77 call, word for word."""
    post_history(prev["track_info"], room, prev["started_at"], ended_at,
                 prov_snapshot=prev.get("prov_at_start", _PROV_UNSET))

def _h7_end(room, prev, ended_at, same_group=None):
    """Poll: `room`'s record `prev` has just ended. `same_group` = the rooms of the group
    being read right now (they all share this outcome, so none of them can be the room
    that plays on). Three ways out:
      * nothing can be playing this song on elsewhere, and no room left it earlier
        -> the v2.77 call, here and now (and it raises as v2.77's did: the poll's own
        handler logs it, the room's state has not moved on, the next pass tries again);
      * rooms left this song earlier -> _h7_post writes the ONE record, here and now
        (raises to the poll in the same way if it cannot be written at all);
      * a room outside this group still holds the same song and start (or an earlier
        record of this pass already waits) -> NOTED; _h7_settle decides at the end of the
        pass, when every room has been read.
    With _H7_ENABLED False, or once the update path is closing, this is v2.77 exactly."""
    if not _H7_ENABLED or _h7_closing:
        _h7_plain_post(prev, room, ended_at)
        return
    wait, carried = False, False
    try:
        pid = _h7_pid(prev)
        wait = bool(_h7_ended)
        if not wait:
            grp = set(same_group or ())
            grp.add(room)
            for r, st in list(room_state.items()):
                if r not in grp and _h7_holds(st, pid):
                    wait = True
                    break
        if not wait:
            with _h7_lock:
                carried = pid in _h7_carried
    except Exception as e:
        log(f"{_HONEST_MARKER} H7 could not look at the other rooms for {room} ({e}) -- writing its record now, as before v2.78")
        wait, carried = False, False
    if wait:
        with _h7_lock:
            _h7_ended.append((room, prev, ended_at, 0))
        return
    if carried:
        _h7_post(prev, room, ended_at)
        return
    _h7_plain_post(prev, room, ended_at)

def _h7_put_back(pid, room, v, why):
    """A remembered room's piece could not be written: keep it for another try, at most
    _H7_MAX_TRIES times (Rule 11), then give it up with a loud line."""
    try:
        v["tries"] = int(v.get("tries") or 0) + 1
        if v["tries"] >= _H7_MAX_TRIES:
            log(f"[history] WARNING: {_HONEST_MARKER} H7 FAILED {v['tries']} times to buffer the piece for {room} "
                f"(song started {pid[1]}, left {_h7_iso(v['left_at'])}): given up -- {why}")
            return
        with _h7_lock:
            _h7_carried.setdefault(pid, {})[room] = v
        log(f"[history] WARNING: {_HONEST_MARKER} H7 FAILED to buffer the piece for {room} (try {v['tries']} of {_H7_MAX_TRIES}, kept): {why}")
    except Exception as e:
        log(f"[history] WARNING: {_HONEST_MARKER} H7 FAILED to keep the piece for {room} for another try: {e}")

def _h7_requeue(room, prev, ended_at, tries, why, last_chance=False):
    """A record that ENDED (its room's state has already moved on) could not be written:
    keep it for the top of the next pass, at most _H7_MAX_TRIES times (Rule 11), then
    give it up with a loud line. `last_chance` = the program is about to restart, there
    is no next pass. Never raises."""
    try:
        tries = int(tries or 0) + 1
        if last_chance or tries >= _H7_MAX_TRIES:
            log(f"[history] WARNING: {_HONEST_MARKER} H7 FAILED {tries} time(s) to buffer the play that ended on {room} "
                f"(started {_h7_iso(prev['started_at'])}): given up -- {why}")
            return
        with _h7_lock:
            _h7_ended.append((room, prev, ended_at, tries))
        log(f"[history] WARNING: {_HONEST_MARKER} H7 FAILED to buffer the play that ended on {room} "
            f"(try {tries} of {_H7_MAX_TRIES}, kept for the next pass): {why}")
    except Exception as e:
        log(f"[history] WARNING: {_HONEST_MARKER} H7 FAILED to keep the play that ended on {room} for another try: {e}")

def _h7_post(prev, room, ended_at):
    """Hand ONE finished record to post_history, together with the rooms that left the
    song earlier. Used by the poll and by the two places outside it that close a record
    (the update path, play_next). When no room left earlier this is the v2.77 call and
    nothing else. If the ONE record cannot be written, each room's own piece is written
    instead (what v2.77 wrote; a piece that cannot be written either goes back to the
    remembered list, _h7_put_back), and this room's own record last -- which raises to
    the caller if it cannot be written either, exactly as the v2.77 call did there."""
    ent, pid = None, None
    try:
        if _H7_ENABLED and (ended_at - prev["started_at"]).total_seconds() >= _H7_MIN_PART_S:
            pid = _h7_pid(prev)
            with _h7_lock:
                ent = _h7_carried.pop(pid, None)
    except Exception as e:
        log(f"{_HONEST_MARKER} H7 could not look up the rooms that left earlier for {room} ({e}) -- writing the plain record")
        ent = None
    if not ent:
        _h7_plain_post(prev, room, ended_at)
        return
    spans = {r: {"left_at": _h7_iso(v["left_at"])} for r, v in ent.items() if r != room}
    try:
        if spans:
            post_history(prev["track_info"], room, prev["started_at"], ended_at,
                         prov_snapshot=prev.get("prov_at_start", _PROV_UNSET), spans=spans)
            log(f"{_HONEST_MARKER} H7 {room}: record closed together with {len(spans)} room(s) that left earlier: {', '.join(sorted(spans))}")
        else:
            _h7_plain_post(prev, room, ended_at)
        _h7_save()   # AFTER the play is buffered: a stop in between writes the piece twice (harmless), never zero times
        return
    except Exception as e:
        log(f"[history] WARNING: {_HONEST_MARKER} H7 FAILED to buffer the one record that ended on {room} ({e}) -- "
            f"writing each room's own piece instead, as v2.77 did")
    for r, v in sorted(ent.items(), key=lambda kv: kv[1]["left_at"]):
        if r == room:
            continue
        try:
            _h7_plain_post(v["prev"], r, v["left_at"])
        except Exception as e2:
            _h7_put_back(pid, r, v, str(e2)[:120])
    _h7_save()
    _h7_plain_post(prev, room, ended_at)

def _h7_flush_noted(why, last_chance=False):
    """Write every record that is noted and not yet settled, in order, each as the plain
    v2.77 record (together with any rooms already remembered for it). Used at the top of
    a pass (the previous pass was cut short before its own settle, or a record could not
    be written then: v2.77 would have written these during that pass) and by the update
    path (`last_chance`). A record that cannot be written is kept for the next pass
    (_h7_requeue). Never raises."""
    try:
        with _h7_lock:
            batch = list(_h7_ended)
            del _h7_ended[:]
    except Exception as e:
        log(f"{_HONEST_MARKER} H7 could not read the list of ended records ({e}) -- tried again on the next pass")
        return
    if batch:
        log(f"{_HONEST_MARKER} H7 {len(batch)} ended record(s) written plainly ({why})")
    for room, prev, ended_at, tries in batch:
        try:
            _h7_post(prev, room, ended_at)
        except Exception as e:
            _h7_requeue(room, prev, ended_at, tries, str(e)[:120], last_chance=last_chance)

def _h7_settle():
    """Poll, once every group has been read in this pass: for each record NOTED by
    _h7_end, either the song plays on elsewhere with the same start (remember the room,
    write nothing yet) or it is over (write it, as before). A record that cannot be
    written is kept for the top of the next pass (_h7_requeue). Then _h7_sweep. Never
    raises."""
    try:
        with _h7_lock:
            batch = list(_h7_ended)
            del _h7_ended[:]
    except Exception as e:
        log(f"{_HONEST_MARKER} H7 could not read the list of ended records ({e}) -- tried again on the next pass")
        return
    for room, prev, ended_at, tries in batch:
        keeper = None
        try:
            secs = int((ended_at - prev["started_at"]).total_seconds())
            if _H7_ENABLED and not _h7_closing and secs >= _H7_MIN_PART_S:
                pid = _h7_pid(prev)
                for r, st in list(room_state.items()):
                    if r != room and _h7_holds(st, pid):
                        keeper = r
                        break
            if keeper is not None:
                with _h7_lock:
                    _h7_carried.setdefault(pid, {})[room] = {"prev": prev, "left_at": ended_at, "tries": 0}
                _h7_save()
                log(f"{_HONEST_MARKER} H7 {room} left after {secs}s of a song that plays on in {keeper}: "
                    f"no separate piece written; {room} is added to the song's record when the song ends")
                continue
        except Exception as e:
            log(f"[history] WARNING: {_HONEST_MARKER} H7 settle step FAILED for {room} ({e}) -- writing its record now, as before v2.78")
        try:
            _h7_post(prev, room, ended_at)
        except Exception as e:
            _h7_requeue(room, prev, ended_at, tries, str(e)[:120])
    _h7_sweep()

def _h7_sweep(everything=False):
    """Write, as the piece v2.77 would have written, every remembered room whose song is
    no longer held by any room (`everything` = all of them: the program is about to
    restart). This is the guard's release (Rule 11): nothing waits on a record that no
    longer exists. Never raises."""
    try:
        with _h7_lock:
            if not _h7_carried:
                return
            loose = []
            for pid in list(_h7_carried):
                if everything or not any(_h7_holds(st, pid) for st in list(room_state.values())):
                    loose.append((pid, _h7_carried.pop(pid)))
        for pid, ent in loose:
            for room, v in sorted(ent.items()):
                # (the song is not named here: a title must never reach the alarm-word test, see H2)
                log(f"{_HONEST_MARKER} H7 {room}: the song it left (started {pid[1]}) is no longer held by any room -- "
                    f"writing {room}'s own piece now, as v2.77 would have when it left")
                try:
                    _h7_plain_post(v["prev"], room, v["left_at"])
                except Exception as e:
                    if everything:
                        log(f"[history] WARNING: {_HONEST_MARKER} H7 FAILED to buffer the piece for {room} before the restart: {e}")
                    else:
                        _h7_put_back(pid, room, v, str(e)[:120])
        if loose:
            _h7_save()   # after the pieces are buffered (see _h7_post)
    except Exception as e:
        log(f"{_HONEST_MARKER} H7 sweep did not complete ({e}) -- tried again on the next pass")

def _h7_close_all(now):
    """Update path, just before the restart: from here on nothing is noted or remembered
    (_h7_closing), what is noted is written (no next pass: a record that cannot be
    written now is given up loudly), and the caller then closes every live record with
    _h7_post and calls _h7_sweep(everything=True)."""
    global _h7_closing
    _h7_closing = True
    _h7_flush_noted("the program is about to restart for an update", last_chance=True)

def _h7_merge_spans(item, room, spans):
    """post_history: add the rooms that left earlier to a buffered play and note when
    each left. Returns True when a room was added. Never raises (the play itself is
    already safe in `item`)."""
    added = False
    try:
        if not spans:
            return False
        for r in sorted(spans):
            sp = spans[r] or {}
            if r != room and sp.get("left_at") and r not in item["rooms"]:
                item["rooms"].append(r)
                added = True
        rs = item.setdefault("room_spans", {})
        for r, sp in spans.items():
            if sp and r != room:
                rs[r] = {k: v for k, v in sp.items() if v}
        if not rs:
            item.pop("room_spans", None)
    except Exception as e:
        log(f"{_HONEST_MARKER} H7 room notes not added to a play (the play itself is kept): {e}")
    return added
# ---- end of the [honest v2.78] helper block ------------------------------------------

# --- SONOS: POST HISTORY (buffered) -----------------------------------------
def post_history(track, room, started_at, ended_at, prov_snapshot=_PROV_UNSET, spans=None):
    # [honest v2.78 H7] `spans` = {room: {"left_at": ISO}}: rooms that left this song while it
    # played on (see the H7 block). They are added to this ONE record. None = exactly as before.
    global last_sonos_activity_ts, last_track_added_ts
    duration_played = int((ended_at - started_at).total_seconds())
    if duration_played < 15: return
    last_sonos_activity_ts = time.time()
    # v2.63 (Rule 27): resolve queue provenance ONCE from the snapshot taken when
    # this track STARTED (room_state prov_at_start), not from the live pointer at
    # retire time. A mid-track replace updates the live pointer BEFORE the dying
    # track retires -- reading live here stamped the dying row with the INCOMING
    # container ("Cheek To Cheek" credited to Garage Burn, 2026-08-15). Callers
    # without a snapshot (_PROV_UNSET) fall back to the live pointer, protected
    # by the guard's v2.63 temporal gate.
    _pg_coord = track.get("coordinator") or room
    if prov_snapshot is _PROV_UNSET:
        _prov_resolved = _get_queue_provenance(_pg_coord)
    elif prov_snapshot and prov_snapshot.get("uri"):
        _prov_resolved = prov_snapshot
    else:
        _prov_resolved = None  # track started with NO provenance -> honest blank
    _started_epoch = started_at.timestamp()
    # v2.50: state-ring retire moved BELOW the coalesce check — grouped rooms now
    # produce ONE ring entry whose rooms string grows as rooms coalesce, instead
    # of N duplicate entries (one per room) as in <=2.49.
    uri_or_title = track["uri"] or f"{track['title']}|{track['artist']}"
    fp           = hashlib.md5(uri_or_title.encode()).hexdigest()[:12]
    bucket       = int(started_at.timestamp() // 60)
    started_str  = started_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    ended_epoch  = ended_at.timestamp()
    # v2.50 room factoring (format 2): grouped rooms retire in the SAME event-loop
    # pass with an IDENTICAL started_at/ended_at (single `now` per pass), so instead
    # of buffering one near-identical ~700B item per room, coalesce them into one
    # item carrying a rooms LIST. Match = same content fingerprint + exact
    # started_at + ended_at within 5s. A room leaving the group mid-track retires
    # in a LATER pass (different ended_at) and correctly stays a separate item.
    # The server ingest already merges by content identity, so this is a pure
    # wire-format optimization — DB rows are unchanged (T1 golden parity proven).
    _matched_rooms = None
    with pending_buffer_lock:
        for _it in pending_buffer:
            if (_it.get("_fp") == fp and _it.get("started_at") == started_str
                    and abs(_it.get("_ended_epoch", 0) - ended_epoch) <= 5):
                if room not in _it["rooms"]:
                    _it["rooms"].append(room)
                if spans:
                    _h7_merge_spans(_it, room, spans)   # [honest v2.78 H7]
                _matched_rooms = list(_it["rooms"])
                _buf_n = len(pending_buffer)
                try:
                    PENDING_PATH.write_text(json.dumps(list(pending_buffer)), encoding="utf-8")
                    _persist_note = ""
                except Exception as _pe:
                    _persist_note = f" (persist FAILED: {_pe})"
                break
    if _matched_rooms is not None:
        # Keep the state ring in step: grow the existing entry's rooms string
        # instead of inserting a duplicate entry (one ring entry per play).
        _update_state_ring_rooms(track, started_str, _matched_rooms)
        log(f'+ Coalesced: "{track["title"]}" - {track["artist"]} | +{room} '
            f'(rooms: {len(_matched_rooms)}) [buffer: {_buf_n}]{_persist_note}')
        return
    # New play — one ring entry, rooms list grows via coalesce above
    _retire_to_state_ring(track, [room], started_at,
                          prov_resolved=_prov_resolved, started_epoch=_started_epoch)
    # No coalesce match — build a fresh format-2 item (rooms list; dedup key has
    # NO room segment — the server DB key is content-based and room-agnostic).
    dedup_key    = f"sonos_{house}_{fp}_{bucket}"
    item = {
        "type": "sonos_history", "house": house,
        "rooms": [room],          # format 2: list of rooms that played this together
        "room": room,             # legacy alias (= rooms[0]) for transition safety
        "title": track["title"], "artist": track["artist"], "album": track["album"],
        "uri": track["uri"], "service": track["service"],
        "started_at":  started_str,
        "ended_at":    ended_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "duration_played_seconds": duration_played,
        "track_duration_seconds":  track.get("duration_seconds", 0),
        "dedup_key": dedup_key,
        "didl_parent_id": track.get("didl_parent_id", ""),
        "didl_album_art_uri": track.get("didl_album_art_uri", ""),
        "didl_raw": track.get("didl_raw", ""),  # v2.54 rider: raw DIDL for metadata archaeology

        "_fp": fp,                # coalesce match key (internal; server ignores)
        "_ended_epoch": ended_epoch,  # coalesce tolerance check (internal)
    }
    # v2.59 C3: suppression archaeology rides the buffer row into raw_metadata
    # (one SQL query audits the first week of v2.59 — no shadow-mode release).
    for _sk in ("suppressed_container_name", "suppressed_container_uri",
                "suppressed_container_type", "context_suppressed_reason"):
        if track.get(_sk):
            item[_sk] = track[_sk]
    # Add container context (playlist/album/station) if available
    # (v2.59: track["container"] arrives pre-sanitized by sanitize_container)
    container = track.get("container")
    if container:
        item["container_uri"] = container.get("container_uri", "")
        item["container_name"] = container.get("container_name", "")
        item["container_type"] = container.get("container_type", "")
        if container.get("spotify_context"):
            item["spotify_context"] = container["spotify_context"]
    # v2.55: QUEUE PROVENANCE OVERLAY — if Sonos gave us no real container
    # (queue playback reports x-rincon-queue / nothing), stamp the remembered
    # load context so sessions can be named after the playlist/album. A real
    # EnqueuedTransportURI from Sonos always WINS over the overlay.
    # v2.59 Q6 (signed off): an injected one-off (play_next single track) gets
    # NO container and must NOT inherit the surrounding queue's provenance —
    # stamping the playlist on a one-off is the small lie v2.55 accepted and
    # C3 stops telling. context_source='inserted_track' blocks the overlay.
    if track.get("context_source") == "inserted_track":
        item["context_source"] = "inserted_track"
    _cur_container = item.get("container_uri", "")
    if (((not _cur_container) or _cur_container.startswith("x-rincon-queue"))
            and item.get("context_source") != "inserted_track"):
        # v2.63: _prov_resolved computed at function top (snapshot-at-start wins
        # over live pointer; see comment there). Guard gets the track's start
        # epoch so a younger pointer is never judged by -- or stamped onto --
        # an older track.
        _prov = _prov_resolved
        if _prov is None and prov_snapshot is not _PROV_UNSET:
            log(f"[overlay-guard] {_pg_coord}: no provenance at track start -- honest blank (v2.63)")
        # v2.59.2: validate the pointer against the observed track BEFORE
        # stamping (overlay guard). Stale album-typed pointer -> honest
        # no-context + archaeology fields, pointer self-heals (cleared).
        # v2.70: the guard also sees the track's SERVICE (spotify: pointer on a
        # non-Spotify track = stale) and returns "service_mismatch" for that verdict.
        _guard = (_overlay_prov_guard(_prov, track.get("album", ""), _pg_coord,
                                      track_started_epoch=_started_epoch,
                                      track_service=track.get("service", ""))
                  if (_prov and _prov.get("uri")) else False)
        if _guard:
            item["suppressed_container_name"] = _prov.get("name", "")
            item["suppressed_container_uri"]  = _prov.get("uri", "")
            item["suppressed_container_type"] = _prov.get("type", "")
            item["context_suppressed_reason"] = ("overlay_service_mismatch" if _guard == "service_mismatch"
                                                 else "overlay_album_mismatch")
        elif _prov and _prov.get("uri"):
            item["container_uri"]  = _prov["uri"]
            item["container_name"] = _prov["name"]
            item["container_type"] = _prov["type"]
            item["context_source"] = "queue_provenance"  # honesty marker for archaeology
            if _prov["uri"].startswith("spotify:"):
                item["spotify_context"] = _prov["uri"]
    if spans and _h7_merge_spans(item, room, spans):
        # [honest v2.78 H7] the rooms that left earlier are on this record: keep the state ring's row in step
        _update_state_ring_rooms(track, started_str, list(item["rooms"]))
    item["_buffered_at"] = time.time()  # for max-age relay flush
    _persist_err = None
    with pending_buffer_lock:
        pending_buffer.append(item)
        last_track_added_ts = time.time()
        count = len(pending_buffer)
        # v2.48: persist buffer on EVERY add (crash safety between flushes).
        # Previously items only hit disk at flush time -- a crash mid-session
        # lost everything buffered since the last flush.
        try:
            PENDING_PATH.write_text(json.dumps(list(pending_buffer)), encoding="utf-8")
        except Exception as _pe:
            _persist_err = str(_pe)
    if _persist_err:
        log(f"[buffer] WARNING: persist-on-add failed: {_persist_err}")
    log(f'+ Buffered: "{track["title"]}" - {track["artist"]} | {room} ({duration_played}s) [buffer: {count}]')
    if count >= BATCH_SIZE:
        flush_buffer(reason="count")

# --- PLAY MODE: HOUSE RULE (v2.48.5) ------------------------------------------
def _enforce_repeat_default(dev, cmd, room_label=""):
    """House rule (Andrew, 2026-07-15): REPEAT OFF unless explicitly requested.
    Called after every play-starting command so leftover REPEAT_ALL/REPEAT_ONE
    from a previous session never silently loops the new playback.
    - Preserves the speaker's current shuffle state unless cmd specifies 'shuffle'.
    - Honors cmd['repeat'] (bool) if the sender explicitly wants repeat.
    - Never raises: play succeeded already; a mode error must not fail the command."""
    try:
        repeat  = bool(cmd.get("repeat", False))
        cur     = dev.play_mode
        shuffle = cmd.get("shuffle")
        if shuffle is None:  # not specified -> preserve current shuffle state
            shuffle = cur in ("SHUFFLE", "SHUFFLE_NOREPEAT", "SHUFFLE_REPEAT_ONE")
        if shuffle and repeat:   new_mode = "SHUFFLE"            # shuffle + repeat all
        elif shuffle:            new_mode = "SHUFFLE_NOREPEAT"
        elif repeat:             new_mode = "REPEAT_ALL"
        else:                    new_mode = "NORMAL"
        if new_mode != cur:
            dev.play_mode = new_mode
            log(f"[play-mode] {room_label or dev.player_name}: {cur} -> {new_mode} (house rule: repeat off unless requested)")
    except Exception as e:
        log(f"[play-mode] enforce failed ({room_label}): {e}")

# --- SONOS: MULTI-MACHINE TARGETING -----------------------------------------
def is_my_command(cmd):
    """
    Determines if this machine should execute a Sonos command.

    Rules:
    - If cmd has 'target_client_id': only execute if it matches our client_id
      or computer name (agent always sets this when targeting a specific machine).
    - If no 'target_client_id': only execute if we're the designated commander
      (sonos_commander=True in config). This prevents multiple machines from
      all executing the same unaddressed broadcast command.
    """
    target = cmd.get("target_client_id", "")
    if target:
        mine = target.lower() in (client_id.lower(), computer.lower())
        if not mine:
            log(f"[SKIP] Skipping (targeted to {target}, we are {client_id})")
        return mine
    else:
        if not sonos_commander:
            log(f"[SKIP] Skipping unaddressed command (not commander): {cmd.get('action')}")
        return sonos_commander

# --- SONOS: COMMAND DEDUP ---------------------------------------------------
# TTL-based: hashes expire after CMD_DEDUP_TTL_SECONDS (60s).
# This covers ntfy's since=5m replay window without permanently blocking
# legitimate repeated commands (next/next, update_check, etc.).
def _cmd_hash(cmd):
    return hashlib.md5(json.dumps(cmd, sort_keys=True).encode()).hexdigest()

def _mark_executed(cmd):
    now = time.time()
    executed_cmd_hashes[_cmd_hash(cmd)] = now
    # Prune expired entries periodically
    if len(executed_cmd_hashes) > 50:
        cutoff = now - CMD_DEDUP_TTL_SECONDS
        expired = [h for h, ts in executed_cmd_hashes.items() if ts < cutoff]
        for h in expired:
            del executed_cmd_hashes[h]
    # v2.44: write-through to disk so a restart + ntfy since=5m replay
    # can't re-execute commands this process already ran.
    try:
        EXECUTED_CMDS_PATH.write_text(json.dumps(executed_cmd_hashes), encoding="utf-8")
    except Exception as _we:
        log(f"[dedup] WARNING: failed to persist executed_cmds.json: {_we}")

def _already_executed(cmd):
    h = _cmd_hash(cmd)
    ts = executed_cmd_hashes.get(h)
    if ts is None:
        return False
    if time.time() - ts > CMD_DEDUP_TTL_SECONDS:
        del executed_cmd_hashes[h]
        return False
    # v2.44: verbose dedup decision -- silent rejections are undebuggable remotely
    log(f"[dedup] REJECTED replayed command (hash={h[:12]}, age={int(time.time()-ts)}s, action={cmd.get('action','?')})")
    return True

# --- SONOS: EXECUTE COMMAND -------------------------------------------------
def _decode_sonos_spotify_uri(uri):
    """Decode Sonos-encoded Spotify URIs back to native spotify: format.
    
    DESIGN NOTE: The UI sends sonos_uri from the url column (Sonos transport format
    like x-sonos-spotify:spotify%3atrack%3aID?sid=12&flags=...). The service needs
    native spotify:track:ID format for ShareLinkPlugin. This decoder handles that
    conversion so both play_next and add_to_queue route Spotify content correctly.
    """
    if uri and uri.startswith("x-sonos-spotify:"):
        from urllib.parse import unquote
        # Strip x-sonos-spotify: prefix and any ?sid=... suffix
        inner = uri[len("x-sonos-spotify:"):]
        if "?" in inner:
            inner = inner.split("?")[0]
        decoded = unquote(inner)  # spotify%3atrack%3aID -> spotify:track:ID
        if decoded.startswith("spotify:"):
            return decoded
    return uri


def _find_coordinator(cmd, devices):
    """Find the coordinator for the first room in cmd without regrouping.
    Used by play_next/play_uri -- rooms are already grouped via tile taps."""
    rooms = cmd.get("rooms", [])
    if isinstance(rooms, str): rooms = [rooms]
    room = cmd.get("room")
    if room and not rooms: rooms = [room]
    if not rooms: return None, rooms
    dev = devices.get(rooms[0])
    if not dev: return None, rooms
    coordinator = dev.group.coordinator if dev.group and dev.group.coordinator else dev
    return coordinator, rooms

def _verify_group_settle(dev, intended_coord, timeout=5.0, interval=0.5):
    """v2.58 A8: replace the old fixed 1s settle sleep + single coordinator read.
    SoCo group state can lag a join/unjoin, so a fast follow-up verb could act
    on the OLD coordinator's queue (finding #9). Poll until the observed
    coordinator matches the intended one; if it never converges, WARN loudly
    and proceed anyway (the caller re-reads the coordinator after this)."""
    deadline = time.time() + timeout
    observed = "?"
    while time.time() < deadline:
        try:
            observed = (dev.group.coordinator.player_name
                        if dev.group and dev.group.coordinator else dev.player_name)
            if observed == intended_coord:
                log(f"_setup_rooms: settle verified -- coordinator={observed}")
                return True
        except Exception as _sv_err:
            observed = f"read-issue:{_sv_err}"
        time.sleep(interval)
    log(f"_setup_rooms: WARNING -- group settle never converged after {timeout:.0f}s "
        f"(observed coordinator={observed}, intended={intended_coord}); proceeding anyway")
    return False

def _recheck_coordinator(coordinator, label=""):
    """v2.65: belt-and-suspenders re-read before destructive queue ops. If the
    device we're about to clear/mutate is NOT its group's live coordinator
    (2026-08-20: _setup_rooms returned a phantom leader and clear_queue crashed
    with UPnP 800 on a non-coordinator), switch to the real coordinator and log
    loudly. A failed read keeps the original (the op will fail honestly)."""
    try:
        g = coordinator.group
        live = g.coordinator if g and g.coordinator else coordinator
        if live.player_name != coordinator.player_name:
            log(f"[coord-recheck]{label}: '{coordinator.player_name}' is NOT its group's live "
                f"coordinator — switching to '{live.player_name}' before queue ops")
            return live
    except Exception as _rc_err:
        log(f"[coord-recheck]{label}: read failed ({_rc_err}); keeping '{coordinator.player_name}'")
    return coordinator

def _fresh_groups_snapshot(devices):
    """v2.63.1: recompute [{"coordinator","members","state"}] from live SoCo group
    objects RIGHT NOW — no waiting for the next poll. Used by sync_rooms so the SSE
    it publishes carries POST-regroup topology: publish_ui_event stamps
    _poll_snapshot["groups"] onto every SSE payload, and the page updates its
    _groupsByHouse from msg.groups on every message. (2026-08-17 stale-topology
    incident: the regroup's own SSE carried PRE-regroup groups from the last poll
    snapshot, then the next poll's fresh topology was churn-suppressed — the
    browser aimed replace_queue at the old coordinator.) NEVER raises."""
    out, seen = [], set()
    try:
        for d in devices.values():
            try:
                g = d.group
                c = g.coordinator if g and g.coordinator else d
                cname = c.player_name
                if cname in seen:
                    continue
                seen.add(cname)
                members = sorted(m.player_name for m in (g.members if g else [d])
                                 if getattr(m, "is_visible", True))
                try:
                    state = c.get_current_transport_info().get("current_transport_state", "UNKNOWN")
                except Exception:
                    state = "UNKNOWN"
                out.append({"coordinator": cname, "members": members, "state": state})
            except Exception:
                continue  # one bad device must not sink the snapshot
        out.sort(key=lambda g: g["coordinator"])
    except Exception as e:
        log(f"[fresh-groups] snapshot error: {e}")
    return out

# --- RECONCILER (v2.73, design_grouping_v273_spec_v1.md; Andrew D1-D4 2026-11-18) ------
# ONE topology planner/executor behind every regroup path: sync_rooms (Group Speakers),
# the play-now verbs, move_music (geo banner), shortcut tiles and play.ts. Replaces
# _setup_rooms (v2.24-v2.72, 230 lines) and the bespoke move_music body.
# WHY (review doc F1-F9, measured 2026-10-28..11-18 via command_results_log):
#   * 58 % of all regroups were no-ops that still paid soco.discover() + (tiles) a 6-s
#     settle sleep -- Garage Burn x3: "already solo, no-op" at 8.6-10 s each;
#   * "settle verified" was read through SoCo's 5-s ZoneGroupState cache: join() clears
#     the cache, the FIRST read re-arms it, so the 0.5-s polls returned the same stale
#     answer (12:53: verified in the same second, after-stamp still members=['Garage']);
#   * _setup_rooms called unjoin() on a PLAYING coordinator (13:20:43): Sonos re-elected
#     a remnant leader (phantom "Unknown Track" 16 s), Shed Arc's unjoin hit a 5-s read
#     timeout, and the music died in all four rooms.
# CONTRACT: reconcile(desired, audio=keep|fresh) reads the household ONCE (cache
# cleared), classifies only the groups the desired rooms touch, picks the coordinator C
# (spec 2.3: a playing desired coordinator > keep-delegate > fewest ops > primary_pref),
# plans the minimal ops (spec 2.4), NEVER unjoins a device that coordinates others
# (delegation carries queue + playhead instead), runs unjoins in parallel with a 2-s
# wait cap, joins sequentially, then VERIFIES MEMBERSHIP on cache-cleared reads
# (0.25-s polls, 5-s ceiling) and stamps the verified topology into
# _poll_snapshot["groups"] so the confirmation SSE is honest (R6). Every call records
# a `reconcile` ring entry (R10) -> command_results_log on the agent side.
# audio="keep" (D3, Group Speakers default): when the playing coordinator is NOT in
# `desired` but some of its members are, DelegateGroupCoordinationTo(C, RejoinGroup=0)
# moves the music to C and the old coordinator leaves silent. audio="fresh" (play-now,
# tiles): the desired rooms are pulled out and the old group keeps playing without them.
# Idle leftovers of a dissolved selection stay grouped as they were (Q1, 13:17 shape).
_RECON_SETTLE_CEILING_S = 5.0
_RECON_SETTLE_POLL_S    = 0.25
_RECON_UNJOIN_WAIT_S    = 2.0
_RECON_DELEGATE_TIMEOUT_S = 15.0   # v2.73.1: DelegateGroupCoordinationTo answers only after
                                   # the hand-off completes (T3 2026-11-18 22:33: 5-s reply
                                   # timeout while Sonos DID move the music)
_RECON_PLAYING_STATES   = ("PLAYING", "TRANSITIONING")
_RECON_MARKER           = "[reconcile v2.73]"   # unique boot/log marker (Rule 24 §3)
_RECON_DELEGATE_MARKER  = "[delegate v2.73.1]"  # unique v2.73.1 boot/log marker (Rule 24 §3)

def _recon_long_timeout(seconds):
    """Raise SoCo's global REQUEST_TIMEOUT for one slow-but-legitimate action. Reuses the
    v2.52 queue-mutation context when the service defines it; no-op in the offline harness."""
    f = globals().get("_queue_mutation_timeout")
    if f is None:
        from contextlib import nullcontext
        return nullcontext()
    return f(seconds)

def _recon_clear_cache(dev):
    """Drop SoCo's shared 5-s ZoneGroupState cache so the next .group/.all_groups read
    hits the speaker (GetZoneGroupState) instead of the cache. Never raises."""
    try:
        dev.zone_group_state.clear_cache()
    except Exception as e:
        log(f"{_RECON_MARKER} clear_cache failed on {getattr(dev, 'player_name', '?')}: {e}")

def _recon_read_groups(anchor):
    """One cache-cleared household read through `anchor`. Returns
    {coordinator_name: [coordinator, member, member...]} for VISIBLE zones only
    (bonded subs/surrounds excluded). Raises if the read itself fails."""
    _recon_clear_cache(anchor)
    out = {}
    for g in anchor.all_groups:
        try:
            c = g.coordinator
            if c is None:
                continue
            cname = c.player_name
            mem = [m.player_name for m in g.members if getattr(m, "is_visible", True)]
            if cname not in mem:
                mem.append(cname)
            out[cname] = [cname] + sorted(m for m in mem if m != cname)
        except Exception as ge:
            log(f"{_RECON_MARKER} group read skipped one group: {ge}")
    return out

def _recon_transport(dev):
    try:
        return dev.get_current_transport_info().get("current_transport_state", "UNKNOWN")
    except Exception as e:
        return f"UNREADABLE({str(e)[:40]})"

def _recon_really_playing(coord):
    """(playing, state, uri). PLAYING/TRANSITIONING with REAL media only -- keeps the
    v2.65 phantom guard (no CurrentURI) and the v2.68 member-relay guard (x-rincon:)."""
    st = _recon_transport(coord)
    if st not in _RECON_PLAYING_STATES:
        return False, st, ""
    try:
        uri = (coord.avTransport.GetMediaInfo([("InstanceID", 0)]).get("CurrentURI") or "").strip()
    except Exception as e:
        log(f"{_RECON_MARKER} [phantom-guard] GetMediaInfo failed on '{coord.player_name}' ({e}) -- not treated as playing")
        return False, st, ""
    if not uri or uri.startswith("x-rincon:"):
        log(f"{_RECON_MARKER} [phantom-guard] '{coord.player_name}' claims {st} with URI={uri!r} -- not treated as playing")
        return False, st, uri
    return True, st, uri

def _recon_volume_defaults():
    """(volume_by_room, fallback) from the published shortcuts.json -- the in-memory
    last-good copy when < 1 h old, else a fresh fetch (R5: join-volume server-side)."""
    try:
        d = _sc_last_good.get("data")
        if not d or (time.time() - _sc_last_good.get("at", 0)) > 3600:
            d, _ = _sc_fetch_shortcuts()
        df = (d or {}).get("defaults") or {}
        return (df.get("volume_by_room") or {}), int(df.get("volume_fallback") or 18)
    except Exception as e:
        log(f"{_RECON_MARKER} volume defaults unavailable ({e}); fallback 18")
        return {}, 18

def _recon_migrate_coord_state(old_name, new_name):
    """Per-coordinator state rides along with a delegated queue: provenance, sources,
    stale marker, UI-dedup key, queue_touched (the move_music v2.65 hook, now shared
    by every delegation). Never raises."""
    g = globals()
    for key in ("queue_provenance", "queue_sources", "stale_enqueued", "_last_ui_track"):
        try:
            m = g.get(key)
            if isinstance(m, dict) and old_name in m:
                m[new_name] = m.pop(old_name)
        except Exception:
            pass
    try:
        lock, qt = g.get("_queue_touched_lock"), g.get("queue_touched_at")
        if lock is not None and isinstance(qt, dict):
            with lock:
                if old_name in qt:
                    qt[new_name] = qt.pop(old_name)
                    g.get("_persist_queue_touched", lambda: None)()
    except Exception as e:
        log(f"{_RECON_MARKER} queue_touched migration failed (benign): {e}")
    log(f"{_RECON_MARKER} per-coordinator state migrated '{old_name}' -> '{new_name}'")

def _recon_compact(res):
    """Ring-entry copy: drop before/after on no-ops, trim op dicts (R10 keeps rows small)."""
    out = {k: v for k, v in res.items() if k not in ("before", "after", "ops", "dry_run")}
    out["ops"] = [{k: v for k, v in op.items() if v is not None} for op in res.get("ops", [])]
    if res.get("changed"):
        out["before"] = res.get("before", {})
        out["after"] = res.get("after", {})
    return out

def reconcile(desired, primary_pref=None, audio="keep", cause="", devices=None, dry_run=False,
              join_volume=False, cmd_ts=None, carry_from=None):
    """See the block comment above. Returns the ReconcileResult dict (spec 2.1):
    changed, converged, ok, coordinator, members, case, rule, ops[], affected_playing[],
    skipped_unreachable[], missing[], delegated_from, settle_s, elapsed_s, warnings[],
    before{}, after{}. `carry_from` (move_music only): a room whose group's music must
    ride along to the new coordinator even when no desired room is in that group yet."""
    t0 = time.time()
    if devices is None:
        devices = current_devices_by_name
    audio = "fresh" if str(audio or "").lower() == "fresh" else "keep"
    res = {"cause": cause or "?", "audio": audio, "changed": False, "converged": True, "ok": False,
           "coordinator": None, "members": [], "case": "?", "rule": "", "ops": [], "affected_playing": [],
           "skipped_unreachable": [], "missing": [], "delegated_from": None, "settle_s": None,
           "elapsed_s": None, "warnings": [], "before": {}, "after": {}, "dry_run": bool(dry_run)}

    def _finish(ok):
        res["ok"] = bool(ok)
        res["elapsed_s"] = round(time.time() - t0, 2)
        n_ops = len(res["ops"])
        msg = (f"{res['cause']}: case {res['case']} [{res['rule']}] audio={audio} changed={res['changed']} "
               f"ops={n_ops} converged={res['converged']} settle={res['settle_s']}s elapsed={res['elapsed_s']}s "
               f"coord={res['coordinator']} members={res['members']}")
        if res["delegated_from"]:
            msg += f" moved-music-from={res['delegated_from']}"
        if res["affected_playing"]:
            msg += f" affected_playing={res['affected_playing']}"
        if res["skipped_unreachable"] or res["missing"]:
            msg += f" skipped={res['skipped_unreachable']} missing={res['missing']}"
        if res["warnings"]:
            msg += f" warnings={res['warnings']}"
        log(f"{_RECON_MARKER} {'DRY-RUN ' if dry_run else ''}{msg}")
        if not dry_run:
            try:
                record_command_result(action="reconcile", success=res["ok"], message=msg[:600],
                                      cmd_ts=cmd_ts, detail=res["cause"], reconcile=_recon_compact(res))
            except Exception as _rr:
                log(f"{_RECON_MARKER} ring entry failed (benign): {_rr}")
            if not res["ok"]:
                try:
                    post_error(f"reconcile {res['cause']} not ok: {msg[:300]}", context=f"desired={desired}", module="sonos")
                except Exception:
                    pass
        return res

    # 0) normalise + reachability --------------------------------------------------
    if isinstance(desired, str):
        desired = [desired]
    want, seen = [], set()
    for r in desired or []:
        if r and r not in seen:
            seen.add(r); want.append(r)
    now_t = time.time()
    usable = []
    for r in want:
        d = devices.get(r)
        if d is None:
            res["missing"].append(r); continue
        ip = getattr(d, "ip_address", None)
        try:
            if ip in _offline_ips and (now_t - _offline_ips[ip]) < OFFLINE_RECHECK_SECS:
                res["skipped_unreachable"].append(r); continue
        except Exception:
            pass
        usable.append(r)
    if not usable:
        res["warnings"].append("no usable rooms")
        return _finish(False)
    want_set = set(usable)
    pref = primary_pref if primary_pref in usable else usable[0]
    order = [pref] + [x for x in usable if x != pref]

    # 1) read once ---------------------------------------------------------------
    groups, anchor = None, None
    for r in order:
        try:
            anchor = devices[r]
            groups = _recon_read_groups(anchor)
            break
        except Exception as e:
            res["warnings"].append(f"group read via {r} failed: {str(e)[:80]}")
            groups = None
    if not groups:
        return _finish(False)
    by_room = {}
    for c, ms in groups.items():
        for m in ms:
            by_room[m] = c
    # carry_from: resolve to its live coordinator (move_music hint)
    X_carry = None
    if carry_from:
        if audio != "keep":
            res["warnings"].append("carry_from ignored under audio=fresh")
        elif carry_from in by_room:
            X_carry = by_room[carry_from]
        else:
            res["warnings"].append(f"carry_from '{carry_from}' not in household read")
    touched = []
    for r in usable:
        c = by_room.get(r, r)
        if c not in touched:
            touched.append(c)
    if X_carry and X_carry not in touched:
        touched.append(X_carry)
    res["before"] = {c: list(groups.get(c, [c])) for c in touched}

    # 2) classify the touched groups ----------------------------------------------
    playing = {}
    for c in touched:
        cd = devices.get(c)
        playing[c] = _recon_really_playing(cd) if cd is not None else (False, "UNKNOWN(no device)", "")
    def _is_playing(c):
        return bool(playing.get(c, (False,))[0])

    # 3) choose the coordinator C ---------------------------------------------------
    C, rule = None, ""
    if X_carry is not None and X_carry in want_set:
        C, rule = X_carry, "carry:coordinator-desired"
    if C is None and X_carry is not None:
        # a desired room already inside the carried group becomes C by delegation
        for r in order:
            if by_room.get(r, r) == X_carry and r != X_carry:
                C, rule = r, "carry:member-delegate"; break
        if C is None:
            C, rule = pref, "carry:prejoin-delegate"
    if C is None:
        for r in order:                                   # (a) playing desired coordinator
            if by_room.get(r, r) == r and _is_playing(r):
                C, rule = r, "a:playing-coordinator"; break
    if C is None and audio == "keep":                     # (b) keep-delegate
        for r in order:
            x = by_room.get(r, r)
            if x != r and x not in want_set and _is_playing(x):
                C, rule = r, "b:keep-delegate"; break
    if C is None:                                         # (c) fewest ops
        best = None
        for r in order:
            if by_room.get(r, r) == r:
                n = len([m for m in groups.get(r, [r]) if m in want_set])
                if best is None or n > best[1]:
                    best = (r, n)
        if best:
            C, rule = best[0], "c:fewest-ops"
    if C is None:                                         # (d) caller's primary
        C, rule = pref, "d:primary_pref"
    res["coordinator"], res["rule"] = C, rule
    X = by_room.get(C, C)
    G = list(groups.get(X, [X]))
    Gset = set(G)
    cd = devices.get(C)
    if cd is None:
        res["warnings"].append(f"coordinator '{C}' has no device")
        return _finish(False)

    # 4) plan ----------------------------------------------------------------------
    ops = res["ops"]
    def _op(kind, room, target=None):
        o = {"type": kind, "room": room, "target": target, "ms": None, "ok": None, "err": None}
        ops.append(o); return o
    prejoin, delegate_from, unjoin_self = None, None, False
    if X_carry is not None and rule == "carry:prejoin-delegate":
        # C is outside the carried group: join C to it first, delegate, then trim/grow.
        res["case"] = "B-keep(prejoin)"; delegate_from = X_carry; prejoin = X_carry
        Gc = set(groups.get(X_carry, [X_carry]))
        to_remove = sorted((Gc - {X_carry}) - want_set)
        to_add = [r for r in usable if r not in Gc and r != C]
        Gset = Gc | {C}
    elif X == C:
        res["case"] = "0" if Gset == want_set else "A"
        to_remove = sorted(Gset - want_set)
        to_add = [r for r in usable if r not in Gset]
    elif X_carry is not None and X == X_carry:
        # C is a member of the carried group: delegate X -> C, then trim/grow.
        res["case"] = "B-keep"; delegate_from = X
        to_remove = sorted((Gset - {X}) - want_set)
        to_add = [r for r in usable if r not in Gset]
    elif audio == "keep" and _is_playing(X):
        res["case"] = "B-keep"; delegate_from = X
        to_remove = sorted((Gset - {X}) - want_set)
        to_add = [r for r in usable if r not in Gset]
    else:
        # fresh (or keep with an idle coordinator): C leaves X's group, the other
        # desired rooms join C; X keeps whatever else it had (Q1: leftovers stay).
        res["case"] = "B-fresh" if not _is_playing(X) else "B-fresh(X playing)"
        unjoin_self = True
        to_remove = []
        to_add = [r for r in usable if r != C]
    newly_added = [r for r in to_add if r not in Gset]      # R5: true membership delta
    # A to_add room that itself coordinates NON-desired rooms would drag them along
    # (Sonos merges the group): unjoin those strays first so the result is exactly
    # `desired` (12:53 shape with Shed Boombox hanging off Shed Arc).
    strays = []
    for r in to_add:
        if by_room.get(r, r) == r:
            for m in groups.get(r, [r]):
                if m != r and m not in want_set and m not in to_remove and m not in strays:
                    strays.append(m)
    if strays:
        res["warnings"].append(f"unjoining strays dragged by a joining coordinator: {strays}")
        to_remove = sorted(set(to_remove) | set(strays))
    # affected playing rooms (what the page's confirm line will name)
    aff = []
    for r in to_remove:
        if _is_playing(by_room.get(r, r)):
            aff.append(r)
    if delegate_from and _is_playing(delegate_from):
        aff.append(delegate_from)
    if unjoin_self and _is_playing(X):
        aff.append(C)
    for r in to_add:
        xr = by_room.get(r, r)
        if xr != C and _is_playing(xr):
            aff.append(r)
    res["affected_playing"] = sorted(set(aff))
    # R3 guard: never unjoin a device that coordinates others
    for r in list(to_remove):
        if by_room.get(r, r) == r and len(groups.get(r, [r])) > 1:
            res["warnings"].append(f"R3: refused unjoin of coordinator '{r}' ({len(groups[r])} rooms)")
            to_remove.remove(r)
    if unjoin_self and by_room.get(C, C) == C and len(groups.get(C, [C])) > 1:
        res["warnings"].append(f"R3: '{C}' coordinates others; nothing to unjoin")
        unjoin_self = False
    planned = (1 if prejoin else 0) + (1 if delegate_from else 0) + (1 if unjoin_self else 0) + len(to_remove) + len(to_add)
    res["changed"] = planned > 0
    if res["case"] == "0" or not res["changed"]:
        res["members"] = sorted(G)
        res["after"] = {C: list(G)}
        return _finish(True)
    if dry_run:
        if prejoin: _op("join", C, prejoin)
        if delegate_from: _op("delegate", delegate_from, C)
        if unjoin_self: _op("unjoin", C)
        for r in to_remove: _op("unjoin", r)
        for r in to_add: _op("join", r, C)
        res["members"] = sorted(want_set)
        return _finish(True)

    # 5) execute -------------------------------------------------------------------
    all_ok = True
    vol_map, vol_fb = ({}, 18)
    if join_volume and newly_added:
        vol_map, vol_fb = _recon_volume_defaults()
    if prejoin:
        o = _op("join", C, prejoin); t = time.time()
        try:
            cd.join(devices[prejoin]); o["ok"] = True
        except Exception as e:
            o["ok"] = False; o["err"] = str(e)[:160]; all_ok = False
        o["ms"] = int((time.time() - t) * 1000)
        if o["ok"]:
            # the new coordinator must be a member BEFORE delegation
            dl = time.time() + _RECON_SETTLE_CEILING_S
            while time.time() < dl:
                try:
                    if C in _recon_read_groups(cd).get(prejoin, []):
                        break
                except Exception:
                    pass
                time.sleep(_RECON_SETTLE_POLL_S)
    if delegate_from:
        xd = devices.get(delegate_from)
        o = _op("delegate", delegate_from, C); t = time.time()
        try:
            with _recon_long_timeout(_RECON_DELEGATE_TIMEOUT_S):
                xd.avTransport.DelegateGroupCoordinationTo([
                    ("InstanceID", 0), ("NewCoordinator", cd.uid), ("RejoinGroup", "0")])
            _recon_clear_cache(xd)
            o["ok"] = True
            res["delegated_from"] = delegate_from
            _recon_migrate_coord_state(delegate_from, C)
        except Exception as e:
            err = str(e)[:160]
            took = time.time() - t
            # v2.73.1: the reply is NOT the truth, the topology is. T3 (2026-11-18 22:33):
            # the reply timed out at 5 s while Sonos completed the hand-off; the fresh
            # fallback then unjoined the NEW coordinator and the music died in both rooms.
            # A timed-out reply -> poll cache-cleared reads for C as coordinator (ceiling
            # 5 s). An immediate refusal (UPnP error) -> a 1-s poll (Sonos propagation
            # lag), then fall back.
            timed_out = ("timed out" in err.lower()) or (took >= 0.9 * _RECON_DELEGATE_TIMEOUT_S)
            dl = time.time() + (_RECON_SETTLE_CEILING_S if timed_out else 1.0)
            confirmed, polls = False, 0
            while True:
                polls += 1
                try:
                    gx = _recon_read_groups(cd)
                    if C in gx and C not in gx.get(delegate_from, []):
                        confirmed = True; break
                except Exception as re_:
                    res["warnings"].append(f"post-delegate read failed: {str(re_)[:80]}")
                if time.time() >= dl:
                    break
                time.sleep(_RECON_SETTLE_POLL_S)
            if confirmed:
                o["ok"] = True; o["late"] = True
                o["err"] = f"reply {'timed out' if timed_out else 'failed'} ({err[:60]}); confirmed by topology"
                res["delegated_from"] = delegate_from
                _recon_migrate_coord_state(delegate_from, C)
                res["warnings"].append(f"delegation {delegate_from}->{C} reply {'timed out' if timed_out else 'failed'} "
                                       f"after {took:.1f}s but took effect (confirmed on read {polls})")
                log(f"{_RECON_DELEGATE_MARKER} {delegate_from}->{C}: reply lost ({err[:80]}) -- topology confirms the hand-off; no fallback")
            else:
                o["ok"] = False; o["err"] = err; all_ok = False
                res["warnings"].append(f"delegation {delegate_from}->{C} refused ({err[:80]}); falling back to fresh (C leaves)")
                unjoin_self = True
                to_add = [r for r in usable if r != C]
        o["ms"] = int((time.time() - t) * 1000)
    if unjoin_self:
        o = _op("unjoin", C); t = time.time()
        # v2.73.1 execution-time R3 guard: after a delegate attempt the pre-read is stale --
        # if C coordinates anything now, unjoin() would stop its playback (the T3 shape).
        guard_hit = False
        if delegate_from:
            try:
                gx = _recon_read_groups(cd)
                if C in gx:
                    guard_hit = True
                    o["ok"] = True; o["skipped"] = True
                    o["err"] = f"R3(exec): '{C}' coordinates {gx[C]} now; unjoin skipped"
                    res["warnings"].append(f"R3(exec): '{C}' is a coordinator after the delegate attempt; unjoin skipped")
                    log(f"{_RECON_DELEGATE_MARKER} R3(exec) guard: '{C}' coordinates {gx[C]}; refusing unjoin")
            except Exception as ge:
                res["warnings"].append(f"R3(exec) read failed: {str(ge)[:80]}")
        if not guard_hit:
            try:
                cd.unjoin(); o["ok"] = True
            except Exception as e:
                o["ok"] = False; o["err"] = str(e)[:160]; all_ok = False
        o["ms"] = int((time.time() - t) * 1000)
    if to_remove:
        def _do_unjoin(room, op):
            d = devices.get(room); t1 = time.time()
            try:
                d.unjoin(); ok = True; err = None
            except Exception as e:
                ok = False; err = str(e)[:160]
            op["ms"] = int((time.time() - t1) * 1000)
            if op.get("err", "") and str(op["err"]).startswith("no reply"):
                op["late"] = True            # landed after the wait cap; keep the truth
            op["ok"], op["err"] = ok, err
        threads = []
        for r in to_remove:
            o = _op("unjoin", r)
            if devices.get(r) is None:
                o["ok"] = False; o["err"] = "no device"; continue
            th = threading.Thread(target=_do_unjoin, args=(r, o), daemon=True, name=f"recon-unjoin-{r}")
            th.start(); threads.append((th, o))
        dl = time.time() + _RECON_UNJOIN_WAIT_S
        for th, o in threads:
            th.join(max(0.0, dl - time.time()))
            if th.is_alive():
                o["ok"] = False; o["err"] = f"no reply within {_RECON_UNJOIN_WAIT_S:.0f}s (still in flight)"
    for r in to_add:
        d = devices.get(r)
        if d is None:
            _op("join", r, C)["err"] = "no device"; all_ok = False; continue
        if join_volume and r in newly_added:
            vol, _note = _clamp_volume(vol_map.get(r, vol_fb), r)
            ov = _op("set_volume", r, vol); t = time.time()
            try:
                d.volume = vol; ov["ok"] = True
            except Exception as e:
                ov["ok"] = False; ov["err"] = str(e)[:160]
            ov["ms"] = int((time.time() - t) * 1000)
        o = _op("join", r, C); t = time.time()
        try:
            d.join(cd); o["ok"] = True
        except Exception as e:
            o["ok"] = False; o["err"] = str(e)[:160]; all_ok = False
        o["ms"] = int((time.time() - t) * 1000)

    # 6) verify membership on cache-cleared reads (R4) --------------------------------
    ts = time.time(); dl = ts + _RECON_SETTLE_CEILING_S
    converged, last = False, None
    while True:
        try:
            g2 = _recon_read_groups(cd)
            last = g2
            if C in g2 and set(g2[C]) == want_set:
                converged = True; break
        except Exception as e:
            res["warnings"].append(f"verify read failed: {str(e)[:80]}")
        if time.time() >= dl:
            break
        time.sleep(_RECON_SETTLE_POLL_S)
    res["settle_s"] = round(time.time() - ts, 2)
    res["converged"] = converged
    if last is not None:
        res["after"] = {c: ms for c, ms in last.items() if c == C or (set(ms) & (Gset | want_set))}
        if C in last:
            res["members"] = sorted(last[C])
        else:   # C did not become a coordinator (e.g. delegation refused): report the group it IS in
            res["members"] = sorted(next((ms for ms in last.values() if C in ms), [C]))
    if not converged:
        log(f"{_RECON_MARKER} WARNING -- membership never converged after {_RECON_SETTLE_CEILING_S:.0f}s "
            f"(wanted {sorted(want_set)} under {C}, observed {last.get(C) if last else '?'}); proceeding")
    # 7) stamp the verified topology for the SSE (R6) -----------------------------------
    try:
        fresh = _fresh_groups_snapshot(devices)
        if fresh:
            _poll_snapshot["groups"] = fresh
            log(f"{_RECON_MARKER} fresh groups stamped for SSE: {[(g['coordinator'], len(g['members'])) for g in fresh]}")
    except Exception as e:
        log(f"{_RECON_MARKER} fresh-groups stamp failed (SSE keeps last-poll groups): {e}")
    all_ok = all_ok and all(o.get("ok") for o in ops if o["type"] != "set_volume")
    return _finish(all_ok and converged)

def _setup_rooms(cmd, devices, _no_prefer=False):
    """v2.73: thin wrapper over reconcile() that keeps the (coordinator_device, rooms,
    was_grouped) contract the play verbs have used since v2.24. Play verbs default to
    audio=fresh (D1=B: the play step replaces content anyway); a caller may send
    cmd.audio. Tiles (cmd.shortcut_id) skip the server-side join-volume because the
    engine's D6 pass already sets every group member's default."""
    rooms = cmd.get("rooms", [])
    if isinstance(rooms, str):
        rooms = [rooms]
    room = cmd.get("room")
    if room and not rooms:
        rooms = [room]
    rooms = [r for r in rooms if r]
    if not rooms:
        return None, [], []
    sc_id = cmd.get("shortcut_id")
    cause = cmd.get("_recon_cause") or (f"tile:{sc_id}" if sc_id else (cmd.get("origin") or "play_now"))
    res = reconcile(rooms, primary_pref=rooms[0], audio=cmd.get("audio") or "fresh", cause=cause,
                    devices=devices, join_volume=not sc_id, cmd_ts=cmd.get("cmd_ts"))
    if not res.get("coordinator"):
        return None, rooms, []
    dev = devices.get(res["coordinator"])
    if dev is None:
        return None, rooms, []
    was_grouped = [op["room"] for op in res["ops"] if op["type"] == "unjoin" and op["room"] != res["coordinator"]]
    if res.get("delegated_from"):
        was_grouped.append(res["delegated_from"])
    return dev, rooms, was_grouped

# --- GROUP FIRST (v2.75, design_grouping_ux_v2.md option A; Andrew 2026-12-03 "Let's build A") ---
# The + menu now carries a speaker picker. When the picked speakers differ from the live
# group, the page sends ONE message -- the verb plus `group_first: true` and the FULL list
# of rooms it wants -- and this machine runs both steps: form exactly those rooms, then run
# the verb on the group that formed. WHY one message (not sync_rooms + verb from the page):
# iOS suspends the web app between sends (2026-10-06: 2 min 19 s gap mid-tile), and a
# queue verb fired before the regroup settles lands in the OLD coordinator's queue.
# Semantics:
#   * audio defaults to KEEP (D3): music that is playing follows the selection -- a kept
#     member inherits the queue when the coordinator is dropped; dropped rooms go quiet; a
#     disjoint selection leaves the old group alone. cmd.audio="fresh" is honoured.
#   * join-volume applies to rooms that are truly new to the group (reconcile R5).
#   * The verb runs ONLY if the group formed (membership verified). If it did not, nothing
#     is queued or played: adding to a queue the user did not aim at is worse than an
#     honest error (the page shows the red command_error toast and the user taps again --
#     a second attempt against an already-formed group is a no-op regroup).
#   * After a formed group the command is re-aimed: cmd["room"] = coordinator and
#     cmd["rooms"] = [coordinator, *members], so every verb below (which resolves
#     room/rooms[0] -> device -> coordinator, or calls _setup_rooms) acts on the new group
#     and any second reconcile inside the verb is a structural no-op (case 0).
# Absent the flag nothing changes: the D6 contract (sheet verbs never regroup) still
# holds for every older page.
_GF_MARKER = "[group-first v2.75]"
_GROUP_FIRST_ACTIONS = ("add_to_queue", "queue", "queue_next", "replace_queue", "play_next",
                        "play_album", "search_and_play", "search_and_queue", "play_spotify_uri")

def _group_first(cmd, devices, action):
    """Returns (proceed, reconcile_result_or_None, note). See the block comment above."""
    rooms = cmd.get("rooms", [])
    if isinstance(rooms, str):
        rooms = [rooms]
    if not rooms and cmd.get("room"):
        rooms = [cmd.get("room")]
    rooms = [r for r in rooms if r]
    if not rooms:
        note = f"group_first: no rooms given -- {action} NOT run"
        log(f"{_GF_MARKER} ABORT {note}")
        return False, None, note
    audio = "fresh" if str(cmd.get("audio") or "").lower() == "fresh" else "keep"
    log(f"{_GF_MARKER} {action}: forming {rooms} (audio={audio}) before the verb")
    try:
        res = reconcile(rooms, primary_pref=rooms[0], audio=audio, cause=f"group_first:{action}",
                        devices=devices, join_volume=True, cmd_ts=cmd.get("cmd_ts"))
    except Exception as e:
        note = f"Speaker change raised ({str(e)[:120]}) -- {action} NOT run"
        log(f"{_GF_MARKER} ABORT {note}")
        return False, None, note
    coord = res.get("coordinator")
    if not coord or not res.get("converged"):
        note = (f"Speaker change did not complete (wanted {rooms}, observed {res.get('members')}"
                f"{'; missing ' + str(res.get('missing')) if res.get('missing') else ''}"
                f"{'; unreachable ' + str(res.get('skipped_unreachable')) if res.get('skipped_unreachable') else ''}"
                f") -- {action} NOT run, nothing added")
        log(f"{_GF_MARKER} ABORT {note}")
        return False, res, note
    members = [coord] + [m for m in (res.get("members") or []) if m != coord]
    cmd["_gf_requested_rooms"] = list(rooms)
    cmd["rooms"] = members
    cmd["room"] = coord
    bits = [("already grouped" if not res.get("changed") else f"case {res.get('case')}")]
    if res.get("delegated_from"):
        bits.append(f"moved music {res['delegated_from']} -> {coord}")
    skipped = (res.get("skipped_unreachable") or []) + (res.get("missing") or [])
    if skipped:
        bits.append(f"skipped {', '.join(skipped)}")
    if not res.get("ok"):
        bits.append("with warnings: " + "; ".join(res.get("warnings") or [])[:120])
    note = f"grouped first: {' + '.join(members)} ({'; '.join(bits)})"
    log(f"{_GF_MARKER} {action}: {note} in {res.get('elapsed_s')}s -- running the verb on coordinator '{coord}'")
    return True, res, note
# --- END RECONCILER -------------------------------------------------------------------


# Actions that execute locally without any webhook POST (ack or result).
# Avoids unnecessary agent invocations for high-frequency, low-value commands.
# v2.52: queue mutations (add playlist/track, clear) can legitimately take >5s on
# large queues — Sonos re-indexes every entry behind the insert point. Root cause of
# the 2026-07-20 Garage silent failure: playlist insert at pos 2 of a 1,670-track
# queue took >5s, SoCo timed out, play step never ran. Mutations get 30s; the 5s
# global stays for polling reads so a dead speaker can't stall the poll loop.
QUEUE_MUTATION_TIMEOUT_S = 30

from contextlib import contextmanager

@contextmanager
def _queue_mutation_timeout(seconds=QUEUE_MUTATION_TIMEOUT_S):
    """Temporarily raise SoCo's global request timeout for queue-mutation calls.
    NOTE: soco.config.REQUEST_TIMEOUT is global — a concurrent poll inside this
    window inherits the longer timeout. Acceptable: worst case one slow poll."""
    import soco as _soco_cm
    prev = _soco_cm.config.REQUEST_TIMEOUT
    _soco_cm.config.REQUEST_TIMEOUT = seconds
    try:
        yield
    finally:
        _soco_cm.config.REQUEST_TIMEOUT = prev

# v2.54: sync_rooms is now silent — its result travels over SSE only (see the
# sync_rooms branch). It stays in NON_STATE_ACTIONS (no debounced heartbeat).
SILENT_ACTIONS = {"volume_up", "volume_down", "set_volume", "volume", "resume", "play_resume", "next", "previous", "pause", "update_check", "get_logs", "flush", "toggle_mute", "cycle_repeat", "set_shuffle", "play_next", "add_to_queue", "play_radio", "play_album", "sync_rooms", "replace_queue", "truncate_queue", "run_extract", "move_music", "run_shortcut"}
# v2.48: reads/meta actions that do NOT change playback state -> no debounced heartbeat
NON_STATE_ACTIONS = {"update_check", "get_logs", "get_volume", "get_status", "flush", "restart", "sync_rooms", "run_extract"}

# --- VOLUME CEILING (v2.72 hardening rider, design_shortcuts_app_v1.md §8) --------
# More clients can now send commands (Apple Shortcuts on phone + Watch, Siri
# path, the page, the agent). A fat-fingered or replayed "set_volume 100" must
# not be able to blast a room: every commanded absolute/relative volume is
# clamped to VOLUME_CEILING. Observed telemetry max in OUR rooms is 46 (Cap Hill
# Kitchen) and the loudest room default is 39 (Main Lower Deck), so 70 never
# touches legitimate use. Raising it is a release, by design (no override key:
# an override key is exactly what a blunder would carry). Clamps are logged and
# echoed in the result message so the sender sees the truth.
VOLUME_CEILING = 70
def _clamp_volume(v, room=""):
    """Return (clamped_int, note). note is '' when nothing was clamped."""
    try:
        v = int(v)
    except Exception:
        v = 20
    if v > VOLUME_CEILING:
        log(f"[vol-ceiling v2.72] {room or '?'}: requested {v} clamped to {VOLUME_CEILING}")
        return VOLUME_CEILING, f" (clamped from {v}; ceiling {VOLUME_CEILING})"
    return max(0, v), ""

# --- SHORTCUT ENGINE (v2.72, design_shortcuts_app_v1.md §3; Andrew OK 2026-11-15) ----
# One expansion engine for Shortcuts-tab tiles, IN THE SERVICE. Every client --
# Apple Shortcuts on phone/Watch (shortcuts_menu.json), the page (Phase 2), the
# agent (send_cmd.ts --action run_shortcut) -- sends ONE command:
#   {"action":"run_shortcut","shortcut_id":"daily-bach-shedarc","origin":"apple_shortcuts","cmd_ts":"..."}
# and the engine expands the tile's declarative steps from the PUBLISHED
# shortcuts.json exactly the way the page's runShortcut/_scExpandStep did
# (index_v181.html p3.11-p3.47), then executes each step IN-PROCESS through
# execute_command() -- same verbs, same code paths (_find_coordinator,
# _setup_rooms, prov stamps, repeat default, SSE pushes); every child still
# lands its own command_results entry, so the audit trail is unchanged.
# WHY the move: a one-POST run has no browser flow to suspend (2026-10-06: iOS
# backgrounded the page mid-tile -> 2 min 19 s gap between steps), and a new
# tile / default / daily pick needs ZERO client edits (tap time = pure data).
# Parity contract (design §3.3): resolvers each_room (live device cache, same
# source as rooms_all), bach_pick / garage_pick (fresh fetch, honest-stale),
# group_of (live groups), selection (rooms supplied by the client);
# newest_playlist deliberately UNSUPPORTED (no tile uses it; fail loudly).
# D10/D11 volume inheritance is identical to the page; D6 (Andrew 2026-11-15)
# is the one upgrade: after a sync_rooms step the engine applies defaults to
# EVERY room of the formed group, not just the play step's lead room.
# Runs on a worker thread (precedent: update_check/restart) so the 6 s settle
# sleeps never block the ntfy listener -- a volume tap mid-shortcut still runs
# instantly. One shortcut RUNS at a time per machine (_sc_running).
# [last-tap-wins v2.76] (Andrew 2026-12-03: tapped KCRW while KEXP was still
# starting and got "A shortcut is already running"; nothing was queued, the tap
# was lost). A DIFFERENT tile tapped mid-run is now HELD in a one-deep slot
# (_sc_held) and runs the moment the current worker ends; a newer tap replaces
# the held one (the replaced tap is recorded and answered as "skipped", never as
# an error -- the user changed their mind). The SAME tile tapped again mid-run is
# still refused ("still running"): it is already doing what was asked. The running
# tile is never cut short -- each tile declares its whole target state, so the held
# one simply overwrites it. Rule 11 releases: the running marker clears when the
# worker ends (try/finally) and a marker older than _SC_RUN_TTL_S is treated as
# dead; a held tap older than _SC_HOLD_MAX_S is dropped with an honest error
# instead of starting music late.
# The PARENT result is recorded AT COMPLETION (not at accept) so the debounced
# heartbeat carries the final truth: "3/3 ok . sync_rooms ... . replace_queue ...".
_SHORTCUTS_URL   = "https://shumania.github.io/lifelog/shortcuts.json"
_BACH_PICK_URL   = "https://shumania.github.io/lifelog/bach_pick.json"
_GARAGE_PICK_URL = "https://shumania.github.io/lifelog/garage_pick.json"
_SC_STALE_MAX_S  = 24 * 3600   # last-good shortcuts.json usable this long after a failed fetch
_SC_RUN_TTL_S    = 180         # Rule 11: a 'running' marker older than this is dead (worker crashed hard)
_SC_HOLD_MAX_S   = 45          # Rule 11: a held tap older than this is dropped, not run (never start music late)
_SC_STEP_GAP_S   = 0.4         # page parity: 400 ms between sends
_sc_last_good    = {"data": None, "at": 0.0}
_sc_running      = None        # {"id","label","started_at"} while a worker runs
_sc_held         = None        # v2.76: {"cmd","tile","data","stale","held_at"} -- the NEWEST tile tapped mid-run
_sc_lock         = threading.Lock()
_LTW_MARKER      = "[last-tap-wins v2.76]"

def _sc_fetch_shortcuts():
    """Fresh fetch of shortcuts.json (6 s). Returns (data, stale). On failure
    falls back to the last-good in-memory copy if < 24 h old (stale=True);
    no usable copy -> (None, False)."""
    try:
        r = requests.get(_SHORTCUTS_URL, params={"t": int(time.time())}, timeout=6)
        r.raise_for_status()
        d = r.json()
        if not isinstance(d, dict) or not isinstance(d.get("shortcuts"), list):
            raise ValueError("shortcuts.json has no shortcuts[] list")
        _sc_last_good["data"] = d
        _sc_last_good["at"] = time.time()
        return d, False
    except Exception as e:
        age = (time.time() - _sc_last_good["at"]) if _sc_last_good["data"] else None
        if age is not None and age < _SC_STALE_MAX_S:
            log(f"[run_shortcut] shortcuts.json fetch failed ({e}) -- using last-good copy from {int(age)}s ago (stale_data)")
            return _sc_last_good["data"], True
        log(f"[run_shortcut] shortcuts.json fetch failed ({e}) and no usable last-good copy")
        return None, False

def _sc_select_day_pick(file, label):
    """Port of the page's _selectDayPick (p3.51): weekly pick files carry a
    `week` array of per-day picks; use the latest entry whose pick_date <= today
    (Seattle). A late/failed week leaves the last scheduled day playing --
    honest-stale beats silence (Rule 27). No `week` = legacy single-pick file."""
    if not isinstance(file, dict):
        return file
    week = file.get("week")
    if not isinstance(week, list) or not week:
        return file
    try:
        from zoneinfo import ZoneInfo
        today = datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")
    except Exception:
        today = datetime.now().strftime("%Y-%m-%d")
    best = None
    for p in week:
        if not isinstance(p, dict) or not p.get("pick_date"):
            continue
        if p["pick_date"] <= today and (best is None or p["pick_date"] > best["pick_date"]):
            best = p
    if best is None:
        best = week[0]
    stale = ""
    if str(best.get("pick_date", today)) < today:
        stale = f" (STALE: last scheduled day {best.get('pick_date')}, no pick for {today})"
    log(f"[run_shortcut] {label} week file {file.get('week_start','?')}->{file.get('week_end','?')} ({len(week)} days) -> today {today} uses {best.get('pick_date')}{stale}")
    return best

def _sc_fetch_pick(url, label):
    """Fresh fetch of a weekly pick file at run time (page parity: a day-old
    file still plays). Returns today's pick dict or None."""
    try:
        r = requests.get(url, params={"t": int(time.time())}, timeout=6)
        r.raise_for_status()
        return _sc_select_day_pick(r.json(), label)
    except Exception as e:
        log(f"[run_shortcut] {label} fetch failed: {e}")
        return None

def _sc_expand_step(step, cmd, devices, data=None):
    """Port of _scExpandStep: one declarative step -> 1..N concrete payloads.
    Pure data in, payloads out. ANY resolution failure RAISES (never sends).
    v2.73: `structure` (R9, shortcuts v23) expands to the named room set from
    data.structures[house]; each_room + pause collapses to ONE send per PLAYING
    group (R8) -- a payload carrying `_noop` is counted ok without sending."""
    s = json.loads(json.dumps(step))
    resolve = s.pop("resolve", None)
    s.pop("delay_after_ms", None)
    struct = s.pop("structure", None)
    if struct:
        # R9: named structures (D2: Shed = Arc + Boombox). Explicit `rooms` in the
        # same step are the page-runner fallback (p3.56) and are overridden here.
        try:
            rooms = list(((data or {}).get("structures") or {}).get(house, {}).get(struct) or [])
        except Exception:
            rooms = []
        if not rooms:
            raise RuntimeError(f"structure '{struct}' not defined for {house} in shortcuts.json v{(data or {}).get('version','?')}")
        s["rooms"] = rooms
        if s.get("room") or s.get("action") in ("play_uri", "replace_queue"):
            s["room"] = rooms[0]
        log(f"[run_shortcut] structure '{struct}' -> [{', '.join(rooms)}]")
    if not resolve:
        return [s]
    known = ("each_room", "newest_playlist", "group_of", "bach_pick", "garage_pick", "selection")
    unknown = [k for k in resolve if k not in known]
    if unknown:
        raise RuntimeError(f"unknown resolver(s): {', '.join(unknown)} -- engine needs a release")
    if resolve.get("selection"):
        # Client supplies the rooms (the page's chips / a wrist pick). rooms[0] is
        # the primary; play_uri never regroups (B2), so a selection spanning two
        # groups plays on the first room's live group.
        rooms = cmd.get("rooms") or []
        if isinstance(rooms, str):
            rooms = [rooms]
        rooms = [r for r in rooms if r]
        if not rooms:
            raise RuntimeError("selection tile needs rooms")
        missing = [r for r in rooms if r not in devices]
        if missing:
            raise RuntimeError(f"selection rooms not found on this machine: {', '.join(missing)}")
        s["rooms"] = rooms
        s["room"] = rooms[0]
        log(f"[run_shortcut] selection -> [{', '.join(rooms)}] (primary {rooms[0]})")
    if resolve.get("each_room"):
        if s.get("action") == "pause":
            # R8: pause-all = one pause per PLAYING coordinator, playing rooms first,
            # no pacing gap (13 sends x 0.4 s -> ~0.3 s). Nothing playing = ok no-op.
            playing_rooms = []
            try:
                for g in (_fresh_groups_snapshot(devices) or []):
                    if g.get("state") in ("PLAYING", "TRANSITIONING"):
                        playing_rooms.append(g["coordinator"])
            except Exception as _pe:
                log(f"[run_shortcut] each_room+pause: live groups read failed ({_pe}); falling back to every room")
                playing_rooms = sorted(devices.keys())
            if not playing_rooms:
                log("[run_shortcut] each_room+pause -> nothing is playing; no-op")
                return [dict(s, rooms=[], _noop="nothing playing")]
            log(f"[run_shortcut] each_room+pause -> {len(playing_rooms)} playing group(s): {', '.join(playing_rooms)}")
            return [dict(s, rooms=playing_rooms)]
        # One send per room on this machine, from the LIVE device cache (the same
        # keys the heartbeat publishes as rooms_all -- strictly fresher than the
        # state file the page read).
        rooms = sorted(devices.keys())
        if not rooms:
            raise RuntimeError("no rooms known on this machine (device cache empty)")
        log(f"[run_shortcut] each_room -> {len(rooms)} rooms: {', '.join(rooms)}")
        return [dict(s, room=rm) for rm in rooms]
    if resolve.get("bach_pick"):
        pick = _sc_fetch_pick(_BACH_PICK_URL, "bach_pick")
        if not pick or not pick.get("spotify_album_uri"):
            raise RuntimeError("bach_pick.json unavailable -- no pick to play")
        s["uri"] = pick["spotify_album_uri"]
        if not s.get("title"):
            s["title"] = pick.get("work", "")
        if not s.get("artist"):
            s["artist"] = pick.get("performer", "")
        s["_pick_label"] = f"{pick.get('work','?')} -- {pick.get('performer','?')}"
        log(f"[run_shortcut] bach_pick({pick.get('pick_date')}) -> \"{pick.get('work')}\" -- {pick.get('performer')} ({s['uri']})")
    if resolve.get("garage_pick"):
        pick = _sc_fetch_pick(_GARAGE_PICK_URL, "garage_pick")
        if not pick or not pick.get("playlist_uri"):
            raise RuntimeError("garage_pick.json unavailable -- no mix to play")
        s["uri"] = pick["playlist_uri"]
        if not s.get("title"):
            s["title"] = pick.get("name", "")
        s["_pick_label"] = str(pick.get("name", "?"))
        log(f"[run_shortcut] garage_pick({pick.get('pick_date')}) -> \"{pick.get('name')}\" ({s['uri']})")
    if resolve.get("newest_playlist"):
        raise RuntimeError("resolver newest_playlist unsupported in engine (no tile uses it; port on first need)")
    if resolve.get("group_of"):
        # Target room's FULL live group, coordinator first (never silently ungroup).
        anchor = resolve["group_of"]
        rooms = [anchor]
        try:
            for g in (_fresh_groups_snapshot(devices) or []):
                if anchor in (g.get("members") or []):
                    rooms = [g["coordinator"]] + [m for m in g["members"] if m != g["coordinator"]]
                    break
        except Exception as _ge:
            log(f"[run_shortcut] group_of({anchor}) live lookup failed ({_ge}); using the room alone")
        s["rooms"] = rooms
        log(f"[run_shortcut] group_of({anchor}) -> [{', '.join(rooms)}]")
    if s.get("action") == "replace_queue" and not s.get("room") and s.get("rooms"):
        s["room"] = s["rooms"][0]
    return [s]

def _sc_child(payload, parent_cmd, sc_id):
    """Run one expanded step in-process. Returns execute_command's result dict
    (success/message) -- the child records its own command_results entry."""
    p = dict(payload)
    p.pop("_pick_label", None)
    p["cmd_ts"] = parent_cmd.get("cmd_ts") or now_iso()   # Rule 22 lineage: children share the parent's stamp
    p["shortcut_id"] = sc_id                                # provenance breadcrumb (page parity)
    if parent_cmd.get("target_client_id"):                  # a targeted parent keeps its children on this machine
        p["target_client_id"] = parent_cmd["target_client_id"]
    r = execute_command(p, source=f"shortcut:{sc_id}")
    if not isinstance(r, dict):
        return {"success": False, "message": "no result (command skipped or not addressed to this machine)"}
    return r

def _sc_short_room(name):
    return re.sub(r"^Main ", "", str(name))

def _sc_publish_result(res):
    """Queue one tile verdict for the page (urgent: it is the answer to a tap).
    v2.76: verdicts ALSO ride as a list, sc_results, because two can now share one
    push -- a held "Pause all rooms" finishes 0.2 s after the tile before it, inside
    the urgent debounce, and the flat sc_* keys of a bundle hold only the latest.
    Pages older than p3.61 read the flat keys; p3.61+ reads the list. Never raises."""
    try:
        if not ntfy_ui_topic:
            return
        with _sse_bundle_lock:
            lst = _sse_bundle.setdefault("sc_results", [])
            lst.append(dict(res))
            del lst[:-4]   # body budget: at most 4 verdicts in one push (newest kept)
        publish_ui_event("shortcut_result", res, urgent=True)
    except Exception as e:
        log(f"[run_shortcut] verdict publish failed: {e}")

def _sc_skip_held(h, why, by_label=None, too_old=False):
    """A held tap that will NOT run: record its parent result and answer its page.
    Replaced by a newer tap = status ok + skipped (the user changed their mind; no
    error row, no red toast). Held past _SC_HOLD_MAX_S = a real failure (error +
    post_error): the tile before it took far too long. Never raises."""
    try:
        cmd, tile = h.get("cmd") or {}, h.get("tile") or {}
        sc_id = tile.get("id", "?")
        label = tile.get("label", sc_id)
        origin = str(cmd.get("origin") or "unknown")[:40]
        waited = round(time.time() - h.get("held_at", time.time()), 1)
        message = f"\"{label}\" not run ({why}; held {waited}s)"
        log(f"{_LTW_MARKER} SKIP {message} origin={origin} cmd_ts={cmd.get('cmd_ts')}")
        record_command_result(
            action="run_shortcut", success=not too_old, message=message, cmd_ts=cmd.get("cmd_ts"), detail=sc_id,
            shortcut={"shortcut_id": sc_id, "label": label, "origin": origin, "steps": [], "rooms_played": [],
                      "elapsed_s": 0, "stale_data": bool(h.get("stale")),
                      "skipped": "held_too_long" if too_old else "superseded", "superseded_by": by_label, "held_s": waited},
        )
        _sc_publish_result({
            "sc_id": sc_id, "sc_label": label, "sc_success": False, "sc_skipped": True, "sc_rooms_played": [],
            "sc_skip_reason": "held_too_long" if too_old else "superseded",
            "sc_message": message[:300], "sc_cmd_ts": cmd.get("cmd_ts", ""), "sc_origin": origin,
        })
        if too_old:
            post_error(f"run_shortcut {sc_id} dropped: {message}", context=f"origin={origin} cmd_ts={cmd.get('cmd_ts')}", module="shortcuts")
            publish_ui_event("command_error", {"cmd_action": "run_shortcut", "cmd_message": message[:200],
                                               "cmd_err_ts": cmd.get("cmd_ts") or now_iso()}, urgent=True)
    except Exception as e:
        log(f"{_LTW_MARKER} skip bookkeeping failed (benign): {e}")

def _sc_handoff(done_tile, marker=None):
    """[last-tap-wins v2.76] Runs exactly once when a tile worker ends (from its
    finally): start the tile held behind it, or release the running marker.
    Only the worker that OWNS the marker may hand over -- if the marker was declared
    dead (_SC_RUN_TTL_S) and another worker took it meanwhile, this one leaves the
    marker and the held slot alone (they belong to that worker's own handoff)."""
    global _sc_running, _sc_held
    nxt, dropped, next_marker = None, None, None
    done_label = (done_tile or {}).get("label", (done_tile or {}).get("id", "?"))
    with _sc_lock:
        mine = (_sc_running is marker) if marker is not None else bool(_sc_running and _sc_running.get("id") == (done_tile or {}).get("id"))
        if not mine:
            log(f"{_LTW_MARKER} \"{done_label}\" ended but no longer owns the running marker -- nothing handed over")
            return
        held, _sc_held = _sc_held, None
        if held and (time.time() - held.get("held_at", 0)) <= _SC_HOLD_MAX_S:
            nxt = held
            next_marker = {"id": nxt["tile"].get("id", "?"), "label": nxt["tile"].get("label", nxt["tile"].get("id", "?")), "started_at": time.time()}
            _sc_running = next_marker
        else:
            dropped = held
            _sc_running = None
    if dropped:
        _sc_skip_held(dropped, f"held longer than {_SC_HOLD_MAX_S}s behind \"{done_label}\"", too_old=True)
    if nxt:
        waited = round(time.time() - nxt.get("held_at", time.time()), 1)
        log(f"{_LTW_MARKER} \"{done_label}\" ended -- running held \"{next_marker['label']}\" now (held {waited}s) cmd_ts={nxt['cmd'].get('cmd_ts')}")
        try:
            threading.Thread(target=_sc_worker, args=(nxt["cmd"], nxt["tile"], nxt["data"], nxt["stale"], next_marker),
                             daemon=True, name=f"shortcut-{next_marker['id']}").start()
        except Exception as e:
            log(f"{_LTW_MARKER} could not start the held tile ({e}) -- releasing the marker")
            with _sc_lock:
                if _sc_running is next_marker:
                    _sc_running = None
            _sc_skip_held(nxt, f"worker thread could not start: {str(e)[:80]}", too_old=True)

def _sc_worker(cmd, tile, data, stale, marker=None):
    """Thread entry for one tile run. v2.76: the run itself lives in _sc_run_one;
    this wrapper guarantees the handoff (start the held tile / release the running
    marker) in a finally, so a crash in the run's bookkeeping can never leave the
    engine stuck "running" until the 180 s TTL."""
    try:
        _sc_run_one(cmd, tile, data, stale)
    except Exception as e:
        log(f"[run_shortcut] worker crashed outside the step loop ({(tile or {}).get('id', '?')}): {e}")
        try:
            post_error(f"run_shortcut {(tile or {}).get('id', '?')} worker crashed: {str(e)[:200]}",
                       context=f"origin={(cmd or {}).get('origin')} cmd_ts={(cmd or {}).get('cmd_ts')}", module="shortcuts")
        except Exception:
            pass
    finally:
        _sc_handoff(tile, marker)

def _sc_run_one(cmd, tile, data, stale):
    """The run itself. Mirrors runShortcut step-for-step; stops at first failure;
    records the PARENT command_results entry at completion; publishes SSE
    shortcut_result (urgent since v2.76); schedules the debounced heartbeat (the
    confirmation path every tile already uses). The running marker is released by
    the caller (_sc_worker -> _sc_handoff), not here."""
    sc_id   = tile.get("id", "?")
    label   = tile.get("label", sc_id)
    origin  = str(cmd.get("origin") or "unknown")[:40]
    steps   = tile.get("steps") or []
    t0      = time.time()
    step_log, rooms_played, group_rooms = [], [], []
    ok_steps = 0
    status, fail_msg = "ok", ""
    inherit = tile.get("inherit_volume") is not False
    vol_defaults, vol_fallback = {}, 18
    try:
        d = (data or {}).get("defaults") or {}
        vol_defaults = d.get("volume_by_room") or {}
        vol_fallback = int(d.get("volume_fallback") or 18)
    except Exception:
        pass
    # D10: rooms with an explicit set_volume step keep it (= deliberate override);
    # an each_room volume loop covers everything.
    explicit_vol_rooms, vol_covers_all = set(), False
    for st0 in steps:
        if st0.get("action") != "set_volume":
            continue
        if (st0.get("resolve") or {}).get("each_room"):
            vol_covers_all = True
        if st0.get("room"):
            explicit_vol_rooms.add(st0["room"])
    vol_injected = set()

    def _inherit_for(rooms, why):
        """D10/D11 + D6: set_volume(default) for each named room not yet handled."""
        nonlocal ok_steps
        for rm in rooms:
            if not rm or vol_covers_all or rm in explicit_vol_rooms or rm in vol_injected:
                continue
            vol = vol_defaults.get(rm, vol_fallback)
            src = "room default" if rm in vol_defaults else "fallback"
            log(f"[run_shortcut] D10 inherit ({why}): set_volume {rm} -> {vol} ({src})")
            r = _sc_child({"action": "set_volume", "room": rm, "volume": vol, "inherited_default": True}, cmd, sc_id)
            step_log.append({"action": "set_volume", "status": "ok" if r.get("success") else "error", "message": r.get("message", "")})
            if not r.get("success"):
                raise RuntimeError(f"inherited set_volume -> {rm}: {r.get('message')}")
            ok_steps += 1
            vol_injected.add(rm)
            # v2.73 R8: no pacing gap for volume sends (the gap stays for play-class sends)

    try:
        log(f"[run_shortcut] ===== RUN \"{label}\" ({sc_id}) origin={origin} steps={len(steps)} file v{(data or {}).get('version','?')}{' STALE-FILE' if stale else ''}{' inherit_volume=false' if not inherit else ''} =====")
        devices = current_devices_by_name
        last_sync = None   # v2.73: the last sync_rooms step's reconcile facts (converged?)
        for i, step in enumerate(steps):
            payloads = _sc_expand_step(step, cmd, devices, data)
            log(f"[run_shortcut] step {i+1}/{len(steps)} ({step.get('action')}) -> {len(payloads)} send(s)")
            for _pi, p in enumerate(payloads):
                act = str(p.get("action", ""))
                is_play = act.startswith("play") or act == "replace_queue"
                targets = p.get("rooms") or ([p["room"]] if p.get("room") else [])
                if p.get("_noop"):
                    # R8: an each_room+pause with nothing playing -- ok without a send
                    step_log.append({"action": act, "status": "ok", "message": f"no-op ({p['_noop']})"})
                    log(f"[run_shortcut] step {i+1}/{len(steps)} {act} -> ok (no-op: {p['_noop']})")
                    ok_steps += 1
                    continue
                if inherit and is_play:
                    # D6: a preceding sync_rooms formed a group -> every member gets its
                    # default, not only the lead room the play step names.
                    _inherit_for(list(group_rooms) + [t for t in targets if t not in group_rooms], "play-class step")
                r = _sc_child(p, cmd, sc_id)
                pick = p.get("_pick_label")
                msg = r.get("message", "")
                step_log.append({"action": act, "status": "ok" if r.get("success") else "error", "message": msg})
                log(f"[run_shortcut] step {i+1}/{len(steps)} {act}{' [' + pick + ']' if pick else ''} -> {'ok' if r.get('success') else 'ERROR'} ({msg})")
                if not r.get("success"):
                    raise RuntimeError(f"step {i+1}/{len(steps)} {act}: {msg}")
                ok_steps += 1
                if is_play:
                    for rm in targets:
                        if rm and rm not in rooms_played:
                            rooms_played.append(rm)
                if act == "sync_rooms":
                    for rm in (p.get("rooms") or []):
                        if rm and rm not in group_rooms:
                            group_rooms.append(rm)
                    try:
                        last_sync = (r.get("data") or {}).get("reconcile")
                    except Exception:
                        last_sync = None
                # v2.73 R8: pacing gap only after play-class and regroup sends; volume /
                # pause sends go back-to-back (13 x 0.4 s was ~5 s of Pause-all's 5.6 s).
                # v2.76: no gap after the run's LAST send -- there is nothing left to pace,
                # and it held the verdict back 0.4 s. Kept when a tile is held behind this
                # one: its first send follows straight away and still gets the spacing.
                _last_send = (i == len(steps) - 1) and (_pi == len(payloads) - 1)
                if (is_play or act == "sync_rooms") and (not _last_send or _sc_held is not None):
                    time.sleep(_SC_STEP_GAP_S)
            delay = step.get("delay_after_ms")
            if delay and i < len(steps) - 1:
                # v2.73 R4/R7: the page-era settle sleep (6 s after every regroup) is
                # honoured ONLY when the reconciler could not verify membership; a
                # verified (or no-op) regroup needs no blind wait (Garage Burn x3 paid
                # 6 s each for "already solo, no-op").
                if step.get("action") == "sync_rooms" and isinstance(last_sync, dict) and last_sync.get("converged"):
                    log(f"[run_shortcut] skipping {int(delay)}ms settle: reconcile verified membership (changed={last_sync.get('changed')}, settle={last_sync.get('settle_s')}s)")
                else:
                    log(f"[run_shortcut] waiting {int(delay)}ms before next step (settle; reconcile not verified)")
                    time.sleep(max(0, int(delay)) / 1000.0)
    except Exception as e:
        status, fail_msg = "error", str(e)[:300]

    elapsed = round(time.time() - t0, 1)
    # rooms_played = formed group (coordinator first, as the tile lists it) + play-step rooms
    footprint = list(group_rooms) + [r for r in rooms_played if r not in group_rooms]
    parts = []
    for e in step_log:
        parts.append(f"{e['action']} {'ok' if e['status']=='ok' else 'ERR'}")
    summary = f"{ok_steps}/{ok_steps if status=='ok' else ok_steps+1} ok . " + " . ".join(parts) if parts else "0 steps"
    if status == "ok":
        message = f"\"{label}\" ok in {elapsed}s -> {' + '.join(_sc_short_room(r) for r in footprint) or 'no rooms'} . {summary}"
        log(f"[run_shortcut] ===== DONE \"{label}\" {elapsed}s rooms_played={footprint} =====")
    else:
        message = f"\"{label}\" FAILED after {ok_steps} ok step(s) ({elapsed}s): {fail_msg}"
        log(f"[run_shortcut] ===== FAILED \"{label}\": {fail_msg} =====")
        post_error(f"run_shortcut {sc_id} failed: {fail_msg}", context=f"origin={origin} ok_steps={ok_steps} steps={json.dumps(step_log)[:300]}", module="shortcuts")
    # Parent entry AT COMPLETION (ledger reconciles on cmd_ts + action='run_shortcut').
    record_command_result(
        action="run_shortcut", success=(status == "ok"), message=message, cmd_ts=cmd.get("cmd_ts"),
        detail=sc_id,
        shortcut={"shortcut_id": sc_id, "label": label, "origin": origin, "steps": step_log,
                  "rooms_played": footprint, "elapsed_s": elapsed, "stale_data": bool(stale)},
    )
    try:
        # v2.76: the verdict is the answer to a tap -- urgent, and listed in sc_results
        _sc_publish_result({
            "sc_id": sc_id, "sc_label": label, "sc_success": status == "ok", "sc_rooms_played": footprint,
            "sc_message": message[:300], "sc_cmd_ts": cmd.get("cmd_ts", ""), "sc_origin": origin,
        })
        publish_ui_event("status_update", {})
        if status != "ok":
            publish_ui_event("command_error", {"cmd_action": "run_shortcut", "cmd_message": message[:200], "cmd_err_ts": cmd.get("cmd_ts") or now_iso()}, urgent=True)
    except Exception as _se:
        log(f"[run_shortcut] SSE publish failed: {_se}")
    try:
        _schedule_debounced_heartbeat("run_shortcut")
    except Exception as _de:
        log(f"[run_shortcut] debounce-hb scheduling failed: {_de}")

def _sc_menu_ids(data):
    try:
        return [t.get("id") for t in (data or {}).get("shortcuts", []) if t.get("id")]
    except Exception:
        return []

# --- [fast-status v2.77] THE ANSWER TO A TAP CARRIES THE GROUP'S STATE (Andrew 2026-12-16) ---
# WHY: after a play tap the speaker was confirmed PLAYING in ~4 s, but the page heard
# "playing" 9-20 s after the tap (it waited for the next 15-s poll plus the 3 s / 15 s
# bundler), and the queue never travelled on the live channel at all: it went into
# state-{house}.json and the page read that file 20 and 100 s later (2026-12-16 07:21 PT,
# Trio 64 in the Living Room: queue loaded at 2 s, PLAYING at 4 s, "Playing" on the page at
# 9 s, queue line at about 100 s).
# WHAT: when a play or queue verb has run -- after the v2.73 play-start check for a play
# verb, straight after the verb for a queue-only one -- execute_command() calls
# _fast_after_command(): ONE fresh read of that ONE group (transport, members, track, and
# the state file's own queue_summary entry through _build_queue_summary) is kept in
# _fast_reads and an URGENT live message is queued (event "fast_status"; the existing
# [sse-urgent v2.76] path: flush in 0.4 s, <= 6 a minute, 429 backoff and the quiet-hours
# gate unchanged). _sse_do_flush() then does two things with the reads it holds:
#   1. OVERLAY: the message's ordinary fields (groups, rooms_playing, rooms_paused,
#      now_playing_tracks) are corrected with every read the poll has not caught up with
#      (read time later than the moment the current poll snapshot BEGAN), so even a page
#      that knows nothing about `fast` shows "Playing" sooner.
#   2. ATTACH: `fast` = {v, boot_id, groups:{coordinator: entry}} with every read younger
#      than _FAST_TTL_S -- so the next ordinary messages carry spare copies for free -- cut
#      to fit _FAST_BODY_MAX bytes (the message service turns a 4096-byte body into an
#      attachment the page cannot read).
#   The overlay runs BEFORE the live-history rows are attached (their trim ladder then
#   counts the corrected fields) and the attach runs AFTER them (`fast` is cut first).
# RULE 27: the message carries STATE, not an event. Any copy may be lost; a later read, the
# poll or the state file corrects it; the same entry applied twice changes nothing. The
# state file stays the record: nothing here writes it or changes when it is pushed.
# NOT TOUCHED: room_state, _last_ui_track, post_history (the poller alone decides what a
# play is), heartbeats, webhook posts, the relay payload. The poller still announces the
# track itself at its next cycle, exactly as before; that message existed already.
# FOLLOW-UPS (bounded, Rule 11): only when a read is not final ("settling": the queue of a
# just-loaded album/playlist may still be unpacking, a stream is still TRANSITIONING, or
# the title is not known yet) the group is read again 2.5 s later, and once more 5 s after
# that if still unsettled; the second follow-up is the last whatever it finds.
# COST: at most _FAST_MAX_MSGS_PER_TAP (3) messages are ASKED FOR per tap, counted per
# cmd_ts -- a tile's steps all carry the tile's cmd_ts, so a tile with several play steps
# shares the same three. A read made after the three are used is still kept: it rides the
# next live message as a spare copy (the tile's own verdict, usually) and costs nothing.
# Nothing is ever sent from the 15-s poll.
# DISCARD: a held read must never outlive what it describes.
#   * a play/queue verb arriving drops the held reads (and pending follow-ups) that share
#     a room with the rooms it names -- it may regroup them, and it makes its own read when
#     it has run; with no room named it drops them all;
#   * the keep-list (volume, mute, repeat, read-only verbs, the tile wrapper) changes
#     nothing a read asserts and drops nothing;
#   * every other command (pause, resume, stop, next, previous, grouping, shuffle, anything
#     unknown) drops every held read and follow-up the moment it arrives: the overlay must
#     never claim "playing" over a pause it knows about.
#   A read also expires by the clock (_FAST_TTL_S).
# LOG LINES here avoid the words the error ring listens for (see _ERROR_KEYWORDS) and never
# quote a song title: a tap that worked must not raise an alert.
# CONTRACT (frozen, the page half is built from it): work/fixplan_20261216/fastplay/CONTRACT.md
_FAST_MARKER = "[fast-status v2.77]"
_FAST_V = 1
_FAST_PLAY_ACTIONS  = ("play_spotify_uri", "play_album", "play_next", "play_uri", "play_radio",
                       "replace_queue", "search_and_play")
_FAST_QUEUE_ACTIONS = ("add_to_queue", "queue", "queue_next", "search_and_queue",
                       "truncate_queue", "clear_queue")
_FAST_KEEP_ACTIONS  = frozenset((
    "set_volume", "volume", "volume_up", "volume_down", "get_volume", "toggle_mute",
    "cycle_repeat", "set_repeat", "get_state", "get_status", "get_logs", "get_queue",
    "get_services", "search", "push_now", "flush", "update_check", "run_extract",
    "run_shortcut"))          # run_shortcut: the tile itself touches nothing; its steps are judged one by one
_FAST_TTL_S              = 30.0        # a read rides along (spare copies) and may correct a message this long at most
_FAST_FOLLOWUP_DELAYS_S  = (2.5, 5.0)  # follow-up 1 after the first read, follow-up 2 after follow-up 1
_FAST_BODY_MAX           = 3800        # whole live-message body, bytes (the cliff is 4096; v2.76 guard sits at 3900)
_FAST_UPCOMING_CUTS      = (5, 3, 1, 0)
_FAST_READ_SLOW_S        = 1.5         # transport answer slower than this = speaker in trouble: read nothing more
_FAST_LOAD_RECENT_S      = 12.0        # "a container was loaded moments ago" window
_FAST_LOAD_YOUNG_S       = {"playlist": 6.0}   # a count this young is not trusted yet (playlists can be long)
_FAST_LOAD_YOUNG_DEFAULT_S = 1.5       # ...albums and everything else
_FAST_NP_TOLD_S          = 20.0        # do not announce the same track twice inside one poll's reach
_FAST_FOLLOWUP_URGENT_RESERVE = 2      # a follow-up leaves this many urgent sends/min free for errors and tile verdicts
_FAST_MAX_MSGS_PER_TAP   = 3           # first read + two follow-ups; shared by every step of one tile (same cmd_ts)
_FAST_TAP_MEMORY_S       = 120.0       # how long a tap's count is remembered (Rule 11)
_FAST_EMPTY_QUEUE = {"provenance_label": None, "container_type": None, "container_uri": None, "loaded_at": None,
                     "track_count": 0, "current_pos": 0, "upcoming": [], "sources": [], "may_grow": False}
_FAST_STREAM_PREFIXES = ("x-rincon-mp3radio:", "x-sonosapi-stream:", "x-sonosapi-radio:",
                         "x-rincon-stream:", "aac://", "x-sonosapi-hls:")   # get_track_info's own list
_FAST_JUNK_TITLES = ("ZPSTR_CONNECTING", "ZPSTR_BUFFERING", "NOT_IMPLEMENTED", "X-SONOSAPI-STREAM:")
_fast_lock    = threading.RLock()      # guards the four structures below (reads run on command, tile and timer threads)
_fast_reads   = {}                     # coordinator -> {"coord","members","state","np","entry","at","count","unsettled","sent"}
_fast_chains  = {}                     # coordinator -> {"token","timer","n","ctx","prev_count"}: ONE pending follow-up
_fast_np_told = {}                     # coordinator -> (track key, epoch) a fast read already announced
_fast_taps    = {}                     # tap key (cmd_ts) -> [messages asked for, first epoch]
_fast_tap_n   = 0                      # names a command that carried no cmd_ts
_fast_seq     = 0                      # counts reads since start (fast.groups[..].seq)
_fast_token   = 0                      # identifies one follow-up chain
_poll_snapshot_started_ts = 0.0        # epoch at which the CURRENT _poll_snapshot began reading the speakers

def _fast_discard(why, rooms=None):
    """Drop held reads and cancel their pending follow-ups: all of them, or with `rooms`
    only those whose group shares a room with `rooms`. Never raises."""
    try:
        want = set(rooms) if rooms else None
        gone_reads, gone_chains = [], []
        with _fast_lock:
            for k in list(_fast_reads.keys()):
                if want is None or k in want or (set(_fast_reads[k].get("members") or []) & want):
                    del _fast_reads[k]
                    gone_reads.append(k)
            for k in list(_fast_chains.keys()):
                ch = _fast_chains[k]
                if want is None or k in want or (set(ch.get("members") or []) & want):
                    try:
                        if ch.get("timer"):
                            ch["timer"].cancel()
                    except Exception:
                        pass
                    del _fast_chains[k]
                    gone_chains.append(k)
        if gone_reads or gone_chains:
            log(f"{_FAST_MARKER} discarded {len(gone_reads)} held read(s) {gone_reads} and "
                f"{len(gone_chains)} pending follow-up(s) {gone_chains}: {why}")
    except Exception as e:
        log(f"{_FAST_MARKER} discard did not complete (benign): {e}")

def _fast_cmd_rooms(cmd):
    """The rooms a command names (rooms list, rooms string or room), as a list of str."""
    rooms = cmd.get("rooms") or []
    if isinstance(rooms, str):
        rooms = [rooms]
    if not rooms and cmd.get("room"):
        rooms = [cmd.get("room")]
    return [r for r in rooms if isinstance(r, str) and r]

def _fast_on_command(action, cmd):
    """Called by execute_command the moment a command addressed to this machine starts.
    See DISCARD in the block comment. Never raises."""
    try:
        if action in _FAST_KEEP_ACTIONS:
            return
        if action in _FAST_PLAY_ACTIONS or action in _FAST_QUEUE_ACTIONS:
            rooms = _fast_cmd_rooms(cmd)
            _fast_discard(f"'{action}' arrived for {rooms if rooms else 'no named room'}", rooms=(rooms or None))
            return
        _fast_discard(f"'{action}' arrived")
    except Exception as e:
        log(f"{_FAST_MARKER} on-command step did not complete (benign): {e}")

def _fast_tap_key(cmd):
    """What counts as one tap: the command's cmd_ts (a tile's steps share the tile's), or
    a name of its own for a command that carries none."""
    global _fast_tap_n
    ts = cmd.get("cmd_ts")
    if isinstance(ts, str) and ts:
        return ts
    with _fast_lock:
        _fast_tap_n += 1
        return f"#{_fast_tap_n}"

def _fast_budget(tap, take=True):
    """How many messages this tap could still ask for BEFORE this call; take=True uses one
    when any is left. Old taps are forgotten after _FAST_TAP_MEMORY_S (Rule 11)."""
    now = time.time()
    with _fast_lock:
        for k in [k for k, v in _fast_taps.items() if now - v[1] > _FAST_TAP_MEMORY_S]:
            del _fast_taps[k]
        rec = _fast_taps.setdefault(tap, [0, now])
        left = _FAST_MAX_MSGS_PER_TAP - rec[0]
        if take and left > 0:
            rec[0] += 1
        return left

def _fast_recent_container(cname):
    """(age_s, type) of the youngest album/playlist this program loaded into, or added to,
    cname's queue inside _FAST_LOAD_RECENT_S; (None, "") when there is none. Reads the two
    bookkeeping dicts directly (their getters prune and write files). Never raises."""
    try:
        now, best = time.time(), (None, "")
        p = queue_provenance.get(cname) or {}
        if p.get("type") and p.get("type") not in ("track", "tracks", "station", "radio", "stream"):
            age = now - float(p.get("loaded_at") or 0)
            if 0 <= age <= _FAST_LOAD_RECENT_S:
                best = (age, str(p.get("type")))
        rec = queue_sources.get(cname) or {}
        ents = rec.get("entries") or []
        if ents and ents[-1].get("type") not in ("track", "tracks", "", None):
            age = now - float(rec.get("updated_at") or 0)
            if 0 <= age <= _FAST_LOAD_RECENT_S and (best[0] is None or age < best[0]):
                best = (age, str(ents[-1].get("type")))
        return best
    except Exception as e:
        log(f"{_FAST_MARKER} load-age lookup did not complete (benign): {e}")
        return (None, "")

def _fast_track(coord):
    """One GetPositionInfo -> (np, queue position, service, uri). np is {"title","artist",
    "album","service","uri"} or None when no title is known. A LIGHT mirror of
    get_track_info(): same junk-title filter, same play_next metadata cache, same synthetic
    radio titles -- and none of its side effects (failure counters, offline marks, container
    sanitising, DIDL dumps), because this runs on the command thread while the poller owns
    those. The rare titles only get_track_info's DIDL passes can recover come out as np=None
    here ("settling"); a follow-up or the poller's own now_playing fills them in. Raises on
    a failed read (the caller logs it)."""
    info = coord.get_current_track_info() or {}
    def _s(v):
        return v.strip() if isinstance(v, str) else ""
    title, artist, album = _s(info.get("title")), _s(info.get("artist")), _s(info.get("album"))
    uri = info.get("uri") if isinstance(info.get("uri"), str) else ""
    metadata = info.get("metadata") if isinstance(info.get("metadata"), str) else ""
    if title.upper() in _FAST_JUNK_TITLES:
        title = ""
    if metadata and (not title or not artist or not album):
        # get_track_info Phase 1: the speaker's own DIDL often holds what SoCo left blank
        from html import unescape as _unesc
        for _src in (metadata, _unesc(metadata)):
            if not title:
                _m = re.search(r'<dc:title>([^<]+)</dc:title>', _src)
                title = _m.group(1).strip() if _m else ""
                if title.upper() in _FAST_JUNK_TITLES:
                    title = ""
            if not artist:
                _m = re.search(r'<dc:creator>([^<]+)</dc:creator>', _src)
                artist = _m.group(1).strip() if _m else ""
            if not album:
                _m = re.search(r'<upnp:album>([^<]+)</upnp:album>', _src)
                album = _m.group(1).strip() if _m else ""
            if title and artist:
                break
    cached = _uri_metadata_cache.get(uri) if uri else None
    if cached and (not title or not artist) and (time.time() - cached.get("ts", 0)) < 4 * 3600:
        title = title or _s(cached.get("title"))          # get_track_info Phase 3 (play_next cache)
        artist = artist or _s(cached.get("artist"))
        album = album or _s(cached.get("album"))
    if not title and any(uri.lower().startswith(p) for p in _FAST_STREAM_PREFIXES):
        _ul = uri.lower()
        title = "KCRW Eclectic 24" if "kcrw" in _ul else ("KEXP" if "kexp" in _ul else "Radio Stream")
    try:
        pos = int(info.get("playlist_position", 0) or 0)
    except Exception:
        pos = 0
    service = detect_service(uri, metadata) or ""
    np = {"title": title, "artist": artist, "album": album, "service": service, "uri": uri} if title else None
    return np, pos, service, uri

def _fast_queue(cname, state, title, service):
    """The state file's queue_summary entry for ONE group, read now, or None when the queue
    could not be read ("unknown" -- the page keeps what it has). Built by the SAME function
    that writes the file (_build_queue_summary) so the two can never differ in shape. Two
    differences, both stated in the contract: a stopped group with nothing queued has no
    entry in the file and gets an explicit empty one here (so Clear queue can replace an
    older entry), and a stream's label comes from the track just read (the file takes it
    from room_state, which the poller has not updated yet at this moment)."""
    if cname not in current_devices_by_name:
        return None
    errs = []
    out = _build_queue_summary(groups=[{"coordinator": cname, "state": state}], errors=errs)
    if errs:
        return None
    if cname not in out:
        return dict(_FAST_EMPTY_QUEUE, upcoming=[], sources=[])
    q = dict(out[cname])
    if q.get("stream") and q.get("stream_label") not in ("Apple Music session", "TV / line-in"):
        q["stream_label"] = title or service or "stream"
    return q

def _fast_read(dev, ctx, followup=0, prev_count=None):
    """Read one group now. Returns a record for _fast_reads, or None when there is nothing
    trustworthy to say (speaker did not answer, or it is on TV / line-in). The entry's
    `settling` is set by the caller. Never raises."""
    global _fast_seq
    t0 = time.time()
    try:
        _recon_clear_cache(dev)                     # SoCo caches group membership for 5 s; a regroup may be younger
        try:
            _g = dev.group
            coord = _g.coordinator if _g and _g.coordinator else dev
        except Exception as ce:
            log(f"{_FAST_MARKER} {getattr(dev, 'player_name', '?')}: group read did not succeed ({ce}); reading the room itself")
            coord = dev
        cname = coord.player_name
        # room -> the room that leads its group, for the WHOLE house, from the household read
        # the line above just made (SoCo keeps it for 5 s, so this asks no speaker again).
        # Only _fast_overlay uses it: when this group took the lead room of another group,
        # the rooms left behind are named with their real new lead instead of a guess.
        topo = {}
        try:
            for _zg in coord.all_groups:
                _zc = _zg.coordinator
                if _zc is None:
                    continue
                for _zm in _zg.members:
                    if getattr(_zm, "is_visible", True):
                        topo[_zm.player_name] = _zc.player_name
        except Exception as ze:
            topo = {}
            log(f"{_FAST_MARKER} {cname}: whole-house group read did not succeed ({ze}); rooms left behind by a "
                f"speaker change keep a guessed lead room until the next poll")
        age, ctype = _fast_recent_container(cname)
        size_early = None
        if followup == 0 and age is not None:
            try:
                size_early = int(coord.queue_size)  # first of two counts: unpacking shows as a difference
            except Exception:
                size_early = None
        t_read = time.time()
        state = _recon_transport(coord)
        if state.startswith("UNREADABLE") or (time.time() - t_read) > _FAST_READ_SLOW_S:
            log(f"{_FAST_MARKER} {cname}: transport read {state} in {int((time.time() - t_read) * 1000)} ms "
                f"-- nothing sent, the poll and the state file describe this group")
            return None
        try:
            members = sorted(set(m.player_name for m in coord.group.members if getattr(m, "is_visible", True)) | {cname})
        except Exception as ge:
            log(f"{_FAST_MARKER} {cname}: member read did not succeed ({ge}); reporting the coordinator alone")
            members = [cname]
        np, pos, service, uri = None, 0, "", ""
        try:
            np, pos, service, uri = _fast_track(coord)
        except Exception as te:
            log(f"{_FAST_MARKER} {cname}: track read did not succeed ({te}); np unknown")
        if state == "PLAYING" and uri.startswith(("x-sonos-htastream:", "x-rincon-stream:")):
            log(f"{_FAST_MARKER} {cname}: TV / line-in is on -- nothing sent (the poll describes it)")
            return None
        title = (np or {}).get("title", "")
        if state not in ("PLAYING", "TRANSITIONING"):
            np = None                               # contract: np is null when nothing is playing
        if (time.time() - t_read) > _FAST_READ_SLOW_S:
            log(f"{_FAST_MARKER} {cname}: speaker slow ({int((time.time() - t_read) * 1000)} ms so far) -- queue not read")
            q = None
        else:
            q = _fast_queue(cname, state, title, service)
        count = q.get("track_count") if isinstance(q, dict) and "track_count" in q else None
        grow = False
        if count is not None:
            if followup == 0:
                if age is not None:
                    young = _FAST_LOAD_YOUNG_S.get(ctype, _FAST_LOAD_YOUNG_DEFAULT_S)
                    grow = (size_early is not None and size_early != count) or age < young
            else:
                grow = prev_count is not None and count != prev_count
            q["may_grow"] = bool(grow)
        pv = ctx.get("play_verified")
        if followup and pv is False and state == "PLAYING":
            pv = True                               # a stream that was still warming at the check is playing now
        unsettled = bool(grow) or state == "TRANSITIONING" or (state == "PLAYING" and np is None)
        with _fast_lock:
            _fast_seq += 1
            seq = _fast_seq
        t_cmd0, t_ver = ctx.get("t_cmd0"), ctx.get("t_verified")
        timing = {"cmd_ms": int((t_read - t_cmd0) * 1000) if t_cmd0 else None,
                  "confirm_ms": int((t_read - t_ver) * 1000) if t_ver else None}
        entry = {
            "as_of": datetime.fromtimestamp(t_read, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "as_of_ms": int(t_read * 1000),
            "seq": seq, "followup": int(followup), "settling": False,
            "action": ctx.get("action", ""), "cmd_ts": ctx.get("cmd_ts") or "",
            "shortcut_id": ctx.get("shortcut_id") or "",
            "state": state, "play_verified": pv, "members": members, "np": np, "queue": q,
            "timing": timing,                       # additive to contract v1: proof of the delay, first thing cut for size
        }
        _q_note = ("unknown" if q is None else
                   ("a stream" if q.get("stream") else
                    f"{q.get('track_count')} @{q.get('current_pos')} may_grow={q.get('may_grow')}"))
        log(f"{_FAST_MARKER} {cname}: read #{seq} ({'first' if not followup else 'follow-up ' + str(followup)}) after "
            f"{ctx.get('action', '?')} -- {state}, verified={pv}, members={len(members)}, np={'yes' if np else 'no'}, "
            f"queue {_q_note}; {timing['cmd_ms']} ms after the command arrived, "
            + (f"{timing['confirm_ms']} ms after play was confirmed" if timing['confirm_ms'] is not None
               else "no play confirmation to time from")
            + f"; the read took {int((time.time() - t0) * 1000)} ms")
        return {"coord": cname, "members": members, "state": state, "np": np, "entry": entry,
                "at": t_read, "count": count, "unsettled": unsettled, "sent": 0, "topo": topo}
    except Exception as e:
        log(f"{_FAST_MARKER} read did not complete after {ctx.get('action', '?')} ({e}) -- nothing sent")
        return None

def _fast_store(rec, own_token=None):
    """Keep `rec` as THE read for its group. A held read that shares a room with it described
    a group that no longer exists as read, so it goes, and so does its pending follow-up
    (unless that follow-up is the caller's own chain, `own_token`). Returns a fresh chain token."""
    global _fast_token
    with _fast_lock:
        ms = set(rec["members"])
        for k in list(_fast_reads.keys()):
            if k == rec["coord"] or (set(_fast_reads[k]["members"]) & ms):
                del _fast_reads[k]
        for k in list(_fast_chains.keys()):
            ch = _fast_chains[k]
            if ch.get("token") == own_token:
                continue
            if k == rec["coord"] or (set(ch.get("members") or [k]) & ms):
                try:
                    if ch.get("timer"):
                        ch["timer"].cancel()
                except Exception:
                    pass
                del _fast_chains[k]
                log(f"{_FAST_MARKER} {k}: pending follow-up {ch.get('n')} dropped -- a newer read of this group replaces it")
        _fast_reads[rec["coord"]] = rec
        _fast_token += 1
        return _fast_token

def _fast_publish(rec, urgent=True):
    """Queue the live message for one read: `now_playing` with today's flat keys when this
    is a track the page has not been told about (by the poller, or by a fast read inside
    _FAST_NP_TOLD_S), then `fast_status`. The `fast` object itself is attached at flush
    time from _fast_reads, never put in the bundle (so a 429 re-queue cannot resend an old
    copy as if it were new)."""
    cname, np = rec["coord"], rec["np"]
    if np and rec["state"] in ("PLAYING", "TRANSITIONING"):
        key = f"{np['title']}|{np['artist']}|{np['uri']}"
        with _fast_lock:
            told = _fast_np_told.get(cname)
            fresh = key != _last_ui_track.get(cname) and not (told and told[0] == key and (time.time() - told[1]) < _FAST_NP_TOLD_S)
            if fresh:
                _fast_np_told[cname] = (key, time.time())
        if fresh:
            publish_ui_event("now_playing", {"title": np["title"], "artist": np["artist"], "album": np["album"],
                                             "rooms": list(rec["members"]), "service": np["service"], "uri": np["uri"]})
    publish_ui_event("fast_status", {}, urgent=urgent)

def _fast_schedule_followup(cname, n, ctx, rec, token):
    """Arm follow-up read `n` (1 or 2) for this group. One pending follow-up per group."""
    delay = _FAST_FOLLOWUP_DELAYS_S[n - 1]
    t = threading.Timer(delay, _fast_followup, args=(cname, n, token))
    t.daemon = True
    with _fast_lock:
        _fast_chains[cname] = {"token": token, "timer": t, "n": n, "ctx": ctx,
                               "prev_count": rec.get("count"), "members": list(rec.get("members") or [cname])}
    t.start()
    log(f"{_FAST_MARKER} {cname}: not final yet -- follow-up {n} of at most {len(_FAST_FOLLOWUP_DELAYS_S)} in {delay:.1f}s")

def _fast_followup(cname, n, token):
    """Timer thread: read the group again and send what it is now. Dropped unsent when the
    chain was replaced or discarded meanwhile (also when that happens DURING this read)."""
    try:
        with _fast_lock:
            ch = _fast_chains.get(cname)
            if not ch or ch.get("token") != token:
                log(f"{_FAST_MARKER} {cname}: follow-up {n} dropped unsent (replaced or discarded since it was armed)")
                return
            ctx, prev_count = ch["ctx"], ch.get("prev_count")
        dev = current_devices_by_name.get(cname) or ctx.get("dev")
        rec = _fast_read(dev, ctx, followup=n, prev_count=prev_count) if dev is not None else None
        with _fast_lock:
            ch = _fast_chains.get(cname)
            if not ch or ch.get("token") != token:
                log(f"{_FAST_MARKER} {cname}: follow-up {n} dropped unsent (a command arrived while it was reading)")
                return
            del _fast_chains[cname]
        if rec is None:
            log(f"{_FAST_MARKER} {cname}: follow-up {n} read nothing -- chain ends, the state file settles it")
            return
        last = n >= len(_FAST_FOLLOWUP_DELAYS_S)
        left = _fast_budget(ctx.get("tap") or "?", take=True)
        again = bool(rec["unsettled"]) and not last and left >= 2
        rec["entry"]["settling"] = again
        _fast_store(rec, own_token=token)
        if again:
            _fast_schedule_followup(rec["coord"], n + 1, ctx, rec, token)
        if left < 1:
            log(f"{_FAST_MARKER} {rec['coord']}: follow-up {n} kept as a spare copy only -- this tap already asked for "
                f"{_FAST_MAX_MSGS_PER_TAP} messages; it rides the next live message")
            return
        # a follow-up is a refinement, not an answer: it goes urgent only while that leaves
        # room in the urgent budget for a real answer (error toast, tile verdict)
        _now = time.time()
        _recent = len([t for t in list(_sse_urgent_sends) if _now - t < 60.0])
        _urgent = _recent <= (SSE_URGENT_MAX_PER_MIN - 1 - _FAST_FOLLOWUP_URGENT_RESERVE)
        if not _urgent:
            log(f"{_FAST_MARKER} {cname}: follow-up {n} rides the normal schedule ({_recent} urgent sends in the last 60s)")
        _fast_publish(rec, urgent=_urgent)
        if not again:
            log(f"{_FAST_MARKER} {rec['coord']}: follow-ups done after {n}"
                f"{' (last allowed; count was still moving)' if (last and rec['unsettled']) else ''}")
    except Exception as e:
        log(f"{_FAST_MARKER} {cname}: follow-up {n} did not complete (benign, the state file settles it): {e}")

def _fast_after_command(cmd, action, result, devices, t_cmd0, t_verified, refused=False, regroup_failed=False):
    """execute_command's tail hook (after the v2.73 play-start check): see the block comment.
    Never raises; never changes `result`."""
    try:
        if not ntfy_ui_topic:
            return
        is_play, is_queue = action in _FAST_PLAY_ACTIONS, action in _FAST_QUEUE_ACTIONS
        if not (is_play or is_queue):
            return
        if regroup_failed:
            # group_first moved some speakers and then gave up: nothing held is certain any more
            _fast_discard(f"'{action}': the speaker change did not complete")
            return
        if refused:
            return                                  # music not found: no speaker was touched, held reads stay true
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        coord = None
        _cn = data.get("coordinator")               # queue verbs stamp the acting coordinator (v2.58 A7)
        if isinstance(_cn, str) and _cn in devices:
            coord = devices[_cn]
        if coord is None:
            coord, _rooms = _find_coordinator(cmd, devices)
        if coord is None:
            # a verb that chose its own room says which in its result
            _r0 = data.get("room") or ((data.get("rooms") or [None])[0] if isinstance(data.get("rooms"), list) else None)
            if isinstance(_r0, str) and _r0 in devices:
                coord = devices[_r0]
        if coord is None:
            log(f"{_FAST_MARKER} '{action}': no room resolved -- nothing read")
            return
        queue_only = (is_queue or bool(cmd.get("queue_only"))
                      or str(cmd.get("queue_mode", "play")).lower() in ("next", "end"))
        pv = None if queue_only else bool(data.get("play_verified"))
        ctx = {"action": action, "cmd_ts": cmd.get("cmd_ts") or "", "shortcut_id": cmd.get("shortcut_id") or "",
               "play_verified": pv, "t_cmd0": t_cmd0, "t_verified": (None if queue_only else t_verified), "dev": coord,
               "tap": _fast_tap_key(cmd)}
        rec = _fast_read(coord, ctx, followup=0)
        if rec is None:
            return
        left = _fast_budget(ctx["tap"], take=True)
        again = bool(rec["unsettled"]) and left >= 2    # one message for this read, one for its follow-up
        rec["entry"]["settling"] = again
        token = _fast_store(rec)
        if again:
            _fast_schedule_followup(rec["coord"], 1, ctx, rec, token)
        if left < 1:
            log(f"{_FAST_MARKER} {rec['coord']}: read kept as a spare copy only -- this tap already asked for "
                f"{_FAST_MAX_MSGS_PER_TAP} messages; it rides the next live message (a tile's verdict)")
            return
        _fast_publish(rec, urgent=True)
    except Exception as e:
        log(f"{_FAST_MARKER} skipped after '{action}' (benign, the state file still carries it): {e}")

def _fast_overlay(payload, recs):
    """Correct an outbound live message's ordinary fields with the group reads the poll has
    not caught up with (contract section 3.2). `recs` oldest first, so the newest read of a
    room has the last word. Only groups / rooms_playing / rooms_paused / now_playing_tracks."""
    for r in recs:
        c, mem, st = r["coord"], list(r["members"]), r["state"]
        ms = set(mem)
        topo = r.get("topo") or {}
        groups = []
        for g in payload.get("groups") or []:
            if g.get("coordinator") == c:
                continue
            _had = list(g.get("members") or [])
            _left = [m for m in _had if m not in ms]
            if not _left:
                continue                            # every room of that entry is in the group just read
            if len(_left) != len(_had):
                g = dict(g, members=_left)
                if g.get("coordinator") in ms:
                    # its lead room moved into the group just read. The SAME household read
                    # (topo) says which of the rooms left behind leads them now; without it
                    # (that read did not succeed, or the rooms scattered) the first one is
                    # named -- a guess, replaced by the next poll (15 s at most).
                    _leads = set(topo.get(m) for m in _left)
                    _lead = _leads.pop() if len(_leads) == 1 else None
                    g["coordinator"] = _lead if _lead in _left else _left[0]
            groups.append(g)
        groups.append({"coordinator": c, "members": mem, "state": st})
        groups.sort(key=lambda g: g.get("coordinator") or "")
        payload["groups"] = groups
        rp = [x for x in (payload.get("rooms_playing") or []) if x not in ms]
        if st == "PLAYING":
            rp += mem
        payload["rooms_playing"] = sorted(set(rp))
        pa = [x for x in (payload.get("rooms_paused") or []) if x not in ms]
        if st == "PAUSED_PLAYBACK":
            pa.append(c)
        payload["rooms_paused"] = sorted(set(pa))
        npt = [t for t in (payload.get("now_playing_tracks") or []) if not (set(t.get("rooms") or []) & ms)]
        if r["np"] and st in ("PLAYING", "TRANSITIONING"):
            npt.append({"title": r["np"]["title"], "artist": r["np"]["artist"], "album": r["np"]["album"],
                        "rooms": mem, "service": r["np"]["service"], "uri": r["np"]["uri"]})
        if npt:
            payload["now_playing_tracks"] = npt
        else:
            payload.pop("now_playing_tracks", None)

def _fast_attach(payload, recs):
    """Add payload["fast"] and cut it until the whole body fits _FAST_BODY_MAX (contract
    section 5, in that order; every cut is logged). `recs` oldest first."""
    def _sz():
        return len(json.dumps(payload).encode("utf-8"))
    base = _sz()
    if base > _FAST_BODY_MAX:
        log(f"{_FAST_MARKER} body is {base} B before `fast` (limit {_FAST_BODY_MAX}) -- sent without it, the page uses the state file")
        return
    groups = {}
    for r in recs:
        groups[r["coord"]] = json.loads(json.dumps(r["entry"]))   # private copy: the cuts below must not reach _fast_reads
    payload["fast"] = {"v": _FAST_V, "boot_id": int(_service_start_ts) if _service_start_ts else None, "groups": groups}
    first = _sz()
    if first <= _FAST_BODY_MAX:
        return
    def _queues():
        return [g["queue"] for g in groups.values() if isinstance(g.get("queue"), dict)]
    cuts = []
    def _fits(what):
        cuts.append(what)
        if _sz() <= _FAST_BODY_MAX:
            log(f"{_FAST_MARKER} cut to fit: {first} B -> {_sz()} B ({', '.join(cuts)})")
            return True
        return False
    for g in groups.values():
        g.pop("timing", None)
    if _fits("timing dropped"):
        return
    for cap in _FAST_UPCOMING_CUTS:
        for q in _queues():
            if isinstance(q.get("upcoming"), list) and len(q["upcoming"]) > cap:
                q["upcoming"] = q["upcoming"][:cap]
        if _fits(f"upcoming <= {cap}"):
            return
    for q in _queues():
        q.pop("sources", None)
    if _fits("sources dropped"):
        return
    for q in _queues():
        q.pop("container_uri", None)
    if _fits("container_uri dropped"):
        return
    for g in groups.values():
        g["np"] = None
    if _fits("np dropped"):
        return
    while len(groups) > 1:
        _oldest = next(iter(groups))                # insertion order = oldest read first
        del groups[_oldest]
        if _fits(f"older group {_oldest} dropped"):
            return
    del payload["fast"]
    log(f"{_FAST_MARKER} cut to fit: {first} B does not fit {_FAST_BODY_MAX} B even at the floor "
        f"({', '.join(cuts)}) -- sent without `fast`, the page uses the state file")

def _fast_flush_overlay(payload):
    """_sse_do_flush, step 1 of 2: called once the state snapshot is in the payload and
    BEFORE the live-history rows are attached -- a correction can add a now_playing_tracks
    entry of a few hundred bytes, and the rows' own trim ladder (SSE_BODY_BUDGET) must count
    it, or a busy house could be pushed past the 4096-byte cliff. Drops the reads that have
    expired, corrects the ordinary fields with the reads the poll has not caught up with
    (all four fields or none: the work is done on a copy), and returns the reads this
    message may carry, oldest first, for step 2. Never raises: a failure here must never
    cost the message it decorates."""
    try:
        payload.pop("fast", None)                   # a 429 re-queue may hand an old copy back through the bundle
        # The same re-queue hands back every key of the refused message. _sse_enrich_state has
        # just rewritten all the snapshot fields EXCEPT now_playing_tracks, which it sets only
        # when a room holds a track -- so when it set none, a copy still here is a leftover of
        # the refused message (possibly one this overlay wrote for a read that has expired) and
        # must not ride as if it were current. No publisher puts this key in the bundle itself.
        if "now_playing_tracks" in payload and not any(
                (room_state.get(_c) or {}).get("track_info") for _c in list(_last_ui_track.keys())):
            payload.pop("now_playing_tracks", None)
            log(f"{_FAST_MARKER} dropped a leftover now_playing_tracks handed back by a re-queued message")
        now = time.time()
        with _fast_lock:
            for k in [k for k, r in _fast_reads.items() if now - r["at"] > _FAST_TTL_S]:
                del _fast_reads[k]                  # Rule 11: every read expires by the clock
            recs = sorted(_fast_reads.values(), key=lambda r: r["at"])
        live = [r for r in recs if r["at"] > _poll_snapshot_started_ts]
        if live:
            _keys = ("groups", "rooms_playing", "rooms_paused", "now_playing_tracks")
            tmp = {k: payload[k] for k in _keys if k in payload}
            _fast_overlay(tmp, live)                # builds new lists; `payload` is untouched until it is done
            for k in _keys:
                if k in tmp:
                    payload[k] = tmp[k]
                else:
                    payload.pop(k, None)
        return recs
    except Exception as e:
        log(f"{_FAST_MARKER} overlay did not complete (the message goes as the poll described it, as before v2.77): {e}")
        return []

def _fast_flush_attach(payload, recs):
    """_sse_do_flush, step 2 of 2: called after the live-history rows are in, so `fast` is
    the LAST thing added and the first thing cut. `recs` is what step 1 returned.
    Never raises."""
    try:
        payload.pop("fast", None)
        if recs:
            _fast_attach(payload, recs)
    except Exception as e:
        payload.pop("fast", None)
        log(f"{_FAST_MARKER} attach did not complete (the message goes without `fast`): {e}")

def _fast_note_sent(payload, nbytes, status):
    """One log line per live message that carried `fast`: which read, how long after it was
    made, first send or spare copy. This line plus the read's own line are the timing proof
    (log stamps are whole seconds; the milliseconds are in the text). "on the wire" is said
    only for a 2xx answer; any other answer is named as not taken (the bundler itself treats
    every non-429 answer as sent, so the next live message is what carries the read again).
    Never raises."""
    try:
        f = payload.get("fast")
        if not isinstance(f, dict) or not f.get("groups"):
            return
        try:
            taken = 200 <= int(status) < 300
        except Exception:
            taken = False
        now_ms, parts = time.time() * 1000.0, []
        with _fast_lock:
            for k, g in f["groups"].items():
                r = _fast_reads.get(k)
                n = 0
                if taken and r is not None and r["entry"].get("seq") == g.get("seq"):
                    r["sent"] = int(r.get("sent") or 0) + 1
                    n = r["sent"]
                kind = "first read" if not g.get("followup") else f"follow-up {g.get('followup')}"
                parts.append(f"{k} #{g.get('seq')} ({kind}, {'first send' if n == 1 else ('spare copy' if n > 1 else 'copy')}, "
                             f"{int(now_ms - float(g.get('as_of_ms') or now_ms))} ms after it was read)")
        if taken:
            log(f"{_FAST_MARKER} on the wire (HTTP {status}, {nbytes} B): " + "; ".join(parts))
        else:
            log(f"{_FAST_MARKER} NOT taken by the message service (HTTP {status}, {nbytes} B): " + "; ".join(parts)
                + " -- the next live message carries the read again while it is younger than "
                + f"{int(_FAST_TTL_S)}s; the state file has it regardless")
    except Exception as e:
        log(f"{_FAST_MARKER} sent-note did not complete (benign): {e}")

# --- PLAY-START VERIFICATION (v2.73 R11, backlog P2) ----------------------------------
# A queue load that never starts (2026-11-02 Basement Study: queue loaded, STOPPED,
# UPnP 800; 2026-11-16 Garage first wrist run) used to report success. After every
# play-class verb the coordinator's transport is polled (0.5-s steps, 3 s; streams
# 5 s): PLAYING = verified; STOPPED/PAUSED with content after >= 1 s = ONE play()
# retry; still not playing = the verb FAILS honestly (red toast, tile ERR, ledger
# play_verified=false). TRANSITIONING at the deadline is reported but not failed
# (radio streams warm slowly). Replaces the blind 2-s post-play sleep.
_PLAY_VERIFY_ACTIONS = ("play_spotify_uri", "play_album", "play", "play_next", "play_uri", "play_radio",
                        "replace_queue", "search_and_play")
def _verify_play_started(cmd, devices, action):
    """Returns (ok, note). ok=False only when playback demonstrably did not start."""
    if cmd.get("queue_only") or str(cmd.get("queue_mode", "play")).lower() in ("next", "end"):
        return True, "skipped (queue-only)"
    coord, rooms = _find_coordinator(cmd, devices)
    if coord is None:
        return True, "skipped (no room resolved)"
    coord = _recheck_coordinator(coord, " play-verify")
    window = 5.0 if action == "play_uri" else 3.0
    t0 = time.time(); deadline = t0 + window
    last, retried, retry_err = "?", False, ""
    while True:
        last = _recon_transport(coord)
        if last == "PLAYING":
            return True, f"PLAYING after {time.time() - t0:.1f}s{' (after play() retry)' if retried else ''}"
        if (last in ("STOPPED", "PAUSED_PLAYBACK", "NO_MEDIA_PRESENT") and not retried and (time.time() - t0) >= 1.0):
            retried = True
            try:
                coord.play()
                log(f"[play-verify v2.73] {coord.player_name} was {last} {time.time() - t0:.1f}s after {action} -- play() retried")
            except Exception as e:
                retry_err = str(e)[:120]
                log(f"[play-verify v2.73] {coord.player_name} play() retry raised: {retry_err}")
            deadline = time.time() + 2.0
        if time.time() >= deadline:
            break
        time.sleep(0.5)
    if last == "TRANSITIONING":
        return True, f"TRANSITIONING at {time.time() - t0:.1f}s (not confirmed; stream warming)"
    return False, f"playback did not start (state {last} after {time.time() - t0:.1f}s{'; play() retry: ' + retry_err if retry_err else '; play() retried' if retried else ''})"

def execute_command(cmd, source="unknown"):
    action = cmd.get("action", "")
    cmd_id = cmd.get("cmd_id", "")
    if action in ("none", "", "idle") or cmd_id == "idle":
        return

    # Track command for diagnostics
    global _last_command_at, _last_command_action, _last_command_source, _commands_received_count, last_post_ts, current_devices_by_name, _sc_running, _sc_held
    _last_command_at = time.time()
    _last_command_action = action
    _last_command_source = source
    _commands_received_count += 1

    # update_check is always self-targeted (every machine updates itself)
    if action != "update_check" and not is_my_command(cmd):
        return

    is_silent = action in SILENT_ACTIONS

    # [fast-status v2.77] note when this command arrived (the fast message reports how long
    # after it the group was read) and drop the held group reads this command makes untrue
    # -- see DISCARD in the block above _fast_discard. Never raises.
    _t_cmd0, _t_pv = time.time(), None
    _fast_on_command(action, cmd)

    # Ack removed (v1.57) -- was triggering unnecessary agent invocations.
    # The sonos_result POST provides the confirmation that matters.

    result = {"type":"sonos_result","cmd_id":cmd_id,"action":action,"house":house,
              "success":False,"message":"","data":None}

    # Pass through timing from command sender
    if cmd.get("t_requested"):
        result["t_requested"] = cmd["t_requested"]

    _gf_res, _gf_note, _gf_block, _gf_ran = None, "", False, False   # v2.75 group-first (see _group_first)
    _rs_block, _rs_note, _rs_data = False, "", None                  # v2.76 lookup on the house computer (see _resolve_spotify_ref)

    try:
        devices = current_devices_by_name

        # v2.24: JIT discovery — if command targets rooms not in cache, try to find them
        cmd_rooms = cmd.get("rooms", [])
        if isinstance(cmd_rooms, str): cmd_rooms = [cmd_rooms]
        if cmd.get("room") and not cmd_rooms: cmd_rooms = [cmd.get("room")]
        if cmd_rooms and action not in ("update_check", "flush", "get_logs"):
            missing = [r for r in cmd_rooms if r not in devices]
            if missing:
                for r in missing:
                    _jit_discover(r)
                devices = current_devices_by_name  # re-read after JIT update

        # v2.76 resolve: a content verb that arrives WITHOUT a uri but with resolve={...} is
        # looked up here, before anything touches a speaker (and before group_first: no
        # regroup for music that cannot be found). See the [resolve v2.76] block.
        if isinstance(cmd.get("resolve"), dict) and not cmd.get("uri") and action in _RESOLVE_ACTIONS:
            _rs_ok, _rs_note, _rs_data = _resolve_spotify_ref(cmd, action)
            if not _rs_ok:
                _rs_block = True
                result["message"] = _rs_note
                result["data"] = {"resolved": None, "resolve": cmd.get("resolve")}
        elif cmd.get("resolve") and not cmd.get("uri"):
            log(f"{_RESOLVE_MARKER} ignored on '{action}' (not a lookup verb, or resolve is not an object)")

        # v2.75 group-first: the + menu's verb carries the speaker change in ONE message.
        # Opt-in (cmd.group_first) and only for content verbs; see the _group_first block.
        if _rs_block:
            pass
        elif cmd.get("group_first") and action in _GROUP_FIRST_ACTIONS:
            _gf_ran = True
            _gf_ok, _gf_res, _gf_note = _group_first(cmd, devices, action)
            if not _gf_ok:
                _gf_block = True
                result["message"] = _gf_note
                result["data"] = {"group_first": {"formed": False, "requested": cmd.get("rooms"),
                                                  "reconcile": _recon_compact(_gf_res) if _gf_res else None}}
        elif cmd.get("group_first"):
            log(f"{_GF_MARKER} ignored on '{action}' (not a content verb) -- running it unchanged")

        if _gf_block or _rs_block:
            pass   # honest abort: the verb is NOT run; result already carries why
        elif action == "update_check":
            # [ROLLBACK-UNSAFE] This code path triggers self_update_check() from the
            # old version. The 2s delay + thread spawn all run in currently deployed code.
            result["success"] = True
            result["message"] = f"Running update check (v{SERVICE_VERSION})"
            def _do(): time.sleep(2); self_update_check()
            threading.Thread(target=_do, daemon=True).start()

        elif action == "restart":
            # v2.45: real remote restart. Post result first (2s delay in thread),
            # flush history buffer, then respawn a fresh process and exit.
            result["success"] = True
            result["message"] = f"Restarting service (v{SERVICE_VERSION})"
            def _do_restart():
                global _mutex_handle
                time.sleep(2)
                try:
                    flush_buffer(reason="pre-restart")
                except Exception as e:
                    log(f"[restart] pre-restart flush failed: {e}")
                try:
                    _persist_state_ring_buffer()
                except Exception as e:
                    log(f"[restart] ring buffer persist failed: {e}")
                log("[restart] Respawning new process...")
                if _mutex_handle is not None:
                    try:
                        import ctypes as _ct
                        _ct.windll.kernel32.CloseHandle(_mutex_handle)
                        _mutex_handle = None
                    except Exception as e:
                        log(f"[restart] mutex release failed: {e}")
                try:
                    _rst_script = Path(sys.argv[0]).resolve()
                    subprocess.Popen(
                        [sys.executable, str(_rst_script)] + sys.argv[1:],
                        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
                    )
                except Exception as e:
                    log(f"[restart] RESPAWN FAILED: {e} -- NOT exiting (service stays up)")
                    return
                os._exit(0)
            threading.Thread(target=_do_restart, daemon=True).start()

        elif action == "flush":
            # DESIGN NOTE: Flush is a silent action that drains pending_buffer and
            # sends an SSE relay with current state. Even if buffer is empty, we POST
            # the heartbeat + sse_relay so the browser gets fresh now-playing data.
            # This is triggered by the Sync button in the web UI.
            # flush_reason is passed through from the command (e.g. "super_sync")
            cmd_flush_reason = cmd.get("flush_reason", "flush-cmd")
            flush_count = len(pending_buffer)
            flush_buffer(cmd_flush_reason)
            result["success"] = True
            result["message"] = f"Flushed {flush_count} buffered track(s)"
            result["flush_reason"] = cmd_flush_reason
            # Override silent behavior -- always POST this result so Tasklet relays SSE
            sse_relay = build_sse_relay_payload()
            if sse_relay:
                result["sse_relay"] = sse_relay
            result["heartbeat"] = heartbeat_fields()
            _fl_snap = result["heartbeat"].pop("_delta_snap", None)  # v2.49
            result["t_result_sent"] = now_iso()
            try:
                r = requests.post(WEBHOOK, json=result, timeout=15)
                log(f"Flush result -> HTTP {r.status_code}: {result['message']}")
                if 200 <= r.status_code < 300:
                    _delta_commit(_fl_snap)  # v2.49: mark piggyback delivered
                last_post_ts = time.time()
            except Exception as e:
                log(f"Failed to post flush result: {e}")
            return  # early return -- skip normal silent/non-silent POST logic

        elif action == "push_now":
            # v2.56 D3: SSE nudge — page requests an immediate state push (fires at
            # page load only when no snapshot rode the ?since=16m SSE replay).
            # Best-effort BY DESIGN: rides the normal bundler (debounce / min-gap /
            # 429 backoff / quiet-hours gate all apply); nothing may depend on it.
            # Cheap: no speaker I/O — just queues a bundled status_update push.
            log("Command: push_now (SSE nudge) — queueing status_update push")
            publish_ui_event("status_update", {})
            result["success"] = True
            result["message"] = "SSE push queued"

        elif action == "run_shortcut":
            # v2.72 SHORTCUT ENGINE (see the block above SILENT_ACTIONS). Validate
            # synchronously (unknown id / wrong house / selection without rooms /
            # busy) so those fail with a normal error result + post_error; a valid
            # tile is handed to a worker thread and this call RETURNS EARLY -- the
            # worker records the parent command_results entry AT COMPLETION so the
            # heartbeat carries the final truth instead of an "accepted" stub.
            sc_id = str(cmd.get("shortcut_id") or "").strip()
            data, stale = _sc_fetch_shortcuts()
            tile = None
            if not sc_id:
                result["message"] = "run_shortcut needs shortcut_id"
            elif not data:
                result["message"] = "shortcuts.json unavailable (fetch failed, no last-good copy)"
            else:
                tile = next((t for t in data.get("shortcuts", []) if t.get("id") == sc_id), None)
                if not tile:
                    result["message"] = f"unknown shortcut_id '{sc_id}' (file v{data.get('version','?')} has: {', '.join(_sc_menu_ids(data))})"
                    tile = None
                elif tile.get("target") != "selection" and tile.get("house") and tile.get("house") != house:
                    result["message"] = f"tile '{sc_id}' belongs to {tile.get('house')}; this is {house}"
                    tile = None
                elif tile.get("target") == "selection" and not cmd.get("rooms"):
                    result["message"] = f"selection tile '{sc_id}' needs rooms"
                    tile = None
            _sc_marker, _sc_hold, _sc_replaced, _sc_stale_held, _sc_again = None, None, None, None, None
            if tile is not None:
                with _sc_lock:
                    running = _sc_running
                    if running and (time.time() - running.get("started_at", 0)) > _SC_RUN_TTL_S:
                        log(f"[run_shortcut] stale running marker for '{running.get('id')}' ({int(time.time() - running.get('started_at', 0))}s) -- clearing (Rule 11)")
                        running = None
                        # a tap held behind a dead worker can never be handed over: drop it honestly
                        _sc_stale_held, _sc_held = _sc_held, None
                    if running and running.get("id") == sc_id and _sc_held is not None:
                        # [last-tap-wins v2.76] A, B, A: the tile that is running was tapped again
                        # while another tap waits behind it. The newest wish is the running tile,
                        # so the waiting tap must not replace it when it ends: drop the waiting one.
                        _sc_replaced, _sc_held = _sc_held, None
                        _sc_again = running
                    elif running and running.get("id") == sc_id:
                        # the SAME tile again: it is already doing what was asked
                        result["message"] = f"\"{running.get('label')}\" still running (started {int(time.time() - running.get('started_at', 0))}s ago)"
                        tile = None
                    elif running:
                        # [last-tap-wins v2.76] a DIFFERENT tile mid-run: hold it (newest wins)
                        _sc_replaced = _sc_held
                        _sc_hold = {"cmd": dict(cmd), "tile": tile, "data": data, "stale": stale, "held_at": time.time()}
                        _sc_held = _sc_hold
                    else:
                        _sc_marker = {"id": sc_id, "label": tile.get("label", sc_id), "started_at": time.time()}
                        _sc_running = _sc_marker
            if _sc_stale_held:
                _sc_skip_held(_sc_stale_held, "the tile before it never finished", too_old=True)
            if tile is None:
                log(f"[run_shortcut] REJECTED: {result['message']}")
                post_error(f"run_shortcut rejected: {result['message']}", context=f"origin={cmd.get('origin')} cmd_ts={cmd.get('cmd_ts')}", module="shortcuts")
            elif _sc_again is not None:
                _ag_label = tile.get("label", sc_id)
                _ag_origin = str(cmd.get("origin") or "unknown")[:40]
                _ag_waiting = ((_sc_replaced or {}).get("tile") or {}).get("label", "?")
                _sc_skip_held(_sc_replaced, f"replaced by a newer tap, \"{_ag_label}\" (already running)", by_label=_ag_label)
                result["success"] = True
                result["message"] = (f"\"{_ag_label}\" already running (started {int(time.time() - _sc_again.get('started_at', 0))}s ago) -- "
                                     f"\"{_ag_waiting}\" that was waiting behind it will not run")
                log(f"{_LTW_MARKER} {result['message']} origin={_ag_origin} cmd_ts={cmd.get('cmd_ts')}")
                try:
                    record_command_result(
                        action="run_shortcut", success=True, message=result["message"], cmd_ts=cmd.get("cmd_ts"), detail=sc_id,
                        shortcut={"shortcut_id": sc_id, "label": _ag_label, "origin": _ag_origin, "steps": [], "rooms_played": [],
                                  "elapsed_s": 0, "stale_data": bool(stale), "skipped": "already_running"})
                except Exception as _ag_err:
                    log(f"{_LTW_MARKER} already-running bookkeeping failed (benign): {_ag_err}")
                # the page's answer for THIS tap: not run again, the first run's own verdict follows
                _sc_publish_result({
                    "sc_id": sc_id, "sc_label": _ag_label, "sc_success": False, "sc_skipped": True, "sc_rooms_played": [],
                    "sc_skip_reason": "already_running", "sc_message": result["message"][:300],
                    "sc_cmd_ts": cmd.get("cmd_ts", ""), "sc_origin": _ag_origin})
                return result  # early return: nothing new to run; the running tile's worker reports its own result
            elif _sc_hold is not None:
                if _sc_replaced:
                    _sc_skip_held(_sc_replaced, f"replaced by a newer tap, \"{tile.get('label', sc_id)}\"", by_label=tile.get("label", sc_id))
                result["success"] = True
                result["message"] = (f"held \"{tile.get('label', sc_id)}\" behind \"{running.get('label')}\" "
                                     f"(running {int(time.time() - running.get('started_at', 0))}s) -- runs when it ends")
                log(f"{_LTW_MARKER} {result['message']} origin={cmd.get('origin')} cmd_ts={cmd.get('cmd_ts')}")
                return result  # early return: the held tile's worker records the parent entry when it has run
            else:
                result["success"] = True
                result["message"] = f"accepted \"{tile.get('label', sc_id)}\" ({len(tile.get('steps') or [])} steps) -- running on worker"
                log(f"[run_shortcut] {result['message']} origin={cmd.get('origin')} cmd_ts={cmd.get('cmd_ts')}")
                threading.Thread(target=_sc_worker, args=(dict(cmd), tile, data, stale, _sc_marker), daemon=True, name=f"shortcut-{sc_id}").start()
                return result  # early return: the worker records the parent entry at completion

        elif action == "run_extract":
            # v2.64: Data-service request (home-bridge/request-run-extract.md) —
            # trigger the backup-module extract on demand. Same code path as the
            # hourly timer: set _BACKUP_WAKE, the backup thread runs
            # lifelog_extract.py (stdout/stderr relayed to log as usual).
            # SILENT + NON_STATE action: ack is the log line; the Data service
            # observes success by data arriving at its own webhook.
            if not _EXTRACT_STATE["module_active"]:
                log("run_extract: backup module not enabled on this machine -- skipped")
                result["success"] = False
                result["message"] = "backup module not enabled"
            elif _EXTRACT_STATE["running"]:
                log("extract already in progress — skipped")
                result["success"] = False
                result["message"] = "extract already in progress"
            else:
                _BACKUP_WAKE.set()
                log("run_extract: waking backup thread for immediate extract")
                result["success"] = True
                result["message"] = "extract triggered"

        elif action == "get_state":
            state = []
            for dev in get_coordinators():
                info = get_track_info(dev)
                try:    members = [m.player_name for m in dev.group.members if getattr(m, "is_visible", True)]  # v2.54: skip invisible bonded units
                except: members = [dev.player_name]
                state.append({"coordinator": dev.player_name, "members": members,
                               "playing": {"title":info["title"],"artist":info["artist"],
                                           "album":info["album"],"service":info["service"]} if info else None})
            result["success"] = True
            result["data"]    = state

        elif action == "get_logs":
            # DESIGN NOTE: Returns full 200-line in-memory log ring buffer.
            # Marked SILENT so it doesn't drain pending_buffer or trigger agent invocations.
            # The result is POSTed directly to DEV_WEBHOOK (not main WEBHOOK) to avoid
            # triggering sonos event processing. Handled separately below.
            full_logs = get_full_logs()
            result["success"] = True
            result["message"] = f"Returning {len(full_logs)} log lines"
            result["data"]    = {"log_lines": full_logs, "buffer_capacity": _LOG_RING_MAX, "error_lines": get_recent_errors(), "command_results": get_command_results()}
            # POST to DEV_WEBHOOK directly (bypasses silent skip below)
            try:
                r = requests.post(DEV_WEBHOOK, json=result, timeout=15)
                log(f"get_logs -> DEV_WEBHOOK HTTP {r.status_code} ({len(full_logs)} lines)")
            except Exception as e:
                log(f"get_logs POST failed: {e}")
            return  # early return -- skip normal silent/non-silent POST logic

        elif action == "group":
            source    = cmd.get("source")
            add_rooms = cmd.get("add", [])
            if isinstance(add_rooms, str): add_rooms = [add_rooms]
            master = devices.get(source)
            if not master:
                result["message"] = f"Room '{source}' not found"
            else:
                # Resolve to actual group coordinator (source may be a member)
                try:
                    coord = master.group.coordinator if master.group and master.group.coordinator else master
                    log(f"group: source={source}, coordinator={coord.player_name}")
                except Exception:
                    coord = master
                joined = []
                failed = []
                for r in add_rooms:
                    dev = devices.get(r)
                    if dev:
                        try:
                            # Stop the joining speaker first so its active session
                            # doesn't hijack the coordinator's queue
                            try:
                                dev.stop()
                            except Exception:
                                pass
                            dev.join(coord)
                            joined.append(r)
                        except Exception as e:
                            log(f"group: failed to join {r} to {coord.player_name}: {e}")
                            failed.append(r)
                result["success"] = len(joined) > 0
                msg = f"Added {', '.join(joined)} to {coord.player_name}" if joined else "No rooms joined"
                if failed: msg += f" (failed: {', '.join(failed)})"
                result["message"] = msg

        elif action == "ungroup":
            # v2.73 R3 guard (Q3, agent surgery verb): a room that COORDINATES other
            # rooms is never unjoin()ed -- Sonos would re-elect a remnant leader and
            # the music would stop (13:20:43). It delegates to the first remaining
            # member (RejoinGroup=0) so the rest keep playing; the room leaves silent.
            room = cmd.get("room") or (cmd.get("rooms") or [None])[0]
            dev  = devices.get(room)
            if dev:
                _ug_others = []
                try:
                    _ug_g = _recon_read_groups(dev)
                    _ug_others = [m for m in _ug_g.get(room, []) if m != room]
                except Exception as _ug_err:
                    log(f"ungroup: group read failed ({_ug_err}); plain unjoin")
                if _ug_others:
                    _ug_new = devices.get(_ug_others[0])
                    if _ug_new is None:
                        result["message"] = f"ungroup: '{room}' coordinates {_ug_others} but '{_ug_others[0]}' has no device; refusing to unjoin a coordinator (R3)"
                    else:
                        dev.avTransport.DelegateGroupCoordinationTo([
                            ("InstanceID", 0), ("NewCoordinator", _ug_new.uid), ("RejoinGroup", "0")])
                        _recon_clear_cache(dev)
                        _recon_migrate_coord_state(room, _ug_others[0])
                        result["success"] = True
                        result["message"] = f"Removed {room} from its group (was coordinator: delegated to {_ug_others[0]}, group continues)"
                else:
                    dev.unjoin()
                    result["success"] = True
                    result["message"] = f"Removed {room} from its group"
                try:
                    _ug_fresh = _fresh_groups_snapshot(devices)
                    if _ug_fresh:
                        _poll_snapshot["groups"] = _ug_fresh
                except Exception:
                    pass
            else:
                result["message"] = f"Room '{room}' not found"

        elif action == "sync_rooms":
            rooms = cmd.get("rooms", [])
            if isinstance(rooms, str): rooms = [rooms]
            rooms = [r for r in rooms if r]
            if not rooms:
                result["message"] = "No rooms specified"
            else:
                # v2.73: ONE reconciler (spec 2.1-2.4) instead of discover + _setup_rooms +
                # a second stamp read. Group Speakers defaults to audio=keep (D3): when the
                # playing coordinator is deselected, its music is DELEGATED to the kept
                # rooms instead of dying with it (13:20:43 incident). Tiles run their
                # sync_rooms step with audio=fresh (the play step replaces content).
                # The reconciler verifies membership and stamps _poll_snapshot["groups"]
                # itself (R4/R6), so the SSE below carries POST-regroup topology.
                _sr_sc = cmd.get("shortcut_id")
                _sr_audio = cmd.get("audio") or ("fresh" if _sr_sc else "keep")
                _sr_cause = cmd.get("_recon_cause") or (f"tile:{_sr_sc}" if _sr_sc else (cmd.get("origin") or "group_speakers"))
                log(f"sync_rooms: requested rooms={rooms} audio={_sr_audio} cause={_sr_cause}")
                _sr = reconcile(rooms, primary_pref=rooms[0], audio=_sr_audio, cause=_sr_cause, devices=devices,
                                join_volume=not _sr_sc, cmd_ts=cmd.get("cmd_ts"))
                _sr_c = _recon_compact(_sr)
                if _sr.get("coordinator") and (_sr["ok"] or _sr["converged"]):
                    result["success"] = True
                    result["message"] = f"Synced: {', '.join(rooms)}"
                    _sr_removed = [o["room"] for o in _sr["ops"] if o["type"] == "unjoin" and o["room"] != _sr["coordinator"]]
                    if _sr_removed:
                        result["message"] += f" (removed: {', '.join(_sr_removed)})"
                    if _sr.get("delegated_from"):
                        result["message"] += f" (moved music: {_sr['delegated_from']} -> {_sr['coordinator']})"
                    if not _sr["changed"]:
                        result["message"] += " (already grouped, no-op)"
                    if _sr["skipped_unreachable"] or _sr["missing"]:
                        result["message"] += f" (skipped: {', '.join(_sr['skipped_unreachable'] + _sr['missing'])})"
                    if not _sr["ok"]:
                        result["message"] += f" (with warnings: {'; '.join(_sr['warnings'])[:160]})"
                elif _sr.get("coordinator"):
                    result["message"] = (f"sync_rooms did not converge: wanted {rooms} under {_sr['coordinator']}, "
                                         f"observed {_sr.get('members')} after {_sr.get('settle_s')}s; ops={[(o['type'], o['room'], o['ok']) for o in _sr['ops']]}")
                else:
                    result["message"] = f"Room(s) not usable: missing={_sr['missing']} unreachable={_sr['skipped_unreachable']} {'; '.join(_sr['warnings'])}"
                # [stage-volumes v2.76] "Start <place>" in ONE message (backlog 2026-11-23
                # sibling audit (b)). The page used to send sync_rooms, wait 6 s, then one
                # set_volume per room -- a hidden iPhone web app stalls inside that wait.
                # With cmd.stage_volumes the house computer does the second half itself:
                # once the group has FORMED, every member gets its default volume
                # (defaults.volume_by_room, fallback, ceiling) -- every member, not only the
                # rooms that newly joined (join-volume covers those before the regroup; a
                # single already-solo room joins nothing and would keep a stale level).
                # Nothing is staged when the group did not form. Per-room failures are
                # reported in the message but do not fail the regroup that did happen.
                _sv_staged, _sv_failed = {}, {}
                if cmd.get("stage_volumes") and result["success"]:
                    _sv_map, _sv_fb = _recon_volume_defaults()
                    for _sv_rm in (_sr.get("members") or rooms):
                        _sv_dev = devices.get(_sv_rm)
                        _sv_vol, _sv_note = _clamp_volume(_sv_map.get(_sv_rm, _sv_fb), _sv_rm)
                        try:
                            if _sv_dev is None:
                                raise RuntimeError("no device")
                            _sv_dev.volume = _sv_vol
                            _sv_staged[_sv_rm] = _sv_vol
                        except Exception as _sv_err:
                            _sv_failed[_sv_rm] = str(_sv_err)[:80]
                    log(f"[stage-volumes v2.76] staged {_sv_staged}" + (f" FAILED {_sv_failed}" if _sv_failed else "")
                        + f" (defaults from shortcuts.json, fallback {_sv_fb})")
                    result["message"] += " (volumes: " + ", ".join(f"{_sc_short_room(k)} {v}" for k, v in _sv_staged.items()) + ")"
                    if _sv_failed:
                        result["message"] += f" (volume NOT set: {', '.join(_sv_failed)})"
                elif cmd.get("stage_volumes"):
                    log("[stage-volumes v2.76] group did not form -- no volumes staged")
                result["data"] = {"reconcile": _sr_c, "coordinator": _sr.get("coordinator"),
                                  "group_members": _sr.get("members"), "rooms": rooms}
                if cmd.get("stage_volumes"):
                    result["data"]["staged_volumes"] = _sv_staged
                    result["data"]["staged_failed"] = _sv_failed
                # v2.54 rider: sync_rooms results travel over SSE ONLY (added to
                # SILENT_ACTIONS -> no Tasklet webhook POST). The page is the only
                # consumer; the agent never needed these posts. Failures still land
                # in the error ring via post_error (surfaces as badge/watchdog row).
                # v2.73: the payload gains the reconcile facts (spec 4) for p3.57.
                try:
                    publish_ui_event("sync_rooms_result", {
                        "success": result["success"],
                        "message": result["message"],
                        "cmd_ts": cmd.get("cmd_ts", ""),
                        "changed": _sr["changed"], "converged": _sr["converged"], "settle_s": _sr["settle_s"],
                        "coordinator": _sr.get("coordinator"), "members": _sr.get("members"),
                        "moved_from": _sr.get("delegated_from"), "affected_playing": _sr.get("affected_playing"),
                        "ops": [{"type": o["type"], "room": o["room"], "ok": o["ok"]} for o in _sr["ops"]],
                        "groups_after": _poll_snapshot.get("groups"),
                        "staged_volumes": (_sv_staged if cmd.get("stage_volumes") else None),   # v2.76
                    }, urgent=not _sr_sc)   # v2.76: the answer to a Group Speakers / Start-here tap (a tile's own
                    #                          sync step is not: the tile's verdict is its answer -- one urgent send per run)
                    publish_ui_event("status_update", {})
                except Exception as _sr_err:
                    log(f"sync_rooms: SSE publish failed: {_sr_err}")
                if not result["success"]:
                    post_error(f"sync_rooms failed: {result['message']}", context=f"rooms={rooms}", module="sonos")

        elif action == "move_music":
            # v2.65 verb, v2.73 internals: MOVE / NARROW playback to a new room set
            # WITHOUT the audio ever blinking (geo Tier 2 Phase 2, Flavors B "Move
            # here" + C "Play just here" -- design_geo_suggest_v1.md 4.3). Now a
            # reconcile(keep_rooms, audio=keep, carry_from=<source>) call: the
            # playing coordinator is resolved live, the first keep_room is joined to
            # its group if needed, AVTransport.DelegateGroupCoordinationTo moves the
            # queue + playhead + stream, membership is trimmed/grown to exactly
            # keep_rooms and VERIFIED on cache-cleared reads. Per-coordinator state
            # (provenance, sources, stale marker, queue_touched) migrates inside the
            # reconciler's delegate step. Join-volume (D8 defaults) for rooms that
            # newly join is applied server-side (R5). Result travels over SSE only
            # (SILENT_ACTIONS) but a debounced state heartbeat still fires.
            keep_rooms = cmd.get("keep_rooms", [])
            if isinstance(keep_rooms, str): keep_rooms = [keep_rooms]
            keep_rooms = [r for r in keep_rooms if r]
            src_hint = cmd.get("source_room") or cmd.get("room")
            _mm_missing = [r for r in keep_rooms if r not in devices]
            if not keep_rooms:
                result["message"] = "move_music: keep_rooms required"
            elif _mm_missing:
                result["message"] = f"move_music: unknown room(s): {_mm_missing}"
            else:
                _mm_src = src_hint if (src_hint and devices.get(src_hint)) else None
                if _mm_src is None:
                    # no hint: exactly one playing group is unambiguous
                    _playing = [g for g in _fresh_groups_snapshot(devices) if g["state"] == "PLAYING"]
                    if len(_playing) == 1:
                        _mm_src = _playing[0]["coordinator"]
                    elif not _playing:
                        result["message"] = "move_music: nothing is playing (session vanished?)"
                    else:
                        result["message"] = (f"move_music: {len(_playing)} groups playing -- specify source_room "
                                             f"(coordinators: {[g['coordinator'] for g in _playing]})")
                if _mm_src is not None:
                    _mm = reconcile(keep_rooms, primary_pref=keep_rooms[0], audio="keep", cause="geo_move",
                                    devices=devices, join_volume=True, cmd_ts=cmd.get("cmd_ts"), carry_from=_mm_src)
                    if _mm.get("coordinator") and (_mm["ok"] or _mm["converged"]):
                        result["success"] = True
                        _mm_drop = [o["room"] for o in _mm["ops"] if o["type"] == "unjoin"]
                        _mm_grow = [o["room"] for o in _mm["ops"] if o["type"] == "join" and o["room"] != _mm["coordinator"]]
                        result["message"] = (f"Moved music: {_mm.get('delegated_from') or _mm_src} -> {_mm['coordinator']}"
                                             f" | now playing in {sorted(set(keep_rooms))}"
                                             f" (delegated={bool(_mm.get('delegated_from'))}, dropped={_mm_drop}, added={_mm_grow}"
                                             f", settle={_mm.get('settle_s')}s)")
                        if not _mm["ok"]:
                            result["message"] += f" (with warnings: {'; '.join(_mm['warnings'])[:160]})"
                    else:
                        result["message"] = (f"move_music did not converge: keep={keep_rooms} source={_mm_src} "
                                             f"observed {_mm.get('members')} warnings={_mm.get('warnings')}")
                    result["data"] = {"reconcile": _recon_compact(_mm), "coordinator": _mm.get("coordinator"),
                                      "group_members": _mm.get("members"), "rooms": keep_rooms}
            # SSE + error reporting for ALL outcomes -- move_music is silent (no
            # webhook POST result), so SSE is the page's only reply channel. The
            # reconciler already stamped the verified topology (R6).
            try:
                publish_ui_event("move_music_result", {
                    "success": result["success"],
                    "message": result["message"],
                    "cmd_ts": cmd.get("cmd_ts", ""),
                    "groups_after": _poll_snapshot.get("groups"),
                }, urgent=True)   # v2.76: the answer to a Move / Play-just-here tap
                publish_ui_event("status_update", {})
                schedule_state_push()
            except Exception as _mm_sse:
                log(f"move_music: SSE publish failed: {_mm_sse}")
            if not result["success"]:
                post_error(f"move_music failed: {result['message']}",
                           context=f"keep_rooms={keep_rooms} source_room={src_hint}", module="sonos")

        elif action == "search":
            from soco.music_services import MusicService
            svc_name    = _resolve_music_service_name(cmd.get("service", "Qobuz"))  # v2.59 G8
            query       = cmd.get("query", "")
            search_type = cmd.get("search_type", "albums")
            n           = int(cmd.get("n", 5))
            if not query:
                result["message"] = "No query provided"
            else:
                items = list(MusicService(svc_name).search(search_type, query, 0, n))
                if not items:
                    result["message"] = f"No {search_type} for '{query}' on {svc_name}"
                else:
                    hits = [{"title": getattr(i,"title",str(i)),
                             "artist": getattr(i,"creator",""),
                             "uri":    getattr(i,"uri",None)} for i in items]
                    result["success"] = True
                    result["message"] = f"Found {len(hits)} {search_type} for '{query}' on {svc_name}"
                    result["data"]    = {"query":query,"service":svc_name,"results":hits}

        elif action == "search_and_play":
            from soco.music_services import MusicService
            room        = cmd.get("room") or (cmd.get("rooms") or [None])[0]
            svc_name    = _resolve_music_service_name(cmd.get("service", "Qobuz"))  # v2.59 G8
            query       = cmd.get("query", "")
            search_type = cmd.get("search_type", "albums")
            # v2.57 P0-F4: queue_mode "next"|"end"|"play" (default "play" = legacy
            # behavior). The sheet's Play-next/Add-to-end on a track with no
            # resolvable URI falls back to THIS action — without queue_mode it
            # would clear the queue and PLAY instead of queueing (Phase 0 finding).
            queue_mode  = str(cmd.get("queue_mode", "play")).lower()
            dev = devices.get(room)
            if not dev:
                result["message"] = f"Room '{room}' not found"
            elif not query:
                result["message"] = "No query provided"
            elif "spotify" in svc_name.lower():
                # === v2.54 B2: Spotify resolution via Web API, NOT SoCo SMAPI search ===
                # The per-device SMAPI search token expires independently of every
                # other Spotify credential (2026-07-29 Mind incident) — SoCo search
                # is demoted to never-auto-selected for Spotify. Resolve via the
                # self-refreshing client-credentials app token, then play the
                # resulting spotify: URI through the proven ShareLink path.
                from soco.plugins.sharelink import ShareLinkPlugin
                import urllib.parse as _up
                sp_type = "album" if str(search_type).startswith("album") else "track"
                try:
                    resp = requests.get(
                        "https://api.spotify.com/v1/search?q=" + _up.quote(query) + f"&type={sp_type}&limit=5",
                        headers={"Authorization": f"Bearer {_spotify_app_token()}"}, timeout=10)
                    resp.raise_for_status()
                    sp_items = resp.json().get(sp_type + "s", {}).get("items", [])
                except Exception as sp_err:
                    log(f"search_and_play: Spotify Web API failed: {sp_err}")
                    sp_items = []
                if not sp_items:
                    result["message"] = f"No {sp_type}s found on Spotify (Web API) for '{query}'"
                else:
                    first = sp_items[0]
                    title = first.get("name", "?")
                    _sp_artist = (first.get("artists") or [{}])[0].get("name", "")
                    share_url = f"https://open.spotify.com/{sp_type}/{first.get('id','')}"
                    log(f"search_and_play: Spotify Web API resolved '{query}' -> '{title}' by {_sp_artist} ({share_url}) [queue_mode={queue_mode}]")
                    if queue_mode in ("next", "end"):
                        # v2.57 P0-F4: queue WITHOUT clearing or starting playback.
                        # Coordinator-resolve, never regroup (sheet contract, D6).
                        _sap_coord = dev.group.coordinator if dev.group and dev.group.coordinator else dev
                        _sap_pos, _sap_plc = None, "direct"
                        if queue_mode == "next":
                            try:
                                _sap_cur = int(_sap_coord.get_current_track_info().get("playlist_position", 0))
                                _sap_ins = _sap_cur + 1
                                _sap_pos, _sap_plc = _verified_queue_add(
                                    _sap_coord,
                                    lambda: ShareLinkPlugin(_sap_coord).add_share_link_to_queue(share_url, position=_sap_ins),
                                    _sap_ins, label=" search_and_play(next)")
                            except Exception as _sap_err:
                                log(f"search_and_play: next-position add failed ({_sap_err}), appending instead")
                                _sap_pos, _sap_plc = _verified_queue_add(
                                    _sap_coord,
                                    lambda: ShareLinkPlugin(_sap_coord).add_share_link_to_queue(share_url),
                                    None, label=" search_and_play(end)")
                        else:
                            _sap_pos, _sap_plc = _verified_queue_add(
                                _sap_coord,
                                lambda: ShareLinkPlugin(_sap_coord).add_share_link_to_queue(share_url),
                                None, label=" search_and_play(end)")
                        result["success"] = True
                        _sap_note = f" [WARNING: landed at queue slot {_sap_pos}]" if _sap_plc == "degraded" else ""
                        result["message"] = f"Queued ({queue_mode}) '{title}'{' by ' + _sp_artist if _sp_artist else ''} (Spotify, Web-API resolved) in {room}{_sap_note}"
                        result["data"]    = {"title": title, "artist": _sp_artist, "uri": first.get("uri", ""), "share_url": share_url, "service": "Spotify", "queue_mode": queue_mode, "queued_at": _sap_pos, "placement": _sap_plc}
                        try:
                            schedule_state_push()  # v2.57: refresh queue_summary
                        except Exception:
                            pass
                    else:
                        with _queue_mutation_timeout():
                            dev.clear_queue()
                        ShareLinkPlugin(dev).add_share_link_to_queue(share_url)
                        dev.play_from_queue(0)
                        _enforce_repeat_default(dev, cmd, room)  # v2.48.5 house rule
                        result["success"] = True
                        result["message"] = f"Playing '{title}'{' by ' + _sp_artist if _sp_artist else ''} (Spotify, Web-API resolved) in {room}"
                        result["data"]    = {"title": title, "artist": _sp_artist, "uri": first.get("uri", ""), "share_url": share_url, "service": "Spotify"}
            else:
                items = list(MusicService(svc_name).search(search_type, query, 0, 5))
                if not items:
                    result["message"] = f"No {search_type} for '{query}' on {svc_name}"
                else:
                    first = items[0]
                    title = getattr(first, "title", str(first))
                    uri   = getattr(first, "uri", None)
                    meta  = getattr(first, "to_didl_string", lambda: "")()
                    if uri and queue_mode in ("next", "end"):
                        # v2.57 P0-F4 (sibling sweep): native-service queue-add without
                        # starting playback. Coordinator-resolve, never regroup.
                        _sap_coord = dev.group.coordinator if dev.group and dev.group.coordinator else dev
                        try:
                            _sap_pos = _sap_coord.add_to_queue(first, as_next=(queue_mode == "next"))
                            result["success"] = True
                            result["message"] = f"Queued ({queue_mode}) '{title}' ({svc_name}) in {room} at pos {_sap_pos}"
                            result["data"]    = {"title": title, "uri": uri, "service": svc_name, "queue_mode": queue_mode, "queued_at": _sap_pos}
                            try:
                                schedule_state_push()  # v2.57: refresh queue_summary
                            except Exception:
                                pass
                        except Exception as _sap_nq_err:
                            result["message"] = f"Queue add failed for '{title}' ({svc_name}): {_sap_nq_err}"
                    elif uri:
                        dev.play_uri(uri, meta=meta, title=title)
                        _enforce_repeat_default(dev, cmd, room)  # v2.48.5 house rule
                        result["success"] = True
                        result["message"] = f"Playing '{title}' ({svc_name}) in {room}"
                        result["data"]    = {"title":title,"uri":uri,"service":svc_name}
                    else:
                        result["message"] = f"Found '{title}' but no URI"

        elif action == "search_and_queue":
            # Like search_and_play but uses add_to_queue(DidlObject) instead of play_uri
            from soco.music_services import MusicService
            room        = cmd.get("room") or (cmd.get("rooms") or [None])[0]
            svc_name    = _resolve_music_service_name(cmd.get("service", "Qobuz"))  # v2.59 G8
            query       = cmd.get("query", "")
            search_type = cmd.get("search_type", "albums")
            dev = devices.get(room)
            if not dev:
                result["message"] = f"Room '{room}' not found"
            elif not query:
                result["message"] = "No query provided"
            else:
                items = list(MusicService(svc_name).search(search_type, query, 0, 5))
                if not items:
                    result["message"] = f"No {search_type} for '{query}' on {svc_name}"
                else:
                    first = items[0]
                    title = getattr(first, "title", str(first))
                    uri   = getattr(first, "uri", None)
                    item_class = type(first).__name__
                    log(f"search_and_queue: item type={item_class} title='{title}' uri={uri}")
                    log(f"search_and_queue: item attrs: {[a for a in dir(first) if not a.startswith('_')]}")
                    try:
                        pos = dev.add_to_queue(first)
                        log(f"search_and_queue: add_to_queue returned position={pos}")
                        dev.play_from_queue(pos - 1)  # 0-indexed
                        _enforce_repeat_default(dev, cmd, room)  # v2.48.5 house rule
                        # v2.60 queue sources: append (keyed by coordinator, like all hooks)
                        try:
                            _saq_coord = (dev.group.coordinator.player_name
                                          if dev.group and dev.group.coordinator else dev.player_name)
                        except Exception:
                            _saq_coord = dev.player_name
                        if search_type.startswith("album"):
                            _append_queue_source(_saq_coord, "album", title, uri or "")
                        else:
                            _append_queue_source(_saq_coord, "track")
                        result["success"] = True
                        result["message"] = f"Queued+playing '{title}' ({svc_name}) in {room} at pos {pos}"
                        result["data"] = {"title": title, "uri": uri, "service": svc_name, "item_class": item_class, "position": pos}
                    except Exception as eq:
                        log(f"search_and_queue: add_to_queue failed: {eq}")
                        # Fallback: log the DIDL for debugging
                        meta = getattr(first, "to_didl_string", lambda: "n/a")()
                        log(f"search_and_queue: DIDL metadata: {meta[:500]}")
                        result["message"] = f"add_to_queue failed: {eq}"

        elif action == "play_album":
            # [v2.43] Play a full album natively (Qobuz). [v2.47] Apple Music branch.
            # Shared design: resolve the album to a native MusicService DidlObject
            # (per-service resolution below), then add_to_queue() -- Sonos expands
            # the container into individual tracks. queue_only inserts after the
            # current track without interrupting playback; otherwise we insert
            # after current and skip to it (preserves the rest of the queue).
            from soco.music_services import MusicService
            import urllib.parse
            QOBUZ_APP_ID = "712109809"
            album_title = cmd.get("title", "")
            album_artist = cmd.get("artist", "")
            svc_name    = _resolve_music_service_name(cmd.get("service", "Qobuz"))  # v2.59 G8
            queue_only  = cmd.get("queue_only", False)
            # v2.57 (§3.1): replace mode — load-then-trim atomic queue replace for
            # Qobuz/Apple/Spotify albums through this action's resolution pipeline.
            # replace wins over queue_only if both are (wrongly) set.
            replace_q   = bool(cmd.get("replace", False) or cmd.get("replace_queue", False))
            # v2.54 B2: direct Spotify album URI skips all resolution (Tier-0 path).
            # Accept either "album_uri" or "uri" carrying spotify:album:ID.
            spotify_album_uri = ""
            for _cand in (cmd.get("album_uri", ""), cmd.get("uri", "")):
                if isinstance(_cand, str) and _cand.startswith("spotify:album:"):
                    spotify_album_uri = _cand
                    break
            # v2.57 P0-F1 FIX: queue mutations must NEVER regroup speakers.
            # _setup_rooms regrouped even for queue_only=true adds (latent bug —
            # "+ Queue" on a Qobuz/Apple album silently rebuilt the group around
            # the selection). Sheet verbs (D6) operate on the CURRENT group of the
            # selected room, so queue_only and replace resolve the device directly;
            # only "play now" (neither flag) keeps the legacy regroup-to-selection.
            if queue_only or replace_q:
                _rooms_raw = cmd.get("rooms", [])
                if isinstance(_rooms_raw, str):
                    _rooms_raw = [_rooms_raw]
                _room0 = cmd.get("room") or (_rooms_raw[0] if _rooms_raw else None)
                dev = devices.get(_room0) if _room0 else None
                rooms = _rooms_raw or ([_room0] if _room0 else [])
                was_grouped = []
            else:
                dev, rooms, was_grouped = _setup_rooms(cmd, devices)
            if not dev:
                result["message"] = f"Room '{(cmd.get('rooms') or ['?'])[0]}' not found. Available: {list(devices.keys())}"
            elif not album_title and not spotify_album_uri:
                result["message"] = "No album title provided"
            else:
                coordinator = dev.group.coordinator if dev.group and dev.group.coordinator else dev
                # v2.58 Phase B: STALE-QUEUE GUARD. A non-replace play_album on a
                # STOPPED coordinator whose queue is stale (>24h untouched, or
                # unknown age) silently converts to REPLACE -- the album must
                # never land inside forgotten leftovers (2026-08-03: El Bueno
                # inserted into a day-old 9-row queue leaked Sister Sledge/MJQ).
                # Playing or stopped-but-fresh queues keep literal insert.
                # D2: queue_only ("+ Queue" = add-to-end flavor) is EXEMPT --
                # it never converts and never starts playback on its own.
                _b_converted_from, _b_queue_age = None, ""
                if not replace_q and not queue_only:
                    try:
                        _sg_state = coordinator.get_current_transport_info().get("current_transport_state", "")
                        if _sg_state in ("STOPPED", "NO_MEDIA_PRESENT") and int(coordinator.queue_size) > 0:
                            _sg_stale, _sg_age = _queue_is_stale(coordinator.player_name)
                            if _sg_stale:
                                log(f"[stale-guard] play_album: {coordinator.player_name} stopped + queue stale ({_sg_age}) -- converting insert to REPLACE")
                                _b_converted_from = "play_album"
                                _b_queue_age = _sg_age
                                replace_q, queue_only = True, False
                            else:
                                log(f"[stale-guard] play_album: {coordinator.player_name} stopped, queue fresh ({_sg_age}) -- literal insert")
                    except Exception as _sg_err:
                        log(f"[stale-guard] play_album: staleness check skipped ({_sg_err}); literal insert")
                query_str = f"{album_title} {album_artist}".strip()

                # Per-service resolution fills these. album_item stays None on
                # failure -- the failing branch MUST set result["message"].
                # [v2.47.1] Apple resolves to apple_share_url (ShareLink) instead
                # of a DidlObject; the shared queue step dispatches on it.
                album_item = None
                apple_share_url = None
                spotify_share_url = None  # v2.54 B2
                chosen_title, chosen_artist = album_title, album_artist
                chosen_tracks, chosen_id = 0, ""

                if spotify_album_uri or "spotify" in svc_name.lower():
                    # === SPOTIFY (v2.54 B2) ===
                    # Resolution via Spotify Web API client-credentials (app token,
                    # self-refreshing, no user auth) — then queue the album container
                    # via the proven ShareLink path. SoCo MusicService('Spotify')
                    # search is deliberately NOT used here: its per-device SMAPI token
                    # expires independently of the household link and the browser
                    # token (2026-07-29: Mind's search token died while both others
                    # were fine; reauth in the Sonos app could not fix it). Search
                    # has left the critical play path.
                    if spotify_album_uri:
                        chosen_id = spotify_album_uri.split(":")[-1]
                        spotify_share_url = f"https://open.spotify.com/album/{chosen_id}"
                        if not chosen_title:
                            chosen_title = "Album"
                        log(f"play_album: direct Spotify album URI {spotify_album_uri} (no resolution needed)")
                    else:
                        log(f"play_album: resolving '{query_str}' via Spotify Web API (client credentials)")
                        try:
                            _q = f"album:{album_title}"
                            if album_artist:
                                _q += f" artist:{album_artist}"
                            resp = requests.get(
                                "https://api.spotify.com/v1/search?q=" + urllib.parse.quote(_q) + "&type=album&limit=10",
                                headers={"Authorization": f"Bearer {_spotify_app_token()}"}, timeout=10)
                            resp.raise_for_status()
                            sp_albums = resp.json().get("albums", {}).get("items", [])
                        except Exception as sp_err:
                            log(f"play_album: Spotify Web API search failed: {sp_err}")
                            sp_albums = []
                        if sp_albums:
                            log(f"play_album: Spotify Web API returned {len(sp_albums)} albums:")
                            for i, a in enumerate(sp_albums):
                                _art = (a.get("artists") or [{}])[0].get("name", "?")
                                log(f"  [{i}] id={a.get('id','?')} tracks={a.get('total_tracks',0)} '{a.get('name','?')}' by {_art} ({a.get('release_date','?')[:4]})")
                            chosen = _spotify_pick_album(sp_albums, album_title)
                            chosen_title  = chosen.get("name", album_title)
                            chosen_artist = (chosen.get("artists") or [{}])[0].get("name", album_artist)
                            chosen_tracks = chosen.get("total_tracks", 0)
                            chosen_id     = str(chosen.get("id", ""))
                            spotify_share_url = f"https://open.spotify.com/album/{chosen_id}"
                            log(f"play_album: Spotify selected id={chosen_id} tracks={chosen_tracks} '{chosen_title}' by {chosen_artist}")
                        else:
                            result["message"] = f"No album found on Spotify for '{query_str}'"

                elif "apple" in svc_name.lower():
                    # === APPLE MUSIC (v2.47) ===
                    # Step 1: iTunes Search API (public, keyless) to disambiguate
                    # singles vs full albums via trackCount + get canonical naming.
                    log(f"play_album: searching iTunes API for '{query_str}'")
                    try:
                        api_url = f"https://itunes.apple.com/search?term={urllib.parse.quote(query_str)}&entity=album&limit=10"
                        resp = requests.get(api_url, timeout=10)
                        resp.raise_for_status()
                        api_albums = resp.json().get("results", [])
                    except Exception as api_err:
                        log(f"play_album: iTunes API search failed: {api_err}")
                        api_albums = []

                    if api_albums:
                        log(f"play_album: iTunes API returned {len(api_albums)} albums:")
                        for i, a in enumerate(api_albums):
                            log(f"  [{i}] id={a.get('collectionId','?')} tracks={a.get('trackCount',0)} '{a.get('collectionName','?')}' by {a.get('artistName','?')}")
                        def _norm(s):
                            return "".join(ch for ch in str(s).casefold() if ch.isalnum() or ch == " ").strip()
                        full_albums = [a for a in api_albums if a.get("trackCount", 0) > 1]
                        if not full_albums:
                            log(f"play_album: all iTunes results are singles, using first result")
                            chosen = api_albums[0]
                        else:
                            # [v2.47.1] Prefer exact normalized title match, then substring,
                            # then iTunes relevance order. (max-trackCount wrongly picked
                            # 35-track 'Decade' over the requested 'Harvest'.)
                            want = _norm(album_title)
                            exact = [a for a in full_albums if _norm(a.get("collectionName", "")) == want]
                            sub   = [a for a in full_albums if want and want in _norm(a.get("collectionName", ""))]
                            chosen = (exact or sub or full_albums)[0]
                            match_kind = "exact" if exact else ("substring" if sub else "first-full")
                            log(f"play_album: iTunes title match={match_kind} for '{album_title}'")
                        chosen_title  = chosen.get("collectionName", album_title)
                        chosen_artist = chosen.get("artistName", album_artist)
                        chosen_tracks = chosen.get("trackCount", 0)
                        chosen_id     = str(chosen.get("collectionId", ""))
                        log(f"play_album: iTunes selected id={chosen_id} tracks={chosen_tracks} '{chosen_title}' by {chosen_artist}")
                    else:
                        log(f"play_album: iTunes API gave no results for '{query_str}'")

                    # Step 2 [v2.47.1]: Build an Apple Music share link from the iTunes
                    # collectionId and let ShareLinkPlugin queue the album container.
                    # Apple's SMAPI search endpoint rejects soco search() calls with
                    # SOAP-ENV:Server faults, so we bypass SMAPI entirely -- the iTunes
                    # collectionId IS the native Apple Music album ID.
                    if chosen_id:
                        apple_share_url = f"https://music.apple.com/us/album/a/{chosen_id}"
                        log(f"play_album: Apple share link: {apple_share_url} ('{chosen_title}' by {chosen_artist}, {chosen_tracks} tracks)")
                    else:
                        result["message"] = f"No album found via iTunes search for '{query_str}'"

                else:
                    # === QOBUZ (v2.43) ===
                    # Two-step: Qobuz API search to find the right album (disambiguate
                    # singles vs full albums via tracks_count), then MusicService search
                    # by album ID to get the native DidlObject.
                    log(f"play_album: searching Qobuz API for '{query_str}'")
                    try:
                        api_url = f"https://www.qobuz.com/api.json/0.2/catalog/search?query={urllib.parse.quote(query_str)}&app_id={QOBUZ_APP_ID}&limit=10&type=albums"
                        resp = requests.get(api_url, timeout=10)
                        resp.raise_for_status()
                        api_data = resp.json()
                        api_albums = api_data.get("albums", {}).get("items", [])
                    except Exception as api_err:
                        log(f"play_album: Qobuz API search failed: {api_err}")
                        api_albums = []

                    if not api_albums:
                        log(f"play_album: no albums found via Qobuz API for '{query_str}'")
                        result["message"] = f"No albums found on Qobuz for '{query_str}'"
                    else:
                        # Log ALL results for visibility
                        log(f"play_album: Qobuz API returned {len(api_albums)} albums:")
                        for i, a in enumerate(api_albums):
                            a_title = a.get("title", "?")
                            a_artist = a.get("artist", {}).get("name", "?")
                            a_tracks = a.get("tracks_count", 0)
                            a_id = a.get("id", "?")
                            a_qid = a.get("qobuz_id", "?")
                            log(f"  [{i}] id={a_id} qobuz_id={a_qid} tracks={a_tracks} '{a_title}' by {a_artist}")

                        # Pick the album with the most tracks (skip singles)
                        full_albums = [a for a in api_albums if a.get("tracks_count", 0) > 1]
                        if not full_albums:
                            log(f"play_album: all results are singles, using first result")
                            chosen = api_albums[0]
                        else:
                            chosen = max(full_albums, key=lambda a: a.get("tracks_count", 0))

                        chosen_id = chosen.get("id", "")
                        chosen_title = chosen.get("title", "?")
                        chosen_artist = chosen.get("artist", {}).get("name", "?")
                        chosen_tracks = chosen.get("tracks_count", 0)
                        log(f"play_album: selected id={chosen_id} tracks={chosen_tracks} '{chosen_title}' by {chosen_artist}")

                        # MusicService search by album ID to get native DidlObject
                        try:
                            ms_items = list(MusicService(svc_name).search("albums", str(chosen_id), 0, 5))
                            log(f"play_album: MusicService search for '{chosen_id}' returned {len(ms_items)} items")
                            for j, msi in enumerate(ms_items):
                                log(f"  MS[{j}] type={type(msi).__name__} title='{getattr(msi, 'title', '?')}' uri={getattr(msi, 'uri', '?')}")
                        except Exception as ms_err:
                            log(f"play_album: MusicService search failed: {ms_err}")
                            ms_items = []

                        if not ms_items:
                            result["message"] = f"Found album '{chosen_title}' ({chosen_tracks} tracks) on Qobuz API but MusicService search failed"
                        else:
                            album_item = ms_items[0]

                # === SHARED QUEUE STEP (all services) ===
                # [v2.54 B2] share-link dispatch now covers Apple AND Spotify.
                share_link_url = apple_share_url or spotify_share_url
                if album_item is not None or share_link_url:
                    from soco.plugins.sharelink import ShareLinkPlugin

                    def _enqueue(position=None):
                        # [v2.47.1/v2.54] Dispatch: Apple/Spotify via ShareLinkPlugin
                        # (share URL), everything else via native DidlObject add_to_queue.
                        # Returns FirstTrackNumberEnqueued (int) on all paths.
                        if share_link_url:
                            sl = ShareLinkPlugin(coordinator)
                            if position:
                                return sl.add_share_link_to_queue(share_link_url, position=position, dc_title=chosen_title)
                            return sl.add_share_link_to_queue(share_link_url, dc_title=chosen_title)
                        if position:
                            return coordinator.add_to_queue(album_item, position=position)
                        return coordinator.add_to_queue(album_item)

                    album_item_title = chosen_title if share_link_url else getattr(album_item, "title", str(album_item))
                    log(f"play_album: queueing '{album_item_title}' via {'ShareLink' if share_link_url else type(album_item).__name__}")
                    try:
                        # v2.54 B1: container adds are verified too — num_tracks tells the
                        # reorder how many rows the album occupies (0/unknown -> no blind
                        # reorder, degraded instead).
                        _qa_placement = "direct"
                        _rq_trim_failed = False  # v2.57 E12 tracking
                        # v2.58 A7: capture queue shape before the mutation
                        try:
                            _qo_before = int(coordinator.queue_size)
                        except Exception:
                            _qo_before = None
                        _qo_pos_req = None
                        if replace_q:
                            # v2.57 (§3.1) LOAD-THEN-TRIM (F1): append new album at the
                            # end FIRST; only after the add is verified do we remove the
                            # old rows. If the add fails, the outer except fires and the
                            # old queue is untouched — old music keeps playing (E1).
                            old_len = coordinator.queue_size  # raises -> outer except, queue untouched
                            pos, _qa_placement = _verified_queue_add(
                                coordinator, lambda: _enqueue(), None,
                                label=" play_album(replace)", num_tracks=chosen_tracks or 0)
                            first_new = pos or (old_len + 1)
                            log(f"play_album: replace — appended at {first_new} (old queue {old_len} rows), trimming old rows")
                            if old_len > 0:
                                try:
                                    coordinator.avTransport.RemoveTrackRangeFromQueue([
                                        ("InstanceID", 0), ("UpdateID", 0),
                                        ("StartingIndex", 1), ("NumberOfTracks", old_len)])
                                except Exception as _tr_err:
                                    # E12: add landed, trim failed — play the new content
                                    # from where it actually lives; stale rows linger above
                                    # and the next replace/clear sweeps them. Honest WARN.
                                    _rq_trim_failed = True
                                    log(f"play_album: replace WARNING — trim of {old_len} old rows failed ({_tr_err}); playing new content at {first_new}")
                            if _rq_trim_failed:
                                coordinator.play_from_queue(first_new - 1)
                            else:
                                coordinator.play_from_queue(0)
                        elif queue_only:
                            # Insert after current track without interrupting playback
                            try:
                                info = coordinator.get_current_track_info()
                                current_pos = int(info.get('playlist_position', 0))
                                insert_pos = current_pos + 1
                                _qo_pos_req = insert_pos
                                pos, _qa_placement = _verified_queue_add(
                                    coordinator, lambda: _enqueue(insert_pos), insert_pos,
                                    label=" play_album", num_tracks=chosen_tracks or 0)
                                log(f"play_album: queued (queue_only) at position {pos} [{_qa_placement}]")
                            except Exception:
                                pos = _enqueue()
                                log(f"play_album: queued (queue_only, append) at position {pos}")
                        else:
                            # Play now: insert after current, then skip to it.
                            # NOTE: play_from_queue uses the RETURNED pos, so playback is
                            # correct even when placement degrades — the queue layout is
                            # what suffers, and the placement field reports it honestly.
                            try:
                                info = coordinator.get_current_track_info()
                                current_pos = int(info.get('playlist_position', 0))
                                insert_pos = current_pos + 1
                                _qo_pos_req = insert_pos
                                pos, _qa_placement = _verified_queue_add(
                                    coordinator, lambda: _enqueue(insert_pos), insert_pos,
                                    label=" play_album", num_tracks=chosen_tracks or 0)
                                log(f"play_album: inserted at position {pos} [{_qa_placement}], skipping to it")
                                coordinator.play_from_queue(pos - 1)  # 0-indexed
                            except Exception:
                                pos = _enqueue()
                                log(f"play_album: appended at position {pos}, playing from there")
                                coordinator.play_from_queue(pos - 1)

                        # v2.60 queue sources (preview enrichment): record what this verb
                        # did to the queue — replace RESETS the chain, inserts APPEND.
                        # Runs for all three modes; provenance below stays play-now-only.
                        _qsrc_uri = spotify_album_uri or share_link_url or getattr(album_item, "uri", "") or ""
                        if replace_q:
                            _reset_queue_sources(coordinator.player_name,
                                [{"type": "album", "name": chosen_title or album_title, "uri": _qsrc_uri}],
                                "play_album replace")
                        else:
                            # v2.62 insert-range: play_album knows its exact receipt —
                            # verified landing slot (pos) + chosen_tracks count.
                            try:
                                _pa_pos = int(pos) if pos else None
                            except (TypeError, ValueError):
                                _pa_pos = None
                            _append_queue_source(coordinator.player_name, "album",
                                                 chosen_title or album_title, _qsrc_uri,
                                                 pos_start=_pa_pos, num_tracks=chosen_tracks or None)

                        if not queue_only:
                            _enforce_repeat_default(coordinator, cmd, rooms[0] if rooms else "")  # v2.48.5 house rule
                            # v2.55: queue provenance — "play now" makes this album the
                            # active listening context (queue_only append deliberately
                            # does NOT clobber existing provenance: the old context still
                            # dominates the queue until the album actually plays).
                            _prov_uri = spotify_album_uri or share_link_url or getattr(album_item, "uri", "") or ""
                            _set_queue_provenance(coordinator.player_name, _prov_uri,
                                                  chosen_title or album_title, "album")
                            # v2.59 C3 L1: our add went in via AddURIToQueue, which does
                            # NOT rewrite AVTransport's EnqueuedTransportURI — Sonos will
                            # keep reporting the PREVIOUS load's container while this
                            # album plays. Record that now-stale URI so capture suppresses
                            # it and the provenance overlay (just set above) stamps the
                            # truth. expected_album is the false-positive killer: when the
                            # album ends and the old queue resumes, the album no longer
                            # matches and L1 releases (T-C3.4). NOTE: must run AFTER
                            # _set_queue_provenance (which clears markers for this coord).
                            try:
                                _stale_enq = _read_enqueued_uri(coordinator)
                                if (_stale_enq and not _stale_enq.startswith("x-rincon-queue:")
                                        and _stale_enq != _prov_uri):
                                    _set_stale_enqueued(coordinator.player_name, _stale_enq,
                                                        "insert_album",
                                                        expected_album=chosen_title or album_title)
                                else:
                                    log(f"play_album: no stale Enqueued to mark (enq='{_stale_enq[:60]}')")
                            except Exception as _se_err:
                                log(f"play_album: stale-Enqueued marker set failed (benign): {_se_err}")

                        room_label = " + ".join(rooms) if len(rooms) > 1 else rooms[0]
                        grp_note = f" (unlinked from {', '.join(was_grouped)})" if was_grouped else ""
                        mode = "Replaced queue with" if replace_q else ("Queued" if queue_only else "Playing")
                        tracks_note = f" ({chosen_tracks} tracks)" if chosen_tracks else ""
                        # v2.54 B1: honest placement reporting
                        _pl_note = ""
                        if _qa_placement == "reordered":
                            _pl_note = " [misfiled, recovered by reorder]"
                        elif _qa_placement == "degraded":
                            _pl_note = f" [WARNING: landed at queue slot {pos}]"
                        if _rq_trim_failed:
                            _pl_note += " [WARNING: old queue rows not removed — will be swept by next replace/clear]"
                        result["success"] = True
                        result["message"] = f"{mode} album '{chosen_title}' by {chosen_artist}{tracks_note} in {room_label}{grp_note}{_pl_note}"
                        result["data"] = {
                            "title": chosen_title,
                            "artist": chosen_artist,
                            "tracks_count": chosen_tracks,
                            "album_id": chosen_id,
                            "service": "Spotify" if spotify_share_url else svc_name,
                            "room": rooms[0],
                            "rooms": rooms,
                            "queue_only": queue_only,
                            "replace": replace_q,           # v2.57
                            "trim_failed": _rq_trim_failed, # v2.57 E12
                            "position": pos,
                            "queued_at": pos,
                            "placement": _qa_placement,
                        }
                        # v2.58 Phase B: honesty line + result fields on conversion
                        if _b_converted_from:
                            result["data"]["converted_from"] = _b_converted_from
                            result["data"]["queue_age"] = _b_queue_age
                            result["message"] += f" [queue was stale ({_b_queue_age}) -- replaced instead of inserted]"
                        # v2.58 A7: one [queue-op] line + coordinator/group/queue
                        # shape fields in the result payload (never raises)
                        try:
                            _qo_after = int(coordinator.queue_size)
                        except Exception:
                            _qo_after = None
                        _qo_verb = ("play_album->replace_queue" if _b_converted_from else
                                    ("play_album(replace)" if replace_q else
                                     ("play_album(queue_only)" if queue_only else "play_album")))
                        result["data"].update(_queue_op_log(
                            _qo_verb, rooms[0] if rooms else "?", coordinator,
                            queue_before=_qo_before, queue_after=_qo_after,
                            pos_requested=_qo_pos_req, pos_landed=pos))
                        # v2.57: refresh queue_summary in the state file after any
                        # queue mutation (level-triggered; queue_only adds don't
                        # change the track, so the poll loop won't push otherwise).
                        try:
                            schedule_state_push()
                        except Exception:
                            pass
                    except Exception as q_err:
                        log(f"play_album: add_to_queue failed: {q_err}")
                        meta = getattr(album_item, "to_didl_string", lambda: "n/a")()
                        log(f"play_album: DIDL: {meta[:500]}")
                        result["message"] = f"add_to_queue failed for '{chosen_title}': {q_err}"

        elif action == "play_spotify_uri":
            from soco.plugins.sharelink import ShareLinkPlugin
            spotify_uri = cmd.get("uri", "")
            title       = cmd.get("title", spotify_uri)
            dev, rooms, was_grouped = _setup_rooms(cmd, devices)
            if not dev:
                result["message"] = f"Room '{rooms[0] if rooms else '?'}' not found. Available: {list(devices.keys())}"
            elif not spotify_uri:
                result["message"] = "No Spotify URI provided"
            else:
                uri_type  = "track" if ":track:" in spotify_uri else "album" if ":album:" in spotify_uri else "playlist"
                uri_id    = spotify_uri.split(":")[-1]
                share_url = f"https://open.spotify.com/{uri_type}/{uri_id}"
                # v2.52.2: this heavy container insert needs the same armor as play_next:
                # 30s mutation timeout + verify-after-timeout (Shed Arc timed out at 5s).
                with _queue_mutation_timeout():
                    dev.clear_queue()
                plugin    = ShareLinkPlugin(dev)
                try:
                    with _queue_mutation_timeout():
                        plugin.add_share_link_to_queue(share_url)
                except Exception as add_err:
                    log(f"play_spotify_uri: add raised ({add_err}); verifying whether insert landed...")
                    time.sleep(2.0)
                    try:
                        q_after = int(dev.queue_size)
                    except Exception:
                        q_after = 0
                    if q_after > 0:
                        log(f"play_spotify_uri: verify OK -- queue has {q_after} items after timeout; continuing")
                    else:
                        raise
                with _queue_mutation_timeout():
                    dev.play_from_queue(0)
                # v2.58 Phase B: fresh queue load -> freshen the stale-guard stamp
                _touch_queue(dev.player_name, "play_spotify_uri queue load")
                # v2.55: queue provenance — this queue now came from this container.
                # Playlists/albums get remembered (session naming); a bare track
                # replaces the queue with no container, so clear instead.
                if uri_type in ("playlist", "album"):
                    _set_queue_provenance(dev.player_name, spotify_uri, title, uri_type)
                    # v2.60 queue sources: fresh load -> chain restarts at this container
                    _reset_queue_sources(dev.player_name,
                        [{"type": uri_type, "name": title, "uri": spotify_uri}],
                        "play_spotify_uri load")
                else:
                    _clear_queue_provenance(dev.player_name, "queue replaced by single track")
                    _reset_queue_sources(dev.player_name,
                        [{"type": "tracks", "count": 1}], "play_spotify_uri single track")
                # Set play mode: shuffle + repeat controlled independently
                shuffle = cmd.get("shuffle", False)
                repeat = cmd.get("repeat", False)  # v2.45: default False (house rule: repeat off unless requested)
                if shuffle and repeat:
                    dev.play_mode = "SHUFFLE"           # shuffle + repeat all
                elif shuffle and not repeat:
                    dev.play_mode = "SHUFFLE_NOREPEAT"  # shuffle, no repeat
                elif not shuffle and repeat:
                    dev.play_mode = "REPEAT_ALL"        # no shuffle, repeat all
                else:
                    dev.play_mode = "NORMAL"            # no shuffle, no repeat
                mode_note = []
                if shuffle: mode_note.append("shuffled")
                if not repeat: mode_note.append("no repeat")
                mode_str = f", {' + '.join(mode_note)}" if mode_note else ""
                result["success"] = True
                room_label = " + ".join(rooms) if len(rooms) > 1 else rooms[0]
                grp_note = f" (unlinked from {', '.join(was_grouped)})" if was_grouped else ""
                result["message"] = f"Playing '{title}' (Spotify{mode_str}) in {room_label}{grp_note}"
                result["data"]    = {"title":title,"uri":spotify_uri,"share_url":share_url,"was_grouped_with":was_grouped,"room":rooms[0],"rooms":rooms}

        elif action in ("queue_next", "queue", "add_to_queue"):
            # Add to the Sonos queue WITHOUT clearing it. While something is PLAYING or PAUSED
            # this never changes what is heard. On a STOPPED coordinator it is NOT silent:
            # since v2.58 A1 the inserted track is started (see the stopped-queue branch
            # below) -- 2026-12-03, a "silent" test built on the old wording of this comment
            # played ~20 s in two Vashon rooms (Rule 38).
            # v2.75: with cmd.group_first the speakers were regrouped (audio keep) by
            # _group_first() before this branch; room/rooms now name the formed group.
            # v1.65: handles both Spotify URIs (ShareLinkPlugin) and raw Sonos URIs (DIDL metadata)
            from soco.plugins.sharelink import ShareLinkPlugin
            room        = cmd.get("room") or (cmd.get("rooms") or [None])[0]
            track_uri   = cmd.get("uri", "")
            title       = cmd.get("title", track_uri)
            q_artist    = cmd.get("artist", "")
            dev = devices.get(room)
            if not dev:
                result["message"] = f"Room '{room}' not found. Available: {list(devices.keys())}"
            elif not track_uri:
                result["message"] = "No URI provided"
            else:
                # DESIGN NOTE: Decode x-sonos-spotify: URIs to native spotify: format
                # so ShareLinkPlugin is used instead of raw DIDL (which causes "No Content")
                track_uri = _decode_sonos_spotify_uri(track_uri)
                is_spotify = track_uri.startswith("spotify:") or "open.spotify.com" in track_uri
                if is_spotify:
                    uri_type  = "track" if ":track:" in track_uri else "album" if ":album:" in track_uri else "playlist"
                    uri_id    = track_uri.split(":")[-1]
                    share_url = f"https://open.spotify.com/{uri_type}/{uri_id}"
                else:
                    share_url = None
                try:
                    if dev.group and dev.group.coordinator != dev:
                        coordinator = dev.group.coordinator
                    else:
                        coordinator = dev
                    # DESIGN NOTE: + button default is insert at next position.
                    # User expectation: "play this next" -- never silently append.
                    # v2.54 rider: explicit mode param — "next" (default) | "end".
                    # Page sends mode explicitly; absent mode keeps old behavior.
                    as_next = (str(cmd.get("mode", "next")).lower() != "end")
                    # v2.57 A1: log the mode on EVERY add, flagging defaulted mode.
                    # P0-F2: no page callsite passed mode before the queue sheet —
                    # every legacy "+" was silently insert-next. Explicit mode from
                    # the sheet ends the ambiguity; this log line proves which.
                    log(f"add_to_queue: mode={'next' if as_next else 'end'}"
                        f"{' (DEFAULTED — caller sent no mode)' if 'mode' not in cmd else ' (explicit)'}")

                    def _do_queue(coord, spotify, pos=None, next_flag=False):
                        """Queue a track -- Spotify via ShareLinkPlugin, others via add_uri_to_queue with DIDL.
                        v2.54 B1: RETURNS the SoCo return value (FirstTrackNumberEnqueued)
                        so _verified_queue_add can check actual placement."""
                        if spotify:
                            plugin = ShareLinkPlugin(coord)
                            if pos is not None:
                                return plugin.add_share_link_to_queue(share_url, position=pos)
                            elif next_flag:
                                return plugin.add_share_link_to_queue(share_url, as_next=True)
                            else:
                                return plugin.add_share_link_to_queue(share_url)
                        else:
                            # [DESIGN NOTE] Raw Sonos URI (Qobuz, Apple Music, etc.)
                            # Same DIDL-Lite approach as play_next -- proper item IDs for title display
                            from xml.sax.saxutils import escape as xml_escape
                            safe_title = xml_escape(title or "Unknown Track")
                            safe_uri = xml_escape(track_uri)
                            safe_artist = xml_escape(q_artist) if q_artist else ""
                            creator_tag = ('<dc:creator>' + safe_artist + '</dc:creator>') if safe_artist else ''
                            meta = (
                                '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
                                'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
                                'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/" '
                                'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
                                '<item id="R:0/0/0" parentID="R:0/0" restricted="true">'
                                '<dc:title>' + safe_title + '</dc:title>'
                                + creator_tag +
                                '<upnp:class>object.item.audioItem.musicTrack</upnp:class>'
                                '<res protocolInfo="*:*:*:*">' + safe_uri + '</res>'
                                '</item></DIDL-Lite>'
                            )
                            log(f"add_to_queue: DIDL meta for non-Spotify URI: {track_uri[:80]} artist={q_artist}")
                            if pos is not None:
                                return coord.add_uri_to_queue(uri=track_uri, didl_resource_meta_data=meta, position=pos)
                            elif next_flag:
                                return coord.add_uri_to_queue(uri=track_uri, didl_resource_meta_data=meta, as_next=True)
                            else:
                                return coord.add_uri_to_queue(uri=track_uri, didl_resource_meta_data=meta)

                    # v2.54 B1: every add goes through _verified_queue_add — this exact
                    # branch produced the 2026-07-29 Gravity's Angel misfile (appended to
                    # a stale queue tail while reporting success).
                    _qa_actual, _qa_placement = None, "direct"
                    _qo_pos_req = None
                    _b_converted_from, _b_queue_age, _b_trim_failed = None, "", False
                    # v2.58: read transport + queue shape BEFORE mutating — the
                    # stale-guard and the A1 auto-play fix both need the pre-state.
                    try:
                        _pre_state = coordinator.get_current_transport_info().get('current_transport_state', '')
                    except Exception as _ts_err:
                        log(f"add_to_queue: pre-add transport read did not succeed ({_ts_err}); treating as not-stopped")
                        _pre_state = ""
                    try:
                        _qo_before = int(coordinator.queue_size)
                    except Exception:
                        _qo_before = None
                    # v2.58 Phase B: STALE-QUEUE GUARD — insert-next mode on a
                    # STOPPED coordinator with a stale (>24h or unknown-age) queue
                    # converts to a full REPLACE via the proven load-then-trim.
                    # End/append mode is EXEMPT per D2 (locked): stays literal.
                    if as_next and _pre_state in ('STOPPED', 'NO_MEDIA_PRESENT') and (_qo_before or 0) > 0:
                        _sg_stale, _sg_age = _queue_is_stale(coordinator.player_name)
                        if _sg_stale:
                            log(f"[stale-guard] add_to_queue: {coordinator.player_name} stopped + queue stale ({_sg_age}, {_qo_before} rows) -- converting insert to REPLACE")
                            _b_converted_from, _b_queue_age = "add_to_queue", _sg_age
                        else:
                            log(f"[stale-guard] add_to_queue: {coordinator.player_name} stopped, queue fresh ({_sg_age}) -- literal insert")
                    if _b_converted_from:
                        # Conversion path: reuse replace_queue's proven internals
                        # (v2.62.3 _clear_then_load clears, adds, and PLAYS the
                        # new content — G2: auto-play starts the INSERTED track).
                        _qa_actual, _qa_placement, _b_trim_failed = _clear_then_load(
                            coordinator, lambda: _do_queue(coordinator, is_spotify),
                            label=" add_to_queue(stale->replace)")
                        if is_spotify and uri_type in ("album", "playlist"):
                            _set_queue_provenance(coordinator.player_name, track_uri, title, uri_type)
                            # v2.60 queue sources: conversion = replace -> chain restarts
                            _reset_queue_sources(coordinator.player_name,
                                [{"type": uri_type, "name": title, "uri": track_uri}],
                                "add_to_queue stale->replace")
                        else:
                            _clear_queue_provenance(coordinator.player_name, "stale queue replaced by add_to_queue")
                            _reset_queue_sources(coordinator.player_name,
                                [{"type": "tracks", "count": 1}], "add_to_queue stale->replace")
                        verb = "Replaced stale queue; playing"
                    elif as_next:
                        try:
                            info = coordinator.get_current_track_info()
                            current_pos = int(info.get('playlist_position', 0))
                            insert_pos = current_pos + 1
                            _qo_pos_req = insert_pos
                            log(f"Queueing as NEXT at position {insert_pos} (current={current_pos})")
                            _qa_actual, _qa_placement = _verified_queue_add(
                                coordinator, lambda: _do_queue(coordinator, is_spotify, pos=insert_pos),
                                insert_pos, label=" add_to_queue")
                        except Exception as pos_err:
                            log(f"Position-based queue failed ({pos_err}), falling back to as_next flag")
                            _qa_actual, _qa_placement = _verified_queue_add(
                                coordinator, lambda: _do_queue(coordinator, is_spotify, next_flag=True),
                                None, label=" add_to_queue")
                    else:
                        _qa_actual, _qa_placement = _verified_queue_add(
                            coordinator, lambda: _do_queue(coordinator, is_spotify),
                            None, label=" add_to_queue")
                    if not _b_converted_from:
                        # Auto-play if nothing was playing before the add
                        if _pre_state in ('STOPPED', 'NO_MEDIA_PRESENT'):
                            queue_size = coordinator.queue_size
                            if queue_size > 0:
                                # v2.58 A1 FIX (P1 finding #1): play the track we JUST
                                # ADDED (verified landed slot _qa_actual), NOT
                                # queue_size-1 — the old code started the TAIL of
                                # whatever stale queue existed.
                                _ap_slot = int(_qa_actual) if _qa_actual else queue_size
                                log(f"add_to_queue: transport {_pre_state} -> auto-playing landed slot {_ap_slot} of {queue_size} (A1: inserted track, not tail)")
                                coordinator.play_from_queue(_ap_slot - 1)
                                verb = "Queued + started"
                            else:
                                verb = "Queued next" if as_next else "Queued"
                        else:
                            verb = "Queued next" if as_next else "Queued"
                    # Verify queue after add
                    try:
                        qsize = coordinator.queue_size
                        result["data"] = {"title": title, "uri": track_uri, "share_url": share_url or track_uri, "queue_size": qsize, "room": room}
                    except:
                        result["data"] = {"title": title, "uri": track_uri, "share_url": share_url or track_uri, "room": room}
                    # v2.54 B1: surface actual placement — degraded must never look green
                    result["data"]["queued_at"] = _qa_actual
                    result["data"]["placement"] = _qa_placement
                    result["success"] = True
                    # v2.60 queue sources: non-conversion adds APPEND to the chain
                    # (the stale->replace branch already RESET it at replace time).
                    if not _b_converted_from:
                        if is_spotify and uri_type in ("album", "playlist"):
                            # v2.62 insert-range: playback (if any) already started above,
                            # so the expansion wait never delays the audible verb. Growth
                            # vs _qo_before = exactly how many rows this container owns.
                            _aq_n = (_expansion_count(coordinator, _qo_before, label=" add_to_queue")
                                     if isinstance(_qo_before, int) else None)
                            _append_queue_source(coordinator.player_name, uri_type, title, track_uri,
                                                 pos_start=_qa_actual, num_tracks=_aq_n)
                        else:
                            _append_queue_source(coordinator.player_name, "track")
                    _pl_note = ""
                    if _qa_placement == "reordered":
                        _pl_note = " [misfiled, recovered by reorder]"
                    elif _qa_placement == "degraded":
                        _pl_note = f" [WARNING: landed at queue slot {_qa_actual}, reorder failed]"
                    # v2.58 Phase B: honesty line + result fields on conversion
                    if _b_converted_from:
                        result["data"]["converted_from"] = _b_converted_from
                        result["data"]["queue_age"] = _b_queue_age
                        result["data"]["trim_failed"] = _b_trim_failed
                        _pl_note += f" [queue was stale ({_b_queue_age}) -- replaced instead of inserted]"
                        if _b_trim_failed:
                            _pl_note += " [WARNING: old queue rows not removed -- will be swept by next replace/clear]"
                    # v2.58 A7: [queue-op] line + coordinator/group fields (never raises)
                    result["data"].update(_queue_op_log(
                        "add_to_queue->replace_queue" if _b_converted_from else
                        ("add_to_queue(next)" if as_next else "add_to_queue(end)"),
                        room, coordinator, transport_state=_pre_state,
                        queue_before=_qo_before,
                        queue_after=result["data"].get("queue_size"),
                        pos_requested=_qo_pos_req, pos_landed=_qa_actual))
                    result["message"] = f"{verb} '{title}' in {room} (queue: {result['data'].get('queue_size', '?')} items){_pl_note}"
                    # v2.57: queue mutated without a track change — refresh queue_summary
                    try:
                        schedule_state_push()
                    except Exception:
                        pass
                except Exception as e:
                    result["message"] = f"Queue error: {e}"

        elif action == "play_next":
            # [DESIGN NOTE - play_next: queue-preserving play for ANY service]
            # "Play now" non-destructive: insert track at next queue position, then skip to it.
            # After track finishes, playback resumes from previous queue position.
            # Works with Spotify URIs (via ShareLinkPlugin) AND raw Sonos URIs like Qobuz/Apple Music
            # (via soco.add_uri_to_queue directly). This is the PRIMARY play action for all services.
            # If a stream (TuneIn, radio, line-in, TV) is playing, there's no queue to insert into,
            # so fall back to full play (clear queue, add, play from 0).
            from soco.plugins.sharelink import ShareLinkPlugin
            from xml.sax.saxutils import escape as xml_escape
            track_uri   = cmd.get("uri", "")
            title       = cmd.get("title", track_uri)
            cmd_artist  = cmd.get("artist", "")
            # Group rooms before playing — ensures all selected rooms play together.
            # _setup_rooms is incremental: no-op if already correct.
            dev, rooms, was_grouped = _setup_rooms(cmd, devices)
            if not dev:
                result["message"] = f"Room '{rooms[0] if rooms else '?'}' not found. Available: {list(devices.keys())}"
            elif not track_uri:
                result["message"] = "No URI provided"
            else:
                # DESIGN NOTE: Decode x-sonos-spotify: URIs to native spotify: format
                # so ShareLinkPlugin is used instead of raw DIDL (which causes "No Content")
                track_uri = _decode_sonos_spotify_uri(track_uri)
                # Determine if this is a Spotify URI (use ShareLinkPlugin) or raw Sonos URI (use add_uri_to_queue)
                is_spotify = track_uri.startswith("spotify:") or "open.spotify.com" in track_uri
                if is_spotify:
                    uri_type  = "track" if ":track:" in track_uri else "album" if ":album:" in track_uri else "playlist"
                    uri_id    = track_uri.split(":")[-1]
                    share_url = f"https://open.spotify.com/{uri_type}/{uri_id}"
                else:
                    share_url = None  # Raw Sonos URI -- no share link needed

                def _build_didl_meta(t, u, a=""):
                    """Build DIDL-Lite XML metadata for non-Spotify URIs.
                    Uses proper item IDs (R:0/0/0) so Sonos displays title/artist correctly."""
                    creator = ('<dc:creator>' + xml_escape(a) + '</dc:creator>') if a else ''
                    return (
                        '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
                        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
                        'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/" '
                        'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
                        '<item id="R:0/0/0" parentID="R:0/0" restricted="true">'
                        '<dc:title>' + xml_escape(t or "Unknown Track") + '</dc:title>'
                        + creator +
                        '<upnp:class>object.item.audioItem.musicTrack</upnp:class>'
                        '<res protocolInfo="*:*:*:*">' + xml_escape(u) + '</res>'
                        '</item></DIDL-Lite>'
                    )

                try:
                    coordinator = dev.group.coordinator if dev.group and dev.group.coordinator else dev
                    coordinator = _recheck_coordinator(coordinator, " play_next")  # v2.65
                    # Check if current source is a stream (no queue to insert into)
                    # v2.52.1: x-sonos-vli = live session source (Spotify Connect / AirPlay).
                    # Queue inserts are invisible on it and next() skips the PHONE's session
                    # instead of our queue (2026-07-20: played Walking On The Moon instead of
                    # 2 Klaxons). Treat it as a stream -> full play takes the transport back.
                    # v2.57: prefix list hoisted to module-level STREAM_URI_PREFIXES
                    # (shared with _build_queue_summary).
                    is_stream = False
                    try:
                        media_info = coordinator.avTransport.GetMediaInfo([('InstanceID', 0)])
                        current_uri = media_info.get('CurrentURI', '') or ''
                        is_stream = any(current_uri.lower().startswith(p) for p in STREAM_URI_PREFIXES)
                        if is_stream:
                            log(f"play_next: stream detected ({current_uri[:60]}), using full play instead of queue insert")
                    except Exception as mi_err:
                        log(f"play_next: GetMediaInfo failed ({mi_err}), assuming queue-based")

                    def _add_to_queue(coord, pos=None):
                        """Add track to queue -- Spotify via ShareLinkPlugin, others via add_uri_to_queue.
                        v2.54 B1: RETURNS FirstTrackNumberEnqueued for placement verification."""
                        if is_spotify:
                            plugin = ShareLinkPlugin(coord)
                            if pos is not None:
                                return plugin.add_share_link_to_queue(share_url, position=pos)
                            else:
                                return plugin.add_share_link_to_queue(share_url)
                        else:
                            meta = _build_didl_meta(title, track_uri, cmd_artist)
                            log(f"play_next: DIDL meta for non-Spotify URI: {track_uri[:80]} artist={cmd_artist}")
                            if pos is not None:
                                return coord.add_uri_to_queue(uri=track_uri, didl_resource_meta_data=meta, position=pos)
                            else:
                                return coord.add_uri_to_queue(uri=track_uri, didl_resource_meta_data=meta, as_next=True)

                    def _add_with_verify(coord, pos=None, before_size=None):
                        """v2.52: run the queue add under the 30s mutation timeout; if it
                        still raises, VERIFY whether the insert actually landed before
                        declaring failure (2026-07-20 Garage postmortem: the insert
                        succeeded server-side after our 5s hangup — silence + green toast).
                        v2.54 B1: also verifies PLACEMENT via _verified_queue_add.
                        Returns (actual_pos, placement) if the add landed; re-raises otherwise.
                        placement "unverified" = timeout-recovery path (size grew but slot unknown)."""
                        try:
                            with _queue_mutation_timeout():
                                return _verified_queue_add(coord, lambda: _add_to_queue(coord, pos),
                                                           pos, label=" play_next")
                        except Exception as add_err:
                            log(f"play_next: add raised ({add_err}); verifying whether insert landed...")
                            time.sleep(2)
                            try:
                                after = coord.queue_size
                            except Exception as qs_err:
                                log(f"play_next: queue_size verify failed ({qs_err}); re-raising original error")
                                raise add_err
                            if before_size is not None and after > before_size:
                                log(f"play_next: insert VERIFIED landed (queue {before_size} -> {after}); continuing to play")
                                return None, "unverified"
                            log(f"play_next: insert NOT found (queue {before_size} -> {after}); re-raising")
                            raise add_err

                    # v2.52: whole-playlist play REPLACES the queue (user decision 2026-07-20).
                    # Avoids multi-second re-index inserts into huge queues and endless queue bloat.
                    is_playlist_container = is_spotify and uri_type == "playlist"

                    _qa_actual, _qa_placement = None, "direct"  # v2.54 B1
                    # v2.58: Phase B conversion + A7 transparency tracking
                    _b_converted_from, _b_queue_age, _b_trim_failed = None, "", False
                    _qo_before, _qo_pos_req, _pre_state = None, None, ""
                    _pn_src_pending = None  # v2.62 insert-range: deferred container bookkeeping
                    if is_playlist_container:
                        try:
                            _q_before = coordinator.queue_size
                        except Exception:
                            _q_before = "?"
                        log(f"play_next: playlist container -> REPLACE queue (was {_q_before} tracks)")
                        with _queue_mutation_timeout():
                            coordinator.clear_queue()
                        _qa_actual, _qa_placement = _add_with_verify(coordinator, before_size=0)
                        coordinator.play_from_queue(0)
                        # v2.59.1: queue provenance — the playlist is now the active
                        # listening context. This branch predates v2.55 and never set
                        # it (2026-08-06 wes-alumni incident: a 2.5h-old play_album
                        # provenance pointer survived the replace and the overlay
                        # stamped a stale Apple Music album onto all 5 playlist plays).
                        # Mirrors play_spotify_uri / replace_queue container semantics;
                        # _set_queue_provenance also clears stale-Enqueued markers.
                        _set_queue_provenance(coordinator.player_name, track_uri, title, uri_type)
                        # v2.60 queue sources: playlist replace -> chain restarts
                        _reset_queue_sources(coordinator.player_name,
                            [{"type": uri_type, "name": title, "uri": track_uri}],
                            "play_next playlist replace")
                    elif is_stream:
                        # Stream active -- can't insert into queue; replace the stream
                        if is_spotify:
                            # v2.62.3: stream takeover replaces the queue via
                            # CLEAR-FIRST (Andrew, 2026-08-16 — supersedes the v2.58
                            # A2 load-then-trim here). On success the old queue was
                            # replaced anyway; a Sonos add failure now leaves an
                            # empty queue + clean error (accepted for replace
                            # semantics; resolution already happened upstream).
                            _qa_actual, _qa_placement, _pn_trim_failed = _clear_then_load(
                                coordinator, lambda: _add_to_queue(coordinator),
                                label=" play_next(stream)")
                            # v2.59.1 sibling fix (Rule 10 sweep with the playlist-REPLACE
                            # branch above): stream takeover replaces the queue content,
                            # so the old container is no longer the context. Albums keep
                            # provenance; a single track wipes it (play_spotify_uri
                            # semantics, v2.55). Playlists can't reach here (handled by
                            # is_playlist_container above).
                            if uri_type in ("album", "playlist"):
                                _set_queue_provenance(coordinator.player_name, track_uri, title, uri_type)
                                # v2.60 queue sources: stream takeover replaced the queue
                                _reset_queue_sources(coordinator.player_name,
                                    [{"type": uri_type, "name": title, "uri": track_uri}],
                                    "play_next stream takeover")
                            else:
                                _clear_queue_provenance(coordinator.player_name, "stream takeover by single track")
                                _reset_queue_sources(coordinator.player_name,
                                    [{"type": "tracks", "count": 1}], "play_next stream takeover")
                        else:
                            # Non-Spotify (Qobuz, Apple Music, etc.): play_uri() is more reliable
                            # than clear_queue + DIDL + play_from_queue which can silently fail
                            # (v1.87 fix: DIDL queue approach showed "Song [1/1]" with no audio)
                            meta = _build_didl_meta(title, track_uri, cmd_artist)
                            log(f"play_next: using play_uri() for non-Spotify stream replacement artist={cmd_artist}")
                            coordinator.play_uri(track_uri, meta, title=title or '')
                    else:
                        # Queue-based source -- insert at next position and skip
                        try:
                            _q_before = coordinator.queue_size
                        except Exception:
                            _q_before = None
                        _qo_before = _q_before
                        # v2.58 Phase B: STALE-QUEUE GUARD -- play_next on a STOPPED
                        # coordinator with a stale (>24h or unknown-age) queue converts
                        # to a full REPLACE (load-then-trim), so the track can never
                        # land inside forgotten leftovers (the exact geometry of the
                        # 2026-08-03 El Bueno -> Sister Sledge incident). Playing or
                        # stopped-but-fresh queues keep literal insert semantics.
                        try:
                            _pre_state = coordinator.get_current_transport_info().get('current_transport_state', '')
                        except Exception as _ts_err:
                            log(f"play_next: pre-insert transport read did not succeed ({_ts_err}); treating as not-stopped")
                            _pre_state = ""
                        if _pre_state in ('STOPPED', 'NO_MEDIA_PRESENT') and (_q_before or 0) > 0:
                            _sg_stale, _sg_age = _queue_is_stale(coordinator.player_name)
                            if _sg_stale:
                                log(f"[stale-guard] play_next: {coordinator.player_name} stopped + queue stale ({_sg_age}, {_q_before} rows) -- converting insert to REPLACE")
                                _b_converted_from, _b_queue_age = "play_next", _sg_age
                            else:
                                log(f"[stale-guard] play_next: {coordinator.player_name} stopped, queue fresh ({_sg_age}) -- literal insert")
                        if _b_converted_from:
                            # Conversion: reuse replace_queue's proven internals
                            # (v2.62.3 clear-first: clear -> add -> play).
                            # NOTE: pos stays EXPLICIT (queue_size+1, evaluated
                            # lazily AFTER the clear = 1) because
                            # _add_to_queue(pos=None) uses as_next=True for
                            # non-Spotify URIs, which misbehaves on an empty queue.
                            _qa_actual, _qa_placement, _b_trim_failed = _clear_then_load(
                                coordinator, lambda: _add_to_queue(coordinator, pos=coordinator.queue_size + 1),
                                label=" play_next(stale->replace)")
                            if is_spotify and uri_type in ("album", "playlist"):
                                _set_queue_provenance(coordinator.player_name, track_uri, title, uri_type)
                                # v2.60 queue sources: conversion = replace -> chain restarts
                                _reset_queue_sources(coordinator.player_name,
                                    [{"type": uri_type, "name": title, "uri": track_uri}],
                                    "play_next stale->replace")
                            else:
                                _clear_queue_provenance(coordinator.player_name, "stale queue replaced by play_next")
                                _reset_queue_sources(coordinator.player_name,
                                    [{"type": "tracks", "count": 1}], "play_next stale->replace")
                        else:
                            info = coordinator.get_current_track_info()
                            current_pos = int(info.get('playlist_position', 0))
                            insert_pos = current_pos + 1
                            _qo_pos_req = insert_pos
                            log(f"play_next: inserting at position {insert_pos} (current={current_pos}, queue_size={_q_before})")
                            _qa_actual, _qa_placement = _add_with_verify(coordinator, pos=insert_pos, before_size=_q_before)
                            # v2.59 C3 L1/Q6: queue inserts don't rewrite EnqueuedTransportURI,
                            # so capture will keep seeing the previous load's container.
                            # - Spotify ALBUM insert-play -> "insert_album" marker (same
                            #   geometry as play_album play-now; expected_album releases
                            #   L1 when the old queue resumes, T-C3.4).
                            # - Single track (spotify track or raw Sonos URI) ->
                            #   "inserted_track" marker (Q6, signed off): the injected
                            #   one-off gets NO container and NO provenance overlay —
                            #   honest no-context instead of the surrounding playlist.
                            #   Marker set even when Enqueued is empty/queue-typed: the
                            #   flag must still block the overlay for the injected track.
                            try:
                                _stale_enq = _read_enqueued_uri(coordinator)
                                if is_spotify and uri_type == "album":
                                    if (_stale_enq and not _stale_enq.startswith("x-rincon-queue:")
                                            and _stale_enq != track_uri):
                                        _set_stale_enqueued(coordinator.player_name, _stale_enq,
                                                            "insert_album",
                                                            expected_album=cmd.get("album") or title)
                                    else:
                                        log(f"play_next: no stale Enqueued to mark (enq='{_stale_enq[:60]}')")
                                else:
                                    _set_stale_enqueued(coordinator.player_name, _stale_enq,
                                                        "inserted_track",
                                                        expected_album=cmd.get("album", ""),
                                                        expected_uri=track_uri)
                            except Exception as _se_err:
                                log(f"play_next: stale-Enqueued marker set failed (benign): {_se_err}")
                            # v2.60 queue sources: literal insert APPENDS to the chain.
                            # v2.62: container appends DEFER to after playback start so
                            # the expansion wait (range receipt) never delays audio.
                            if is_spotify and uri_type in ("album", "playlist"):
                                _pn_src_pending = (uri_type, title, track_uri,
                                                   _q_before if isinstance(_q_before, int) else None)
                            else:
                                _append_queue_source(coordinator.player_name, "track")
                        if _b_converted_from:
                            pass  # playback already started by _clear_then_load
                        elif _qa_placement == "degraded" and _qa_actual:
                            # v2.54 B1: misfiled AND reorder failed — next() would play
                            # whatever occupies insert_pos, not our track. Play from the
                            # slot where the track ACTUALLY landed.
                            log(f"play_next: degraded placement -> play_from_queue({_qa_actual - 1})")
                            coordinator.play_from_queue(_qa_actual - 1)
                        else:
                            try:
                                coordinator.next()
                                # DESIGN NOTE: next() on a STOPPED speaker advances queue pointer
                                # but doesn't start playback. Check and force play if needed.
                                import time as _t; _t.sleep(0.3)
                                ts = coordinator.get_current_transport_info()
                                state = ts.get('current_transport_state', '')
                                if state != 'PLAYING':
                                    log(f"play_next: after next(), state={state} -> forcing play_from_queue({insert_pos - 1})")
                                    coordinator.play_from_queue(insert_pos - 1)
                            except Exception as skip_err:
                                # Any next() failure -- play the track we just inserted.
                                # v2.46 fix: was play_from_queue(0), which played the HEAD of
                                # the existing (possibly stale/foreign) queue instead of the
                                # inserted track. Cold speakers reject next() with UPnP 701,
                                # so this path fired and played leftover queue content.
                                log(f"play_next: next() failed ({skip_err}), falling back to play_from_queue({insert_pos - 1})")
                                coordinator.play_from_queue(insert_pos - 1)
                        # v2.62 insert-range: playback is rolling — now settle the
                        # deferred container bookkeeping with its verified receipt.
                        if _pn_src_pending:
                            _pn_type, _pn_title, _pn_uri, _pn_before = _pn_src_pending
                            _pn_n = (_expansion_count(coordinator, _pn_before, label=" play_next")
                                     if _pn_before is not None else None)
                            _append_queue_source(coordinator.player_name, _pn_type, _pn_title, _pn_uri,
                                                 pos_start=_qa_actual, num_tracks=_pn_n)
                    _enforce_repeat_default(coordinator, cmd, rooms[0] if rooms else "")  # v2.48.5 house rule

                    # v2.37: Cache metadata for non-Spotify URIs so get_track_info()
                    # can recover title/artist when Sonos DIDL comes back empty.
                    if not is_spotify and (title or cmd_artist):
                        _uri_metadata_cache[track_uri] = {
                            "title": title or "",
                            "artist": cmd_artist or "",
                            "album": cmd.get("album", "") or "",
                            "ts": time.time(),
                        }
                        log(f"play_next: cached metadata for {track_uri[:80]}: '{title}' - {cmd_artist}")

                    room_label = " + ".join(rooms) if len(rooms) > 1 else rooms[0]
                    grp_note = f" (unlinked from {', '.join(was_grouped)})" if was_grouped else ""
                    result["success"] = True
                    mode_note = "queue replace (playlist)" if is_playlist_container else ("full play (was stream)" if is_stream else ("queue replace (stale)" if _b_converted_from else "queue insert"))
                    svc_note = "spotify" if is_spotify else "native"

                    # DESIGN NOTE: If title is still a raw URI (e.g. "spotify:track:xxx"),
                    # Sonos hasn't resolved metadata yet. Wait briefly and re-poll.
                    artist = cmd.get("artist", "")
                    album = cmd.get("album", "")
                    if title.startswith("spotify:") or (not artist and title == track_uri):
                        time.sleep(2)
                        try:
                            resolved = get_track_info(coordinator)
                            if resolved and resolved.get("title") and not resolved["title"].startswith("spotify:"):
                                title = resolved["title"]
                                artist = artist or resolved.get("artist", "")
                                album = album or resolved.get("album", "")
                                log(f"play_next: resolved metadata after delay: '{title}' - {artist}")
                            else:
                                log(f"play_next: metadata still unresolved after 2s delay")
                        except Exception as resolve_err:
                            log(f"play_next: metadata resolve failed ({resolve_err})")

                    # v2.54 B1: surface placement — degraded must never look green
                    _pl_note = ""
                    if _qa_placement == "reordered":
                        _pl_note = " [misfiled, recovered by reorder]"
                    elif _qa_placement == "degraded":
                        _pl_note = f" [WARNING: landed at queue slot {_qa_actual}]"
                    # v2.58 Phase B: honesty line on stale-queue conversion
                    if _b_converted_from:
                        _pl_note += f" [queue was stale ({_b_queue_age}) -- replaced instead of inserted]"
                        if _b_trim_failed:
                            _pl_note += " [WARNING: old queue rows not removed -- will be swept by next replace/clear]"
                    result["message"] = f"Playing next: '{title}' in {room_label} [{mode_note}, {svc_note}]{grp_note}{_pl_note}"
                    result["data"] = {"title": title, "uri": track_uri, "share_url": share_url or track_uri,
                                      "was_grouped_with": was_grouped, "room": rooms[0], "rooms": rooms,
                                      "queued_at": _qa_actual, "placement": _qa_placement}
                    if _b_converted_from:
                        result["data"]["converted_from"] = _b_converted_from
                        result["data"]["queue_age"] = _b_queue_age
                        result["data"]["trim_failed"] = _b_trim_failed
                    # v2.58 A7: [queue-op] line + coordinator/group fields (never raises)
                    try:
                        _qo_after = int(coordinator.queue_size)
                    except Exception:
                        _qo_after = None
                    result["data"].update(_queue_op_log(
                        "play_next->replace_queue" if _b_converted_from else
                        ("play_next(playlist-replace)" if is_playlist_container else
                         ("play_next(stream)" if is_stream else "play_next")),
                        rooms[0] if rooms else "?", coordinator, transport_state=_pre_state,
                        queue_before=_qo_before, queue_after=_qo_after,
                        pos_requested=_qo_pos_req, pos_landed=_qa_actual))
                    # DESIGN NOTE: For non-Spotify URIs, Sonos may not report track metadata
                    # (shows "No Content" in Sonos app). The polling loop's get_track_info()
                    # returns None for empty titles -> no SSE now_playing fires.
                    # Fix: publish SSE immediately from command payload so browser updates.
                    # Also inject into _last_ui_track to prevent duplicate SSE from polling loop.
                    try:
                        service_name = "Spotify" if is_spotify else detect_service(track_uri, "")
                        # Minimal payload — bundler's _sse_enrich_state() adds
                        # play_modes, rooms_playing, client_id, version, etc.
                        np_data = {
                            "title": title, "artist": artist, "album": album,
                            "rooms": rooms, "service": service_name,
                            "uri": track_uri,
                        }
                        publish_ui_event("now_playing", np_data)
                        coord_name = coordinator.player_name
                        coord_key = f"{title}|{artist}|{track_uri}"
                        _last_ui_track[coord_name] = coord_key
                        # v2.44 CRITICAL FIX: retire the previously-playing track to history
                        # BEFORE overwriting room_state. Previously every commanded track
                        # change silently dropped one history row.
                        try:
                            _prev = room_state.get(coord_name)
                            if _prev and _prev.get("track_key") and _prev.get("started_at") and _prev["track_key"] != coord_key:
                                log(f"[history] play_next retiring previous track on {coord_name}: {_prev['track_key'][:80]}")
                                # v2.63: retire with the provenance the dying track STARTED
                                # under -- the live pointer was just replaced by this very
                                # command (retire-race fix; Cheek To Cheek incident).
                                _h7_post(_prev, coord_name, datetime.now(timezone.utc))   # [honest v2.78 H7] same call + the rooms that left this song earlier
                        except Exception as _re_err:
                            log(f"[history] WARNING: play_next retire failed: {_re_err}")
                        # Also inject into room_state so status_update SSE has correct data
                        # v2.63: prov_at_start = the provenance this command just set (the
                        # NEW track starts under the NEW container -- correct snapshot).
                        _prov_now = _get_queue_provenance(coord_name)
                        room_state[coord_name] = {
                            "track_key": coord_key,
                            "track_info": {
                                "title": title, "artist": artist, "album": album,
                                "uri": track_uri, "service": service_name,
                                "rooms": rooms, "coordinator": coord_name,
                            },
                            "started_at": datetime.now(timezone.utc),
                            "prov_at_start": dict(_prov_now) if _prov_now else None,
                        }
                    except Exception as sse_err:
                        log(f"play_next: SSE publish failed ({sse_err})")
                except Exception as e:
                    result["message"] = f"play_next error: {e}"

        elif action == "play_radio":
            # Play a list of Spotify track URIs as a "radio station"
            # Agent builds the list (from playlist tracks, album tracks, etc.)
            from soco.plugins.sharelink import ShareLinkPlugin
            uris = cmd.get("uris", [])
            title = cmd.get("title", "Radio")
            dev, rooms, was_grouped = _setup_rooms(cmd, devices)
            if not dev:
                result["message"] = f"Room '{rooms[0] if rooms else '?'}' not found. Available: {list(devices.keys())}"
            elif not uris:
                result["message"] = "No URIs provided"
            else:
                dev.clear_queue()
                plugin = ShareLinkPlugin(dev)
                added = 0
                for uri in uris:
                    try:
                        uri_type = "track" if ":track:" in uri else "album" if ":album:" in uri else "playlist"
                        uri_id = uri.split(":")[-1]
                        share_url = f"https://open.spotify.com/{uri_type}/{uri_id}"
                        plugin.add_share_link_to_queue(share_url)
                        added += 1
                    except Exception as e:
                        log(f"play_radio: failed to queue {uri}: {e}")
                if added > 0:
                    # v2.48.5: was hardcoded NORMAL; helper also honors explicit
                    # cmd['shuffle']/cmd['repeat'] (radio default: no shuffle, no repeat)
                    if cmd.get("shuffle") is None:
                        cmd["shuffle"] = False  # radio queues play in built order by default
                    _enforce_repeat_default(dev, cmd, rooms[0] if rooms else "")
                    dev.play_from_queue(0)
                    result["success"] = True
                    # v2.44: was f"...in {room}" -- NameError ('room' undefined) corrupted
                    # every play_radio result message and fired post_error despite success.
                    radio_room_label = " + ".join(rooms) if rooms else dev.player_name
                    result["message"] = f"Playing radio ({added} tracks) in {radio_room_label}: {title}"
                    result["data"] = {"title": title, "queued": added, "room": rooms[0] if rooms else dev.player_name, "rooms": rooms}
                else:
                    result["message"] = "Failed to queue any tracks"

        elif action == "play_uri":
            # DESIGN: Generic Sonos-native URI play -- replays a track on its ORIGINAL service.
            # Used by index.html when replaying Qobuz/Apple Music/TuneIn tracks from history.
            # The raw Sonos URI (e.g. x-sonos-http:song%3a1234.mp4?sid=204) is passed through
            # directly to soco.play_uri(), which Sonos resolves via the original service.
            # This avoids Spotify search fallback for non-Spotify content.
            # Future: Apple MusicKit Atmos detection could flag tracks for Apple Music replay.
            uri   = cmd.get("uri", "")
            title = cmd.get("title", uri)
            meta  = cmd.get("meta", "")
            # DESIGN: No regrouping -- rooms already set up via tile taps.
            dev, rooms = _find_coordinator(cmd, devices)
            if not dev:
                result["message"] = f"Room '{rooms[0] if rooms else '?'}' not found. Available: {list(devices.keys())}"
            elif not uri:
                result["message"] = "No URI provided"
            else:
                dev.play_uri(uri, meta=meta, title=title)
                _enforce_repeat_default(dev, cmd, rooms[0] if rooms else "")  # v2.48.5 house rule
                # v2.37: Cache metadata so polling can recover it when DIDL is empty
                if not uri.startswith("x-sonos-spotify:") and not uri.startswith("spotify:"):
                    _uri_metadata_cache[uri] = {
                        "title": title or "",
                        "artist": cmd.get("artist", "") or "",
                        "album": cmd.get("album", "") or "",
                        "ts": time.time(),
                    }
                    log(f"play_uri: cached metadata for {uri[:80]}: '{title}'")
                result["success"] = True
                room_label = " + ".join(rooms) if len(rooms) > 1 else rooms[0]
                result["message"] = f"Playing '{title}' in {room_label}"
                result["data"] = {"title": title, "uri": uri, "room": rooms[0], "rooms": rooms}

        elif action == "stop":
            # v2.45: accept "room" (singular) alias
            rooms = cmd.get("rooms") or ([cmd.get("room")] if cmd.get("room") else list(devices.keys()))
            if isinstance(rooms, str): rooms = [rooms]
            stopped = []
            for r in rooms:
                dev = devices.get(r)
                if dev:
                    try: dev.stop(); stopped.append(r)
                    except Exception as e: log(f"stop failed in {r}: {e}")
            if stopped:
                result["success"] = True
                result["message"] = f"Stopped: {', '.join(stopped)}"
                # v2.63 Bundle B: structured room list so the ingest can clear a
                # stale now-playing when a stop covers all playing rooms (the
                # rooms previously lived only inside the message string).
                result["data"] = {"rooms_stopped": stopped}
            else:
                result["success"] = False
                result["message"] = f"stop: no rooms matched (requested {rooms}, known: {sorted(devices.keys())})"

        elif action == "pause":
            # v2.45: accept "room" (singular) alias
            rooms = cmd.get("rooms") or ([cmd.get("room")] if cmd.get("room") else [])
            if isinstance(rooms, str): rooms = [rooms]
            # Deduplicate by coordinator — one call per group, not per room
            seen_coords = set()
            paused = []
            idle_skips = []  # v2.48.1: rooms where pause() raised (nothing playing)
            for r in rooms:
                dev = devices.get(r)
                if dev:
                    coord = dev.group.coordinator if dev.group else dev
                    if coord.player_name not in seen_coords:
                        seen_coords.add(coord.player_name)
                        try: coord.pause(); paused.append(r)
                        except Exception as e:
                            # UPnP "transition not available" = nothing playing; benign
                            idle_skips.append(r)
                            log(f"pause: {r} had nothing to pause (benign no-op): {e}")
                    else:
                        paused.append(r)
            if paused:
                result["success"] = True
                result["message"] = f"Paused: {', '.join(paused)}"
                result["data"] = {"rooms_paused": paused}  # v2.63 Bundle B (see stop)
            elif idle_skips:
                # v2.48.1: pausing an idle room is a successful no-op, not an error.
                # The old "no rooms matched" message was misleading (the room WAS known)
                # and tripped watchdog failed-command audits for a non-problem.
                result["success"] = True
                result["message"] = f"pause: nothing was playing in {', '.join(idle_skips)} — already idle (no-op)"
            else:
                result["success"] = False
                result["message"] = f"pause: no rooms matched (requested {rooms}, known: {sorted(devices.keys())})"

        elif action in ("resume", "play_resume"):
            # v2.45: accept "room" (singular) alias
            rooms = cmd.get("rooms") or ([cmd.get("room")] if cmd.get("room") else [])
            if isinstance(rooms, str): rooms = [rooms]
            # Deduplicate by coordinator — one call per group, not per room
            seen_coords = set()
            resumed = []
            for r in rooms:
                dev = devices.get(r)
                if dev:
                    coord = dev.group.coordinator if dev.group else dev
                    if coord.player_name not in seen_coords:
                        seen_coords.add(coord.player_name)
                        try: coord.play(); resumed.append(r)
                        except: pass
                    else:
                        resumed.append(r)
            if resumed:
                result["success"] = True
                result["message"] = f"Resumed: {', '.join(resumed)}"
            else:
                result["success"] = False
                result["message"] = f"resume: no rooms matched (requested {rooms}, known: {sorted(devices.keys())})"

        elif action == "next":
            # [honest v2.78 H5] was: success=True whatever happened (no room named, unknown
            # room, speaker raised). See _h5_skip for what is and is not a success now.
            result["success"], result["message"], result["data"] = _h5_skip(cmd, devices, "next")

        elif action == "previous":
            # [honest v2.78 H5] as `next` above
            result["success"], result["message"], result["data"] = _h5_skip(cmd, devices, "previous")

        elif action == "get_volume":
            vols = {}
            for rname, dev in devices.items():
                try: vols[rname] = dev.volume
                except: pass
            result["success"] = True
            result["data"] = vols
            result["message"] = f"Volume levels for {len(vols)} rooms"

        elif action in ("set_volume", "volume"):
            room   = cmd.get("room") or (cmd.get("rooms") or [None])[0]
            volume, _clamp_note = _clamp_volume(cmd.get("volume", 20), room)  # v2.72 ceiling
            dev    = devices.get(room)
            if dev:
                dev.volume = volume
                result["success"] = True
                result["message"] = f"Volume -> {volume} in {room}{_clamp_note}"
            else:
                result["message"] = f"Room '{room}' not found"

        elif action == "volume_up":
            vol_rooms = cmd.get("rooms") or ([cmd["room"]] if cmd.get("room") else [])
            step  = int(cmd.get("step", 10))
            msgs = []
            for room in vol_rooms:
                dev = devices.get(room)
                if dev:
                    if dev.mute:
                        dev.mute = False  # auto-unmute on volume up
                    new_vol, _cn = _clamp_volume(min(100, dev.volume + step), room)  # v2.72 ceiling
                    dev.volume = new_vol
                    msgs.append(f"{room} -> {new_vol}{_cn}")
                else:
                    msgs.append(f"'{room}' not found")
            result["success"] = bool(msgs)
            result["message"] = "Volume up: " + ", ".join(msgs) if msgs else "No rooms specified"

        elif action == "volume_down":
            vol_rooms = cmd.get("rooms") or ([cmd["room"]] if cmd.get("room") else [])
            step  = int(cmd.get("step", 10))
            msgs = []
            for room in vol_rooms:
                dev = devices.get(room)
                if dev:
                    new_vol = max(0, dev.volume - step)
                    dev.volume = new_vol
                    msgs.append(f"{room} -> {new_vol}")
                else:
                    msgs.append(f"'{room}' not found")
            result["success"] = bool(msgs)
            result["message"] = "Volume down: " + ", ".join(msgs) if msgs else "No rooms specified"

        elif action == "toggle_mute":
            room = cmd.get("room") or (cmd.get("rooms") or [None])[0]
            dev  = devices.get(room)
            if dev:
                new_mute = not dev.mute
                dev.mute = new_mute
                result["success"] = True
                result["message"] = f"{'Muted' if new_mute else 'Unmuted'} {room}"
            else:
                result["message"] = f"Room '{room}' not found"

        elif action == "cycle_repeat":
            room = cmd.get("room") or (cmd.get("rooms") or [None])[0]
            dev  = devices.get(room)
            if dev:
                # v2.63.1: play mode is a GROUP property — resolve to the live
                # coordinator like set_repeat/set_shuffle already do. Sending to a
                # grouped member raises UPnP 712 "Play mode not supported"
                # (2026-08-17 deck incident: the red toast the user saw).
                try:
                    _cr_coord = dev.group.coordinator if dev.group and dev.group.coordinator else dev
                    if _cr_coord.player_name != room:
                        log(f"cycle_repeat: '{room}' is a grouped member — resolved to coordinator '{_cr_coord.player_name}'")
                    dev, room = _cr_coord, _cr_coord.player_name
                except Exception as _cr_err:
                    log(f"cycle_repeat: coordinator resolve failed for '{room}' (using device as-is): {_cr_err}")
                try:
                    cur = dev.play_mode
                    # Cycle: NORMAL -> REPEAT_ALL -> REPEAT_ONE -> NORMAL
                    # Preserve shuffle state if active
                    cycle = {
                        "NORMAL": "REPEAT_ALL",
                        "REPEAT_ALL": "REPEAT_ONE",
                        "REPEAT_ONE": "NORMAL",
                        "SHUFFLE": "SHUFFLE",           # shuffle stays as-is
                        "SHUFFLE_NOREPEAT": "SHUFFLE",  # add repeat
                        "SHUFFLE_REPEAT_ONE": "SHUFFLE_NOREPEAT",  # remove repeat
                    }
                    new_mode = cycle.get(cur, "NORMAL")
                    dev.play_mode = new_mode
                    result["success"] = True
                    result["message"] = f"Repeat: {cur} -> {new_mode} in {room}"
                except Exception as e:
                    result["message"] = f"cycle_repeat error: {e}"
            else:
                result["message"] = f"Room '{room}' not found"

        elif action == "set_repeat":
            # v2.48.5: DETERMINISTIC repeat control (cycle_repeat is a blind 3-way
            # cycle — unusable for sweeps since you can't know the outcome without
            # reading state first). set_repeat is idempotent and fleet-sweep safe.
            # cmd: {"action":"set_repeat", "repeat": false|true|"one",
            #       "rooms": ["Room A", ...] | "all"}   (default: all rooms)
            # Preserves each group's shuffle state. Play mode is a GROUP property,
            # so targets are resolved to coordinators and deduped.
            rep = cmd.get("repeat", False)
            rooms_arg = cmd.get("rooms", "all")
            if isinstance(rooms_arg, str):
                target_rooms = list(devices.keys()) if rooms_arg.lower() == "all" else [rooms_arg]
            else:
                target_rooms = list(rooms_arg) if rooms_arg else list(devices.keys())
            coords, errors = {}, []
            for rname in target_rooms:
                d = devices.get(rname)
                if not d:
                    errors.append(f"{rname}: not found")
                    continue
                try:
                    c = d.group.coordinator if d.group and d.group.coordinator else d
                except Exception:
                    c = d
                coords[c.player_name] = c
            changed, unchanged = [], []
            for cname, c in coords.items():
                try:
                    cur = c.play_mode
                    shuffled = cur in ("SHUFFLE", "SHUFFLE_NOREPEAT", "SHUFFLE_REPEAT_ONE")
                    if rep == "one":
                        new_mode = "SHUFFLE_REPEAT_ONE" if shuffled else "REPEAT_ONE"
                    elif rep:
                        new_mode = "SHUFFLE" if shuffled else "REPEAT_ALL"
                    else:
                        new_mode = "SHUFFLE_NOREPEAT" if shuffled else "NORMAL"
                    if new_mode != cur:
                        c.play_mode = new_mode
                        changed.append(f"{cname}: {cur} -> {new_mode}")
                    else:
                        unchanged.append(cname)
                except Exception as e:
                    errors.append(f"{cname}: {e}")
            result["success"] = not errors
            result["message"] = (f"set_repeat({rep}): {len(changed)} changed, "
                                 f"{len(unchanged)} already correct"
                                 + (f", {len(errors)} errors" if errors else ""))
            result["data"] = {"changed": changed, "unchanged": unchanged, "errors": errors}
            log(f"set_repeat: {result['message']}" + (f" | {changed}" if changed else ""))

        elif action == "set_shuffle":
            # v2.55: DETERMINISTIC shuffle control — idempotent mirror of set_repeat
            # (user request 2026-07-30: shuffle button next to play/pause).
            # cmd: {"action":"set_shuffle", "shuffle": true|false,
            #       "rooms": ["Room A", ...] | "all"}   (default: all rooms)
            # Preserves each group's repeat state. Play mode is a GROUP property,
            # so targets are resolved to coordinators and deduped.
            shuf = bool(cmd.get("shuffle", False))
            rooms_arg = cmd.get("rooms", "all")
            if isinstance(rooms_arg, str):
                target_rooms = list(devices.keys()) if rooms_arg.lower() == "all" else [rooms_arg]
            else:
                target_rooms = list(rooms_arg) if rooms_arg else list(devices.keys())
            coords, errors = {}, []
            for rname in target_rooms:
                d = devices.get(rname)
                if not d:
                    errors.append(f"{rname}: not found")
                    continue
                try:
                    c = d.group.coordinator if d.group and d.group.coordinator else d
                except Exception:
                    c = d
                coords[c.player_name] = c
            changed, unchanged = [], []
            for cname, c in coords.items():
                try:
                    cur = c.play_mode
                    rep_one = cur in ("REPEAT_ONE", "SHUFFLE_REPEAT_ONE")
                    rep_all = cur in ("REPEAT_ALL", "SHUFFLE")
                    if shuf:
                        new_mode = "SHUFFLE_REPEAT_ONE" if rep_one else ("SHUFFLE" if rep_all else "SHUFFLE_NOREPEAT")
                    else:
                        new_mode = "REPEAT_ONE" if rep_one else ("REPEAT_ALL" if rep_all else "NORMAL")
                    if new_mode != cur:
                        c.play_mode = new_mode
                        changed.append(f"{cname}: {cur} -> {new_mode}")
                    else:
                        unchanged.append(cname)
                except Exception as e:
                    errors.append(f"{cname}: {e}")
            result["success"] = not errors
            result["message"] = (f"set_shuffle({shuf}): {len(changed)} changed, "
                                 f"{len(unchanged)} already correct"
                                 + (f", {len(errors)} errors" if errors else ""))
            result["data"] = {"changed": changed, "unchanged": unchanged, "errors": errors}
            log(f"set_shuffle: {result['message']}" + (f" | {changed}" if changed else ""))

        elif action == "get_services":
            room = cmd.get("room") or (cmd.get("rooms") or [None])[0]
            dev  = devices.get(room) if room else next(iter(devices.values()), None)
            out  = {"speaker": room, "services": [], "soco_accounts": []}
            try:
                from soco import music_services as ms_mod
                try:
                    for svc in ms_mod.get_all_music_services():
                        out["soco_accounts"].append({"name":svc.get("Name",""),"service_id":svc.get("Id","")})
                except Exception as e:
                    out["soco_accounts_error"] = str(e)
                if dev:
                    try:
                        for svc in dev.music_services.get_available_services():
                            entry = {"name":getattr(svc,"service_name",str(svc)),"service_id":getattr(svc,"service_id",None)}
                            try:
                                acct = svc.account
                                entry["account_sn"]       = acct.serial_number if acct else None
                                entry["account_username"] = acct.username      if acct else None
                            except: pass
                            out["services"].append(entry)
                    except Exception as e:
                        out["services_error"] = str(e)
                    try:
                        info = dev.get_current_track_info()
                        out["current_track_uri"]   = info.get("uri","")
                        out["current_track_title"] = info.get("title","")
                    except Exception as e:
                        out["current_track_error"] = str(e)
                result["success"] = True
                result["message"] = f"Services on '{room}'"
                result["data"]    = out
            except Exception as e:
                result["message"] = f"get_services error: {e}"

        elif action == "refresh":
            # Force Sonos re-discovery to get fresh topology (group state, rooms playing).
            # Typically sent by the UI refresh button.
            try:
                import soco as _soco
                fresh = {}
                for dev in _soco.discover(timeout=5) or []:
                    try:
                        fresh[dev.player_name] = dev
                    except Exception:
                        pass
                current_devices_by_name = fresh
                log(f"[refresh] Re-discovered {len(fresh)} speakers: {sorted(fresh.keys())}")
                # v2.53: rebuild the poll snapshot NOW from fresh coordinators so the
                # state push below carries current group topology — before this, the
                # snapshot (incl. groups) stayed stale until the next poll cycle and
                # the 🔄 button confirmed with old chip state.
                try:
                    _fresh_coords = []
                    for _d in fresh.values():
                        try:
                            _g = _d.group
                            if _g and _d == _g.coordinator:
                                _fresh_coords.append(_d)
                        except Exception:
                            pass
                    _build_poll_snapshot(_fresh_coords)
                    log(f"[refresh] Snapshot rebuilt: {len(_fresh_coords)} coordinator(s), "
                        f"{len(_poll_snapshot.get('groups', []))} group(s)")
                except Exception as e_snap:
                    log(f"[refresh] Snapshot rebuild failed (will heal next poll): {e_snap}")
                # Immediately push fresh state so UI reload gets accurate rooms_playing
                try:
                    _do_state_push()
                    log(f"[refresh] State pushed after re-discovery")
                except Exception as e2:
                    log(f"[refresh] State push failed: {e2}")
                # v2.48.3: unconditional SSE confirmation. The page's 🔄 pending UX
                # (p2.44 U-M12) waits for a status_update; the change-driven gate
                # stays silent when a refresh finds nothing new (the usual case),
                # which made the page falsely warn "client may be offline".
                # A user-initiated refresh always deserves an explicit reply.
                try:
                    publish_ui_event("status_update", {})
                    log("[refresh] status_update SSE pushed (UI confirmation)")
                except Exception as e3:
                    log(f"[refresh] SSE confirm push failed: {e3}")
                result["success"] = True
                result["message"] = f"Refreshed: {len(fresh)} speakers"
            except Exception as e:
                result["message"] = f"refresh error: {e}"

        elif action == "replace_queue":
            # v2.62.3 queue replace: CLEAR-FIRST (Andrew, 2026-08-16 — supersedes
            # v2.57 LOAD-THEN-TRIM/F1 and the v2.62.2 misfile-aware trim).
            # URI-carrying content only (spotify: track/album/playlist via
            # ShareLink; raw Sonos URIs via DIDL). Qobuz/Apple named albums route
            # through play_album with replace:true (shared resolution). Sequence:
            # resolve (already done above) -> clear shuffle -> clear_queue ->
            # verified add (lands at row 1 deterministically) -> play row 1.
            # A Sonos add failure after the clear leaves an empty queue + clean
            # error — accepted for replace, which is destructive by intent.
            # Sheet contract (D6): coordinator-resolve, NEVER regroup -- unless the
            # caller opted in with group_first (v2.75): then _group_first() has already
            # formed the group and re-aimed room/rooms at its coordinator before we get here.
            from soco.plugins.sharelink import ShareLinkPlugin
            from xml.sax.saxutils import escape as _rq_xml_escape
            room       = cmd.get("room") or (cmd.get("rooms") or [None])[0]
            track_uri  = cmd.get("uri", "")
            title      = cmd.get("title", track_uri)
            rq_artist  = cmd.get("artist", "")
            dev = devices.get(room)
            if not dev:
                result["message"] = f"Room '{room}' not found. Available: {list(devices.keys())}"
            elif not track_uri:
                result["message"] = "No URI provided (named-album replace goes through play_album with replace:true)"
            else:
                track_uri = _decode_sonos_spotify_uri(track_uri)
                is_spotify = track_uri.startswith("spotify:") or "open.spotify.com" in track_uri
                if is_spotify:
                    uri_type = "track" if ":track:" in track_uri else "album" if ":album:" in track_uri else "playlist"
                    share_url = f"https://open.spotify.com/{uri_type}/{track_uri.split(':')[-1]}"
                else:
                    uri_type, share_url = "track", None
                # [honest v2.78 H1] how far the replace got: None = nothing destructive sent yet,
                # "sent" = clear_queue called, "done" = it returned, "loaded" = new music is in.
                # The except below words its message from this instead of always saying "untouched".
                _h1_stage = None
                try:
                    coordinator = dev.group.coordinator if dev.group and dev.group.coordinator else dev
                    coordinator = _recheck_coordinator(coordinator, " replace_queue")  # v2.65
                    # v2.62.3 clear-first: shuffle off first (house rule: replace
                    # = fresh intent). Raises here -> E1, queue untouched.
                    _clear_shuffle_for_queue_mutation(coordinator, label=" replace_queue")
                    old_len = coordinator.queue_size  # reported in the result message
                    def _rq_add():
                        if is_spotify:
                            return ShareLinkPlugin(coordinator).add_share_link_to_queue(share_url)
                        creator = ('<dc:creator>' + _rq_xml_escape(rq_artist) + '</dc:creator>') if rq_artist else ''
                        meta = ('<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
                                'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
                                'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/" '
                                'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
                                '<item id="R:0/0/0" parentID="R:0/0" restricted="true">'
                                '<dc:title>' + _rq_xml_escape(title or "Unknown Track") + '</dc:title>'
                                + creator +
                                '<upnp:class>object.item.audioItem.musicTrack</upnp:class>'
                                '<res protocolInfo="*:*:*:*">' + _rq_xml_escape(track_uri) + '</res>'
                                '</item></DIDL-Lite>')
                        return coordinator.add_uri_to_queue(uri=track_uri, didl_resource_meta_data=meta)
                    _h1_stage = "sent"      # [honest v2.78 H1] from here on the old queue may be gone
                    coordinator.clear_queue()
                    _h1_stage = "done"
                    log(f"replace_queue: cleared {old_len} old rows on {coordinator.player_name}; adding new content")
                    with _queue_mutation_timeout():
                        _rq_pos, _rq_plc = _verified_queue_add(coordinator, _rq_add, None, label=" replace_queue")
                    _h1_stage = "loaded"
                    first_new = _rq_pos or 1
                    _rq_trim_failed = False  # v2.62.3: no trim step; kept for result-shape compatibility
                    coordinator.play_from_queue(first_new - 1)
                    _enforce_repeat_default(coordinator, cmd, room)  # house rule
                    # Provenance: containers become the active context; a single
                    # track wipes it (mirrors play_spotify_uri semantics, v2.55).
                    if is_spotify and uri_type in ("album", "playlist"):
                        _set_queue_provenance(coordinator.player_name, track_uri, title, uri_type)
                        # v2.60 queue sources: replace -> chain restarts
                        _reset_queue_sources(coordinator.player_name,
                            [{"type": uri_type, "name": title, "uri": track_uri}],
                            "replace_queue")
                    else:
                        _clear_queue_provenance(coordinator.player_name, "queue replaced by single track")
                        _reset_queue_sources(coordinator.player_name,
                            [{"type": "tracks", "count": 1}], "replace_queue single track")
                    result["success"] = True
                    result["message"] = f"Replaced queue with '{title}' in {room} ({old_len} old rows cleared)"
                    result["data"] = {"title": title, "uri": track_uri, "room": room,
                                      "coordinator": coordinator.player_name,
                                      "old_len": old_len, "queued_at": _rq_pos,
                                      "placement": _rq_plc, "trim_failed": _rq_trim_failed}
                    # v2.58 A7: [queue-op] line + coordinator/group fields (never raises)
                    try:
                        _qo_after = int(coordinator.queue_size)
                    except Exception:
                        _qo_after = None
                    result["data"].update(_queue_op_log(
                        "replace_queue", room, coordinator,
                        queue_before=old_len, queue_after=_qo_after,
                        pos_requested=1, pos_landed=_rq_pos))
                    try:
                        publish_ui_event("status_update", {})
                        schedule_state_push()  # refresh queue_summary
                    except Exception as _rq_sse:
                        log(f"replace_queue: SSE/state push failed: {_rq_sse}")
                except Exception as e:
                    # E1: something raised BEFORE the clear (queue unreadable, shuffle not
                    # cleared) -- old queue untouched, old music keeps playing.
                    # [honest v2.78 H1] v2.62.3 made the replace clear FIRST, and this message
                    # went on saying "queue untouched" for a failure AFTER the clear (Vashon,
                    # 1 Dec 2026: queue gone, music stopped, message said untouched). Now the
                    # speaker is asked what the queue holds and the message says that.
                    if _h1_stage is None:
                        result["message"] = f"replace_queue error (queue untouched): {e}"
                        # the page's own words for this case (see data.ui_message at the tail of
                        # execute_command): true here -- clear_queue was never called
                        result["data"] = {"ui_message": "replace_queue error: the queue was not changed "
                                                        "(nothing was cleared, nothing was added)"}
                    elif result.get("success"):
                        # the replace itself completed (flag already set); only a follow-up
                        # step (result fields, live message) raised: do not call it a failure
                        result["message"] = (f"{result.get('message') or 'Replaced queue'} "
                                             f"(a follow-up step did not complete: {str(e)[:120]})")
                        log(f"{_HONEST_MARKER} H1 replace_queue: replaced and playing; a follow-up step raised: {e}")
                    else:
                        _h1 = _h1_after_failed_clear(coordinator, old_len, _h1_stage, " replace_queue")
                        # what the queue holds comes FIRST and outside brackets, the raw cause last
                        # (this full text is what the ring and the log keep).
                        # The PAGE gets the same words WITHOUT the cause (data.ui_message, used by
                        # the command_error step at the tail of execute_command): the page looks
                        # for known technical texts anywhere in what it is sent and shows a stock
                        # sentence for the first one it finds, so "... Cause: UPnP Error 800" would
                        # be shown as "the speaker would not take that music" and the part about
                        # the queue would be lost (page p3.77, QF.plain).
                        result["message"] = f"replace_queue error: {_h1['words']}. Cause: {e}"
                        result["data"] = {"queue_cleared": _h1["cleared"], "queue_after": _h1["after"],
                                          "coordinator": _h1["coordinator"],
                                          "old_len": old_len if isinstance(old_len, int) else None,
                                          "ui_message": f"replace_queue error: {_h1['words']}"}

        elif action == "truncate_queue":
            # v2.57 queue management (§3.2): remove everything AFTER the current
            # track. Idempotent (E3): nothing after current -> success, removed:0.
            # Does NOT touch provenance (the queue head is unchanged).
            room = cmd.get("room") or (cmd.get("rooms") or [None])[0]
            dev  = devices.get(room)
            if dev:
                # v2.63.1: the queue lives on the COORDINATOR — resolve like
                # replace_queue does (Rule 10 sibling of the cycle_repeat 712 bug).
                try:
                    _tq_c = dev.group.coordinator if dev.group and dev.group.coordinator else dev
                    if _tq_c.player_name != room:
                        log(f"truncate_queue: '{room}' is a grouped member — resolved to coordinator '{_tq_c.player_name}'")
                    dev, room = _tq_c, _tq_c.player_name
                except Exception as _tq_err:
                    log(f"truncate_queue: coordinator resolve failed for '{room}' (using device as-is): {_tq_err}")
            if not dev:
                result["message"] = f"Room '{room}' not found. Available: {list(devices.keys())}"
            else:
                try:
                    coordinator = dev.group.coordinator if dev.group and dev.group.coordinator else dev
                    qsize = coordinator.queue_size
                    cur_pos = 0
                    try:
                        cur_pos = int(coordinator.get_current_track_info().get("playlist_position", 0))
                    except Exception:
                        pass
                    if cur_pos <= 0:
                        # Queue not the active source (stream/idle) — "after current"
                        # is undefined; refuse to guess (idempotent no-op).
                        result["success"] = True
                        result["message"] = f"No current track in {room}'s queue — nothing truncated"
                        result["data"] = {"room": room, "removed": 0, "queue_size": qsize}
                    elif qsize > cur_pos:
                        removed = qsize - cur_pos
                        with _queue_mutation_timeout():
                            coordinator.avTransport.RemoveTrackRangeFromQueue([
                                ("InstanceID", 0), ("UpdateID", 0),
                                ("StartingIndex", cur_pos + 1), ("NumberOfTracks", removed)])
                        log(f"truncate_queue: {coordinator.player_name} removed {removed} rows after pos {cur_pos}")
                        result["success"] = True
                        result["message"] = f"Truncated queue in {room}: {removed} tracks after current removed"
                        result["data"] = {"room": room, "coordinator": coordinator.player_name,
                                          "removed": removed, "queue_size": cur_pos, "current_pos": cur_pos}
                    else:
                        result["success"] = True
                        result["message"] = "Nothing after current track"
                        result["data"] = {"room": room, "removed": 0, "queue_size": qsize, "current_pos": cur_pos}
                    # v2.58 Phase B: an actual truncation is a queue mutation ->
                    # freshen the stale-guard stamp (no-op branches don't touch)
                    if result["data"].get("removed"):
                        _touch_queue(coordinator.player_name, "truncate_queue")
                        # v2.60 queue sources: everything AFTER current was dropped —
                        # later adds are gone; only the head (loaded) entry stays honest.
                        _reset_queue_sources(coordinator.player_name,
                            _get_queue_sources(coordinator.player_name)[:1],
                            "truncate_queue (adds after current dropped)")
                    # v2.58 A7: [queue-op] line + coordinator/group fields (never raises)
                    result["data"].update(_queue_op_log(
                        "truncate_queue", room, coordinator,
                        queue_before=qsize,
                        queue_after=qsize - result["data"].get("removed", 0)))
                    try:
                        publish_ui_event("status_update", {})
                        schedule_state_push()  # refresh queue_summary
                    except Exception as _tq_sse:
                        log(f"truncate_queue: SSE/state push failed: {_tq_sse}")
                except Exception as e:
                    result["message"] = f"truncate_queue error: {e}"

        elif action == "clear_queue":
            # v2.52: UI settings button — wipe the target room's Sonos queue.
            # If the queue is the active source, Sonos stops playback (expected).
            room = cmd.get("room") or (cmd.get("rooms") or [None])[0]
            dev  = devices.get(room)
            if dev:
                # v2.63.1: the queue lives on the COORDINATOR — resolve like
                # replace_queue does (Rule 10 sibling of the cycle_repeat 712 bug).
                try:
                    _cq_c = dev.group.coordinator if dev.group and dev.group.coordinator else dev
                    if _cq_c.player_name != room:
                        log(f"clear_queue: '{room}' is a grouped member — resolved to coordinator '{_cq_c.player_name}'")
                    dev, room = _cq_c, _cq_c.player_name
                except Exception as _cq_err:
                    log(f"clear_queue: coordinator resolve failed for '{room}' (using device as-is): {_cq_err}")
            if not dev:
                result["message"] = f"Room '{room}' not found. Available: {list(devices.keys())}"
            else:
                try:
                    coordinator = dev.group.coordinator if dev.group and dev.group.coordinator else dev
                    try:
                        _q_before = coordinator.queue_size
                    except Exception:
                        _q_before = "?"
                    with _queue_mutation_timeout():
                        coordinator.clear_queue()
                    _clear_queue_provenance(coordinator.player_name, "clear_queue command")  # v2.55
                    _reset_queue_sources(coordinator.player_name, [], "clear_queue command")  # v2.60
                    _touch_queue(coordinator.player_name, "clear_queue")  # v2.58 Phase B: mutation -> touch
                    log(f"clear_queue: {coordinator.player_name} queue cleared ({_q_before} tracks removed)")
                    result["success"] = True
                    result["message"] = f"Queue cleared in {room} ({_q_before} tracks removed)"
                    result["data"] = {"room": room, "coordinator": coordinator.player_name, "tracks_removed": _q_before}
                    # v2.58 A7: [queue-op] line + coordinator/group fields (never raises)
                    result["data"].update(_queue_op_log(
                        "clear_queue", room, coordinator,
                        queue_before=_q_before if isinstance(_q_before, int) else None,
                        queue_after=0))
                    try:
                        publish_ui_event("status_update", {})
                        schedule_state_push()  # v2.57: refresh queue_summary
                    except Exception as _cq_sse:
                        log(f"clear_queue: SSE push failed: {_cq_sse}")
                except Exception as e:
                    result["message"] = f"clear_queue error: {e}"

        elif action == "get_queue":
            room = cmd.get("room") or (cmd.get("rooms") or [None])[0]
            dev  = devices.get(room)
            if not dev:
                result["message"] = f"Room '{room}' not found. Available: {list(devices.keys())}"
            else:
                try:
                    # Use coordinator if room is in a group
                    if dev.group and dev.group.coordinator != dev:
                        coordinator = dev.group.coordinator
                    else:
                        coordinator = dev
                    queue = coordinator.get_queue(max_items=100)
                    # Get current track position
                    track_info = coordinator.get_current_track_info()
                    current_pos = int(track_info.get("playlist_position", "0"))
                    transport = coordinator.get_current_transport_info()
                    state = transport.get("current_transport_state", "UNKNOWN")
                    items = []
                    for i, item in enumerate(queue):
                        entry = {
                            "position": i + 1,
                            "title": getattr(item, "title", ""),
                            "artist": getattr(item, "creator", ""),
                            "album": getattr(item, "album", ""),
                        }
                        if i + 1 == current_pos:
                            entry["now_playing"] = True
                        items.append(entry)
                    result["success"] = True
                    result["message"] = f"Queue for {room}: {len(items)} tracks (pos {current_pos}, {state})"
                    result["data"] = {
                        "room": room,
                        "coordinator": coordinator.player_name,
                        "queue_size": len(items),
                        "current_position": current_pos,
                        "transport_state": state,
                        "items": items,
                    }
                except Exception as e:
                    result["message"] = f"get_queue error: {e}"

        else:
            result["message"] = f"Unknown action: {action}"

    except Exception as e:
        result["message"] = f"Error: {e}"
        post_error(f"Command error ({action}): {e}", context=f"cmd_id={cmd_id}", module="sonos")

    # v2.76 resolve: say what the lookup found in the verb's own result (ring, ledger).
    if _rs_data and not _rs_block:
        try:
            result["message"] = f"{result.get('message', '')} | {_rs_note}"
            if not isinstance(result.get("data"), dict):
                result["data"] = {} if result.get("data") is None else {"value": result["data"]}
            result["data"]["resolved"] = _rs_data
        except Exception as _rs_err:
            log(f"{_RESOLVE_MARKER} result annotation failed (benign): {_rs_err}")

    # v2.75 group-first: say what was formed in the verb's own result (toast, ring, ledger)
    # and tell the page over SSE. Never raises.
    if _gf_ran:
        try:
            if not _gf_block:
                result["message"] = f"{result.get('message', '')} | {_gf_note}"
                if not isinstance(result.get("data"), dict):
                    result["data"] = {} if result.get("data") is None else {"value": result["data"]}
                result["data"]["group_first"] = {
                    "formed": True, "requested": cmd.get("_gf_requested_rooms"),
                    "coordinator": (_gf_res or {}).get("coordinator"), "members": (_gf_res or {}).get("members"),
                    "changed": (_gf_res or {}).get("changed"), "case": (_gf_res or {}).get("case"),
                    "moved_from": (_gf_res or {}).get("delegated_from"), "settle_s": (_gf_res or {}).get("settle_s"),
                    "elapsed_s": (_gf_res or {}).get("elapsed_s")}
            publish_ui_event("group_first_result", {"group_first": {
                "action": action, "formed": not _gf_block, "verb_ok": bool(result.get("success")),
                "cmd_ts": cmd.get("cmd_ts", ""), "note": _gf_note[:200],
                "coordinator": (_gf_res or {}).get("coordinator"), "members": (_gf_res or {}).get("members"),
                "moved_from": (_gf_res or {}).get("delegated_from")}}, urgent=True)   # v2.76: answer to a + menu tap
            publish_ui_event("status_update", {})
        except Exception as _gf_err:
            log(f"{_GF_MARKER} result annotation failed (benign): {_gf_err}")

    # Stamp t_playing immediately after successful play command execution
    if result.get("success") and action in ("play_spotify_uri", "play_album", "play", "play_radio",
                                             "play_next", "play_uri", "queue_next", "queue", "add_to_queue", "search_and_play",
                                             "replace_queue"):  # v2.57
        result["t_playing"] = now_iso()

    # v2.73 R11: play-start verification replaces the blind 2-s post-play sleep.
    if result.get("success") and action in _PLAY_VERIFY_ACTIONS:
        try:
            _pv_ok, _pv_note = _verify_play_started(cmd, devices, action)
        except Exception as _pv_err:
            _pv_ok, _pv_note = True, f"verify skipped ({str(_pv_err)[:80]})"
        _t_pv = time.time() if (_pv_ok and _pv_note.startswith("PLAYING")) else None   # [fast-status v2.77]
        if not isinstance(result.get("data"), dict):
            result["data"] = {} if result.get("data") is None else {"value": result["data"]}
        result["data"]["play_verified"] = bool(_pv_ok) and _pv_note.startswith("PLAYING")
        result["data"]["play_verify_note"] = _pv_note
        log(f"[play-verify v2.73] {action}: {_pv_note}")
        if not _pv_ok:
            result["success"] = False
            result["message"] = f"{result.get('message', '')} | {_pv_note}"
            post_error(f"{action}: {_pv_note}", context=f"rooms={cmd.get('rooms') or cmd.get('room')} cmd_ts={cmd.get('cmd_ts')}", module="sonos")

    # [fast-status v2.77] the answer to a play/queue tap carries that group's state and
    # queue NOW: one fresh read of the one group, one urgent live message. Placed AFTER the
    # play-start check on purpose ("playing" in it is something this program saw) and
    # BEFORE command_error below, so a failure's red toast shares the same message.
    # Never raises, never changes `result`.
    _fast_after_command(cmd, action, result, current_devices_by_name, _t_cmd0, _t_pv,
                        refused=_rs_block, regroup_failed=_gf_block)

    # Piggyback heartbeat + any buffered history on this command result
    result["heartbeat"] = heartbeat_fields()

    # Ensure the just-commanded room appears in rooms_playing after a successful play
    if result.get("success") and action in ("play_spotify_uri", "play_album", "play", "play_next", "play_uri"):
        rp = result["heartbeat"].get("rooms_playing", [])
        cmd_room = result.get("data", {}).get("room") if isinstance(result.get("data"), dict) else None
        if not cmd_room:
            # Extract room from the action's rooms list if data doesn't have it
            cmd_room = result.get("data", {}).get("rooms", [None])[0] if isinstance(result.get("data"), dict) else None
        if cmd_room and cmd_room not in rp:
            rp.append(cmd_room)
            result["heartbeat"]["rooms_playing"] = sorted(rp)
            log(f"[sonos] Injected {cmd_room} into rooms_playing (post-play)")
    result["t_result_sent"] = now_iso()

    # Record structured command outcome (ALL commands, silent or not)
    # v2.58 A7: queue-affecting verbs stamp coordinator/group/queue-shape fields
    # into result["data"]; lift them into the ring entry so heartbeats carry them
    # (queue verbs are silent -- the ring is their only delivery channel).
    _qo_ring = None
    if isinstance(result.get("data"), dict):
        _qo_keys = ("coordinator", "group_members", "transport_state", "queue_before",
                    "queue_after", "pos_requested", "pos_landed", "converted_from", "queue_age",
                    "play_verified", "play_verify_note")   # v2.73 R11
        _qo_ring = {k: result["data"][k] for k in _qo_keys if k in result["data"]} or None
    record_command_result(
        action=action,
        success=result.get("success", False),
        message=result.get("message", ""),
        cmd_ts=cmd.get("cmd_ts"),
        detail=result.get("data", {}).get("room") if isinstance(result.get("data"), dict) else None,
        queue_op=_qo_ring,
    )

    # v2.52: push command FAILURES to the UI over SSE so the page can show a red
    # toast. Root cause of "green never lies" work: silent play_next failures left
    # the user with a success toast and no music (2026-07-20 Garage incident).
    # Meta/read actions excluded — their failures don't affect playback UX.
    _ERR_TOAST_EXCLUDE = ("update_check", "get_logs", "get_state", "flush", "get_volume", "get_queue")
    if not result.get("success") and action not in _ERR_TOAST_EXCLUDE:
        try:
            # [honest v2.78 H1] a verb may give the page its own short words in data.ui_message
            # (only replace_queue does today): the ring and the log keep result["message"] with
            # the raw cause; the page is sent the part a person can act on. Anything that is not
            # a non-empty string there is ignored and the message is sent as before.
            _ce_text = result.get("message") or "unknown error"
            if isinstance(result.get("data"), dict) and isinstance(result["data"].get("ui_message"), str) \
                    and result["data"]["ui_message"].strip():
                _ce_text = result["data"]["ui_message"]
            publish_ui_event("command_error", {
                "cmd_action": action,
                "cmd_message": _ce_text[:200],
                "cmd_err_ts": cmd.get("cmd_ts") or now_iso(),
            }, urgent=True)   # v2.76: a failure is the answer to a tap -- the red toast must not wait out the 15 s floor
        except Exception as _ce_err:
            log(f"[sse] command_error publish failed: {_ce_err}")

    # v2.48: debounced state heartbeat -- ANY state-changing command (silent or
    # not) schedules one heartbeat ~75s out; new commands reset the timer.
    if action not in NON_STATE_ACTIONS:
        try:
            _schedule_debounced_heartbeat(action)
        except Exception as _de:
            log(f"[debounce-hb] scheduling failed: {_de}")

    # Silent actions (volume, etc.) -- log locally, skip webhook POST entirely
    # v2.44 CRITICAL FIX: buffer drain moved BELOW this early-return. Previously
    # silent commands drained pending_buffer into a result that was never POSTed,
    # then the next flush_buffer() overwrote PENDING_PATH -- permanent history loss.
    if is_silent:
        log(f"Command (silent): {result['message']}")
        return result  # v2.72: the shortcut engine reads child outcomes in-process

    # Piggyback buffered history on this (non-silent) command result
    # v2.50: wire copy strips internal coalesce fields (_fp etc.); _pig_originals
    # keeps them for buffer-restore on POST failure so crash-coalesce still works.
    _pig_originals = None
    with pending_buffer_lock:
        # v2.74 [hold]: no piggyback while the webhook is rejecting posts or while a
        # backlog is larger than one post -- flush_buffer() owns those cases.
        if pending_buffer and _hold_piggyback_ok(len(pending_buffer), action):
            log(f"[buffer] piggyback drain: {len(pending_buffer)} pending item(s) attached to '{action}' result")
            _pig_originals = list(pending_buffer)
            result["pending_history"] = [{k: v for k, v in it.items() if not k.startswith("_")} for it in _pig_originals]
            result["format"] = 2  # v2.50 room-factored items
            pending_buffer.clear()
    if _pig_originals:
        try: PENDING_PATH.write_text(json.dumps(_pig_originals), encoding="utf-8")
        except Exception as pe: log(f"[buffer] WARNING: PENDING_PATH write failed: {pe}")

    # Include SSE relay data for server-side relay to ntfy
    sse_relay = build_sse_relay_payload()
    if sse_relay:
        result["sse_relay"] = sse_relay
    result["heartbeat"] = heartbeat_fields()
    _cr_snap = result["heartbeat"].pop("_delta_snap", None)  # v2.49

    try:
        r = requests.post(WEBHOOK, json=result, timeout=15)
        log(f"Command result -> HTTP {r.status_code}: {result['message']}")
        _cr_ok = 200 <= r.status_code < 300
        if _cr_ok:
            _delta_commit(_cr_snap)  # v2.49: mark piggyback delivered
        last_post_ts = time.time()
        if _pig_originals:
            # v2.74 [hold]: piggybacked plays count as delivered ONLY on 2xx. Before
            # v2.74 this removed pending_history.json on ANY answer, so a 404/5xx
            # dropped them (the 2026-11-24 class). _hold_settle() puts them back and
            # re-saves the buffer; on 2xx it rewrites the file with whatever is
            # buffered now (no blind unlink -- a play added during the POST survives).
            try: _pig_body = (r.text or "")[:120]
            except Exception: _pig_body = ""
            _hold_settle(_pig_originals, _cr_ok, f"'{action}' result", status=r.status_code, body=_pig_body)
            _pig_originals = None  # settled -- the except below must not put them back twice
    except Exception as e:
        log(f"Failed to post command result: {e}")
        # Restore piggybacked history to buffer on failure (v2.50: restore the
        # ORIGINALS with internal coalesce fields, not the stripped wire copies).
        # v2.74: via _hold_settle so the buffer file is re-saved too (no retry wait
        # for exceptions -- pre-v2.74 cadence).
        if _pig_originals:
            _hold_settle(_pig_originals, False, f"'{action}' result", err=e)
    return result  # v2.72: in-process callers (shortcut engine) read the outcome

# --- SONOS: GITHUB CMD FALLBACK (removed in v2.24) --------------------------
# poll_commands() and _clear_github_cmd() removed. ntfy is sole command transport.
# ntfy's since=5m replay on reconnect covers brief outages.

# --- NTFY LISTENER THREAD ---------------------------------------------------
# [ROLLBACK-UNSAFE] Receives update_check commands from ntfy and dispatches to
# execute_command() -> self_update_check(). The old version's parsing + dispatch runs here.
def ntfy_listener_thread():
    global _ntfy_connected, _ntfy_reconnects, _ntfy_last_event_ts, _ntfy_backoff_s
    # [reconnect-backoff v2.69] Why this loop is shaped the way it is (Mind, 2026-09-23 14:00Z):
    # a Vashon network blip made this loop reconnect 52 times in 18 s. Two gaps caused it:
    #   (1) a CLEAN stream end (server closed, or a fast non-2xx like ntfy 429/502/503 whose body
    #       simply iterates to EOF) fell out of the `with` block and looped straight back to
    #       `requests.get` with NO delay — only the exception path slept; and
    #   (2) `_ntfy_connected` stayed True / `_ntfy_reconnects` never bumped on that path, so health
    #       looked green throughout.
    # Fix: treat non-2xx as an error; on ANY reconnect mark disconnected + count it; sleep a backoff
    # that doubles 2 s -> 60 s while connections keep dying young, and RESET it (Rule 11 release) as
    # soon as a stream proves alive by delivering a keepalive or message event. The `open` handshake
    # event does NOT count as proof of life — every connect emits one, even ones ntfy closes 100 ms later.
    _BACKOFF_MIN_S, _BACKOFF_MAX_S = 2.0, 60.0
    _ntfy_backoff_s = 0.0
    log(f"ntfy listener: topic={ntfy_topic} [reconnect-backoff v2.69: {_BACKOFF_MIN_S:.0f}s->{_BACKOFF_MAX_S:.0f}s on short-lived streams, reset on keepalive/message]")
    log(f"[run_shortcut v2.72] shortcut engine ready: verb run_shortcut (shortcuts.json fetched fresh per run, last-good fallback {_SC_STALE_MAX_S // 3600}h); volume ceiling {VOLUME_CEILING}")
    log(f"{_LTW_MARKER} tiles: a different tile tapped mid-run is held (one deep, newest wins, max {_SC_HOLD_MAX_S}s) and runs when the current one ends; "
        f"tap answers flush in {SSE_URGENT_DEBOUNCE_S}s (<= {SSE_URGENT_MAX_PER_MIN}/min); one-message verbs: sync_rooms+stage_volumes, resolve on {', '.join(_RESOLVE_ACTIONS)}")
    while True:
        # Use since=5m so commands sent during restart/reconnect gaps are caught.
        # In-memory dedup (_already_executed) prevents double-execution within same process.
        url   = f"https://ntfy.sh/{ntfy_topic}/json?since=5m"
        ntfy_headers = {"Authorization": f"Bearer {NTFY_TOKEN}"} if NTFY_TOKEN else {}
        log(f"ntfy connecting: {url}" + (f" (after {_ntfy_backoff_s:.0f}s backoff)" if _ntfy_backoff_s else ""))
        _t_conn = time.time()
        _alive_events = 0   # keepalive/message lines seen on THIS connection (proof of life)
        try:
            with requests.get(url, stream=True, headers=ntfy_headers, timeout=90) as r:
                if not (200 <= r.status_code < 300):
                    # Without this check a 429/502/503 body iterated as "lines" and counted as a clean stream.
                    raise RuntimeError(f"HTTP {r.status_code} from ntfy: {(r.text or '')[:120]!r}")
                _ntfy_connected = True
                _ntfy_last_event_ts = time.time()
                # [ntfy-stream v2.73.2] WHY chunk_size=1 (do not "optimise" this back to the default):
                # r.iter_lines() reads the body in 512-byte blocks. While ntfy.sh framed this stream as
                # HTTP/1.1 `Transfer-Encoding: chunked`, urllib3 handed each server chunk over as it arrived,
                # so that default was invisible. Around 2026-11-21 02:47Z ntfy.sh began answering WITHOUT
                # chunked framing (`Connection: close`), and urllib3 then blocks until a full 512 bytes are
                # in hand. A command is ~300 B and a keepalive ~94 B every 45 s, so a command sat in the
                # buffer for 0-4.5 min until enough keepalives piled up behind it (Mind 2026-11-22: Watch
                # Bach tile 133 s late; ledger delays 67/172/264 s; Cap Hill get_logs 178 s) -- with health
                # showing "connected ... [STALE]" and no read timeout, because bytes WERE still arriving.
                # Reading 1 byte at a time surfaces each line the instant its newline lands, under either
                # framing. Cost: this stream carries a few hundred bytes a minute, so byte-wise is free.
                # The line below records how THIS connection is framed, so a relay change is visible in logs.
                try:
                    _raw = getattr(r, "raw", None)
                    log(f"[ntfy-stream v2.73.2] connected in {time.time() - _t_conn:.1f}s: HTTP {r.status_code} "
                        f"http_version={getattr(_raw, 'version', None)} "
                        f"transfer-encoding={r.headers.get('Transfer-Encoding')!r} chunked={getattr(_raw, 'chunked', None)} "
                        f"connection={r.headers.get('Connection')!r} content-encoding={r.headers.get('Content-Encoding')!r} "
                        f"-- reading byte-wise (chunk_size=1) so each line surfaces the moment it arrives")
                except Exception as _fe:
                    # The probe is log-only; it must never cost us the connection.
                    log(f"[ntfy-stream v2.73.2] connected (framing probe failed: {type(_fe).__name__}: {_fe}) -- reading byte-wise (chunk_size=1)")
                for line in r.iter_lines(chunk_size=1):
                    # Track every stream event (keepalive or message) for health monitoring
                    _ntfy_last_event_ts = time.time()
                    if not line: continue
                    try:    msg = json.loads(line)
                    except: continue
                    if msg.get("event") in ("keepalive", "message"):
                        _alive_events += 1
                        if _ntfy_backoff_s:
                            log(f"[reconnect-backoff v2.69] stream alive again ({msg.get('event')}) -- backoff reset from {_ntfy_backoff_s:.0f}s")
                        _ntfy_backoff_s = 0.0
                    if msg.get("event") != "message": continue
                    raw = msg.get("message", "")
                    log(f"[!] ntfy: {raw[:120]}")
                    try:
                        try:
                            cmd = json.loads(raw)
                        except (json.JSONDecodeError, ValueError):
                            # v2.38: Support plain-text commands like "update_check" or "get_logs"
                            _plain = raw.strip()
                            if _plain and _plain.isidentifier():
                                cmd = {"action": _plain}
                                log(f"ntfy: parsed plain-text command as action='{_plain}'")
                            else:
                                raise
                        # Use ntfy server timestamp (always correct, in seconds)
                        ntfy_ts = msg.get("time", 0)
                        age     = time.time() - ntfy_ts if ntfy_ts else 0
                        if ntfy_ts and age > 300:
                            log(f"Stale command ({int(age)}s old): {cmd.get('action')}")
                            continue
                        if _already_executed(cmd):
                            log(f"Duplicate: {cmd.get('action')}")
                            continue
                        _mark_executed(cmd)
                        execute_command(cmd, source="ntfy")
                    except Exception as e:
                        log(f"ntfy parse/execute error: {e}")
            # Clean stream end (server closed the connection, or iter_lines hit EOF). Pre-v2.69 this path
            # looped back instantly and left health green; now it is a counted reconnect like any other.
            _ntfy_connected = False
            _ntfy_reconnects += 1
            _lived = time.time() - _t_conn
            if _alive_events:
                # Healthy stream that ended normally (ntfy recycles long-lived connections) — backoff is
                # already 0 from the reset above; a 1 s pause just keeps a misbehaving server from hot-looping us.
                log(f"[reconnect-backoff v2.69] ntfy stream ended cleanly after {_lived:.0f}s / {_alive_events} events -- reconnecting in 1s (reconnects: {_ntfy_reconnects})")
                time.sleep(1)
            else:
                _ntfy_backoff_s = _BACKOFF_MIN_S if not _ntfy_backoff_s else min(_ntfy_backoff_s * 2, _BACKOFF_MAX_S)
                log(f"[reconnect-backoff v2.69] ntfy stream ended after {_lived:.1f}s with NO keepalive/message -- reconnecting in {_ntfy_backoff_s:.0f}s (reconnects: {_ntfy_reconnects})")
                time.sleep(_ntfy_backoff_s)
        except Exception as e:
            _ntfy_connected = False
            _ntfy_reconnects += 1
            # Network errors / non-2xx share the same doubling backoff, floored at the historical 5 s.
            _ntfy_backoff_s = _BACKOFF_MIN_S if not _ntfy_backoff_s else min(_ntfy_backoff_s * 2, _BACKOFF_MAX_S)
            _delay = max(5.0, _ntfy_backoff_s)
            log(f"ntfy stream error: {e} -- reconnecting in {_delay:.0f}s (reconnects: {_ntfy_reconnects}) [reconnect-backoff v2.69]")
            time.sleep(_delay)

# --- SONOS MAIN LOOP --------------------------------------------------------
def sonos_main_loop():
    global current_devices_by_name

    _ensure("soco")
    import soco
    # v2.24: Set 5-second socket timeout (was 20s default — offline speakers blocked for 20s)
    try:
        soco.config.REQUEST_TIMEOUT = 5
        log(f"SoCo socket timeout set to 5s")
    except Exception as e:
        log(f"Warning: could not set SoCo timeout: {e}")

    log(f"Sonos polling every {POLL_INTERVAL}s (v2.24: single-discovery, snapshot-based)")
    log("[vol-reset] daily default-volume sweep armed (v2.66 D10, 04:00 America/Los_Angeles)")  # unique v2.66 boot marker (Rule 24 §3)
    log(f"{_RECON_MARKER} reconciler ready: one planner behind sync_rooms/play-now/move_music/tiles (audio keep|fresh, membership-verified settle <= {_RECON_SETTLE_CEILING_S:.0f}s, unjoin cap {_RECON_UNJOIN_WAIT_S:.0f}s); play-start verification on {len(_PLAY_VERIFY_ACTIONS)} verbs")  # unique v2.73 boot marker (Rule 24 §3)
    log(f"{_RECON_DELEGATE_MARKER} delegate reply window {_RECON_DELEGATE_TIMEOUT_S:.0f}s; lost reply -> topology-confirmed hand-off (no fresh fallback); R3 exec-time guard before any coordinator unjoin")  # unique v2.73.1 boot marker (Rule 24 §3)
    log(f"{_GF_MARKER} ready: opt-in speaker change before {len(_GROUP_FIRST_ACTIONS)} content verbs (audio keep by default; verb runs only if the group formed)")  # unique v2.75 boot marker (Rule 24 §3)
    log(f"{_FAST_MARKER} ready: one urgent live message with the group's state and queue after "
        f"{len(_FAST_PLAY_ACTIONS)} play and {len(_FAST_QUEUE_ACTIONS)} queue verbs (fast.v={_FAST_V}; at most "
        f"{_FAST_MAX_MSGS_PER_TAP} messages a tap; follow-ups at +{_FAST_FOLLOWUP_DELAYS_S[0]}s and "
        f"+{_FAST_FOLLOWUP_DELAYS_S[1]}s only while a read is not final; body <= {_FAST_BODY_MAX} B; nothing from the poll)")  # unique v2.77 boot marker (Rule 24)
    log(f"{_HONEST_BOOT} ready: honesty fixes in this build: {_HONEST_FIXES} "
        "(H1 a replace that goes wrong says what the queue holds; H2 song names kept out of the problem list; H4 unsent plays at start no longer blamed on a stop that may not have happened; H5 skips need a room; H6 volume reset once a day; H7 one record per song when a room leaves); "
        f"switched on in v2.79: {_HONEST_NEW_V279}")  # unique v2.79 boot marker (Rule 24); replaces the v2.78 line "[honest v2.78] ready:"
    log("Scanning for Sonos speakers...")

    first_run   = True

    while True:
        try:
            _h7_flush_noted("the previous pass was cut short")   # [honest v2.78 H7] no-op unless a pass ended before its own settle
            # v2.24: Single discovery per cycle — get_coordinators() also builds current_devices_by_name
            coordinators = get_coordinators()

            # v2.24: Build poll snapshot once per cycle (replaces 3x get_rooms_playing)
            _build_poll_snapshot(coordinators)

            # v2.66 (D10): daily default-volume sweep — no-op except the first
            # cycle at/after 04:00 Seattle each day. Skipped on the boot cycle
            # so a restart settles before touching hardware.
            if not first_run:
                maybe_daily_volume_reset()

            if first_run:
                names = [d.player_name for d in coordinators]
                log(f"Found {len(names)} coordinator(s): {', '.join(names)}" if names
                    else "No speakers found -- retrying...")
                first_run = False
                # -- Startup "ready" heartbeat -- Sonos discovered, full state available
                try:
                    log("Sending startup ready heartbeat...")
                    rdy_payload = {"type": "heartbeat", "startup_phase": "ready"}
                    # v2.49: boot=True — ready heartbeats always carry the last 50
                    # raw console lines (standing rule), exempt from delta trimming
                    rdy_payload.update(heartbeat_fields(boot=True))
                    _rdy_snap = rdy_payload.pop("_delta_snap", None)
                    _rdy_r = requests.post(WEBHOOK, json=rdy_payload, timeout=10)
                    if 200 <= _rdy_r.status_code < 300:
                        _delta_commit(_rdy_snap)
                    log(f"Ready heartbeat sent (HTTP {_rdy_r.status_code}, v2.49 delta baseline committed)")
                    # Send SSE status_update so browser status bar goes green immediately
                    publish_ui_event("status_update", {})
                    log("Startup SSE status_update sent")
                except Exception as e:
                    log(f"Ready heartbeat failed: {e}")
                # v2.51: ONE unconditional state push at boot (standing rule 25
                # companion). Normally state-{house}.json only pushes on track
                # changes, so an idle machine's file could be days stale -- useless
                # for verifying an update mid-session. This boot push stamps the
                # fresh version + boot_time into the agent's webhook-free pull
                # channel within seconds of startup. Deliberately OUTSIDE the
                # heartbeat try-block so a heartbeat failure can't skip it.
                try:
                    if gh_token:
                        log(f"[state] Boot state push (v{SERVICE_VERSION}, rule-25 verify channel)...")
                        _do_state_push()
                    else:
                        log("[state] Boot state push SKIPPED: no GitHub token configured")
                except Exception as e:
                    log(f"[state] Boot state push failed: {e}")

            now = datetime.now(timezone.utc)

            seen_rooms = set()
            for dev in coordinators:
                info = get_track_info(dev)
                try:    rooms_in_group = [m.player_name for m in dev.group.members if getattr(m, "is_visible", True)]  # v2.54: skip invisible bonded units
                except: rooms_in_group = [dev.player_name]

                # -- Real-time UI push (ntfy SSE) -------------------------
                coord_name = dev.player_name
                if info:
                    coord_key = f"{info['title']}|{info['artist']}|{info['uri']}"
                    if coord_key != _last_ui_track.get(coord_name):
                        _last_ui_track[coord_name] = coord_key
                        # Minimal payload — bundler's _sse_enrich_state() adds
                        # play_modes, rooms_playing, client_id, version, etc.
                        np_data = {
                            "title": info["title"], "artist": info["artist"],
                            "album": info["album"], "rooms": rooms_in_group,
                            "service": info.get("service", ""),
                            "uri": info.get("uri", ""),
                        }
                        publish_ui_event("now_playing", np_data)
                else:
                    if coord_name in _last_ui_track:
                        del _last_ui_track[coord_name]
                        # If no coordinators playing at all, send stopped
                        if not _last_ui_track:
                            publish_ui_event("stopped", {"rooms": rooms_in_group})

                for room in rooms_in_group:
                    seen_rooms.add(room)
                    prev = room_state.get(room)
                    if info:
                        track_key = f"{info['title']}|{info['artist']}|{info['uri']}"
                        if prev is None or prev.get("track_key") != track_key:
                            if prev and prev.get("track_key") and prev.get("started_at"):
                                _h7_end(room, prev, now, rooms_in_group)   # [honest v2.78 H7] the v2.77 call, unless the song plays on in a room outside this group
                            # v2.63: snapshot the CURRENT provenance onto the starting
                            # track (Rule 27 -- state travels with the track; retire
                            # reads this snapshot, never the future live pointer).
                            _prov_now = _get_queue_provenance(coord_name)
                            room_state[room] = {"track_key": track_key, "track_info": info,
                                                "started_at": now,
                                                "prov_at_start": dict(_prov_now) if _prov_now else None}
                            log(f'> {room}: "{info["title"]}" - {info["artist"]} [{info["service"]}]')
                            # Track change detection: commanded (within 8s of a command) vs organic (user/app)
                            _is_commanded = (time.time() - _last_command_at < 8)
                            _track_changes.append({
                                "room": room, "at": time.time(),
                                "track": f'{info["title"]} - {info["artist"]}',
                                "commanded": _is_commanded
                            })
                            if len(_track_changes) > 10:
                                _track_changes.pop(0)
                            schedule_state_push()  # push state-{house}.json on track change
                    else:
                        was_playing = prev and prev.get("track_key")
                        if was_playing and prev.get("started_at"):
                            _h7_end(room, prev, now, rooms_in_group)   # [honest v2.78 H7]
                        room_state[room] = None
                        if was_playing:
                            schedule_state_push()  # push on playing->stopped transition only

            # Rooms that disappeared from network
            for room in list(room_state.keys()):
                if room not in seen_rooms:
                    prev = room_state.get(room)
                    if prev and prev.get("track_key") and prev.get("started_at"):
                        _h7_end(room, prev, now)           # [honest v2.78 H7]
                    room_state[room] = None

            # [honest v2.78 H7] every room has been read: decide the records _h7_end noted in
            # this pass (a room that left a song which plays on elsewhere is remembered, not
            # written), and write any remembered room whose song no room holds any more.
            _h7_settle()

            # Clean up _last_ui_track for coordinators that vanished from network
            # Without this, stopped event never fires if coordinator disappears
            seen_coords = {dev.player_name for dev in coordinators}
            stale_coords = [c for c in _last_ui_track if c not in seen_coords]
            for c in stale_coords:
                del _last_ui_track[c]
                log(f"[UI] Cleaned stale _last_ui_track for disappeared coordinator: {c}")
            if stale_coords and not _last_ui_track:
                publish_ui_event("stopped", {"rooms": []})

            # v2.24: GitHub command polling removed — ntfy is sole command transport

            # -- Change-driven status_update SSE + 15-min keepalive (v1.70) --
            # v2.24: Reads from _poll_snapshot (already computed) instead of querying speakers
            global _sse_status_counter, _last_sse_rooms_playing, _last_sse_mute_states, _last_sse_coord_set
            _sse_status_counter += 1
            rp = list(_poll_snapshot.get("rooms_playing", []))
            ms = dict(_poll_snapshot.get("mute_states", {}))
            rooms_changed = (rp != _last_sse_rooms_playing)
            # v2.63.1: coordinator-SET gate. A change in WHO the coordinators are is
            # ALWAYS a real regroup (sync_rooms, native Sonos app, anything) and must
            # push SSE — the churn filter below may only swallow member/mute-key
            # flapping within an UNCHANGED coordinator set (Rule 27: transfer state).
            # 2026-08-17 incident: regroup's topology change was logged as "churn
            # added=['Main Lower Deck']" and suppressed; browser kept stale groups
            # and aimed replace_queue at the old coordinator.
            _coords_now = sorted(g.get("coordinator") or "" for g in _poll_snapshot.get("groups", []))
            coords_changed = (_last_sse_coord_set is not None and _coords_now != _last_sse_coord_set)
            # v2.48.1: topology-churn gate. Discovery timeouts make speakers vanish
            # from / reappear in the mute dict every few minutes; plain dict
            # inequality treated that KEY churn as a mute event and pushed SSE.
            # Only genuine value flips on keys present in BOTH snapshots count now.
            _m_added   = sorted(k for k in ms if k not in _last_sse_mute_states)
            _m_removed = sorted(k for k in _last_sse_mute_states if k not in ms)
            _m_flipped = sorted(k for k in ms if k in _last_sse_mute_states and ms[k] != _last_sse_mute_states[k])
            mutes_changed = bool(_m_flipped)
            if (_m_added or _m_removed) and not _m_flipped and not coords_changed:
                log(f"SSE suppressed: topology churn added={_m_added} removed={_m_removed} (no mute flip, no coord change, no push)")
            # Baselines update every cycle so churn never accumulates into a false flip
            _last_sse_mute_states = ms
            _prev_coord_set = _last_sse_coord_set
            _last_sse_coord_set = _coords_now
            keepalive_due = (_sse_status_counter >= 60)  # 60 x 15s = 15 min (~96/day)
            if rooms_changed or mutes_changed or coords_changed or keepalive_due:
                # v2.47.2: log WHY we're pushing — silent triggers made the
                # idle-chatter bug (mute-key flap) invisible for weeks.
                if rooms_changed:
                    log(f"SSE trigger: rooms_changed {_last_sse_rooms_playing} -> {rp}")
                if mutes_changed:
                    log(f"SSE trigger: mutes_changed flipped={_m_flipped} (added={_m_added} removed={_m_removed})")
                if coords_changed:
                    log(f"SSE trigger: coordinator set changed {_prev_coord_set} -> {_coords_now} (v2.63.1: regroup always pushes, churn filter bypassed)")
                if keepalive_due and not (rooms_changed or mutes_changed or coords_changed):
                    log("SSE trigger: 15-min keepalive")
                _sse_status_counter = 0
                publish_ui_event("status_update", {})
                _last_sse_rooms_playing = rp

        except Exception as e:
            msg = f"Sonos loop error: {e}"
            log(msg)
            # Suppress speaker connectivity errors from webhook -- transient and noisy
            err_str = str(e).lower()
            if any(k in err_str for k in ("timed out", "max retries", "connection refused", "connectionpool")):
                pass  # log only, no webhook POST
            else:
                post_error(msg, module="sonos")

        # --- Diagnostic status block (change-driven) ---
        _log_diagnostic_status()

        time.sleep(POLL_INTERVAL)

# --- MAIN -------------------------------------------------------------------
# [ROLLBACK-UNSAFE] main() through self_update_check() call (line ~1644).
# The mutex guard, rollback detection, sleep prevention, config logging, and
# the startup self_update_check() all run in the old version before handoff.
def main():
    # -- Single-instance guard (Windows named mutex) --------------------------
    # Prevents multiple copies running simultaneously (e.g. after self-update race).
    # Stored as global so self_update_check() can release it before spawning new process.
    global _mutex_handle
    _mutex_handle = None
    try:
        import ctypes
        _mutex_handle = ctypes.windll.kernel32.CreateMutexW(None, True, "Global\\LifeLogServiceMutex")
        ERROR_ALREADY_EXISTS = 183
        if ctypes.windll.kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            log("Another LifeLog instance is already running. Exiting.")
            sys.exit(0)
    except Exception as e:
        log(f"Warning: single-instance check failed ({e}) -- proceeding anyway")

    global _service_start_ts
    _service_start_ts = time.time()
    log(f"LifeLog Unified Service v{SERVICE_VERSION} starting")
    # v2.73.3: the platform deleted the old Sonos-event webhook on 2026-11-24 (its
    # CEL filter timed out) and the old address answered 404. WEBHOOK above now
    # holds the replacement trigger's address. This line is the release marker
    # (Rule 24: proof the new code is running, not just the version number).
    log("[hookup v2.73.3] Sonos event address repointed 2026-11-24 (WEBHOOK ends ..." + WEBHOOK[-4:] + ")")
    # v2.74 release markers (Rule 24). Wording keeps clear of the error-ring keywords.
    log(f"[idle-skip v2.74] pure-idle 4-h keepalives stay home (posted only in Seattle hour {IDLE_KEEPALIVE_SEND_HOUR:02d}, or after {IDLE_KEEPALIVE_MAX_SILENCE_SECS // 3600}h without a delivered post); skip={IDLE_KEEPALIVE_SKIP} -- the webhook needs no filter")
    log(f"[hold v2.74] plays leave the buffer only on a 2xx answer; otherwise kept (memory + disk) and retried at {'/'.join(str(x) for x in HOLD_RETRY_STEPS_S)}s; at most {HOLD_MAX_ITEMS_PER_POST} plays per post; buffer cap {HOLD_MAX_BUFFER}")

    # -- Self-update rollback detection ----------------------------------------
    # Two-phase flag: self_update_check() writes "update_in_progress".
    # First start after update renames it to "update_started".
    # If we see "update_started" it means the LAST update crashed -- roll back.
    script_path = Path(sys.argv[0]).resolve()
    flag_dir = script_path.parent
    bak_path = script_path.with_suffix(".py.bak")
    flag_in_progress = flag_dir / "update_in_progress"
    flag_started = flag_dir / "update_started"

    if flag_started.exists() and bak_path.exists():
        # Previous update crashed before confirming -- ROLLBACK
        old_info = flag_started.read_text(encoding="utf-8").strip()
        log(f"ROLLBACK: Previous update crashed (info: {old_info}). Restoring backup...")
        try:
            import shutil
            shutil.copy2(str(bak_path), str(script_path))
            bak_path.unlink(missing_ok=True)
            flag_started.unlink(missing_ok=True)
            flag_in_progress.unlink(missing_ok=True)
            # Write skip_version so the restored version doesn't immediately
            # re-download the same bad version via startup self_update_check()
            try:
                skip_path = flag_dir / "skip_version"
                failed_ver = old_info.split("|")[-1] if "|" in old_info else old_info
                skip_path.write_text(f"{failed_ver}|2", encoding="utf-8")
                log(f"skip_version written: {failed_ver}|2 (prevent re-download)")
            except Exception:
                pass
            log("Rollback complete -- restarting with previous version...")
            post_error(f"Self-update rollback triggered (info: {old_info}). Reverted to backup.", module="update")
            # Release mutex before respawning
            if _mutex_handle is not None:
                try:
                    import ctypes as _ct2
                    _ct2.windll.kernel32.CloseHandle(_mutex_handle)
                    _mutex_handle = None
                except Exception:
                    pass
            subprocess.Popen(
                [sys.executable, str(script_path)] + sys.argv[1:],
                creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
            )
            os._exit(0)
        except Exception as rbe:
            log(f"ROLLBACK FAILED: {rbe} -- continuing with current version")
    elif flag_in_progress.exists():
        # First start after update -- rename flag to "started" (phase 2)
        info = flag_in_progress.read_text(encoding="utf-8").strip()
        log(f"Post-update first start (info: {info}). Will confirm after init.")
        try:
            flag_in_progress.rename(flag_started)
        except Exception:
            flag_in_progress.unlink(missing_ok=True)
            flag_started.write_text(info, encoding="utf-8")
    else:
        # -- Orphan cleanup -----------------------------------------------
        # Flag exists without .bak -> stale flag, can't rollback anyway
        if flag_started.exists() and not bak_path.exists():
            log(f"Cleaning orphaned update_started flag (no .bak found)")
            flag_started.unlink(missing_ok=True)
        if flag_in_progress.exists() and not bak_path.exists():
            log(f"Cleaning orphaned update_in_progress flag (no .bak found)")
            flag_in_progress.unlink(missing_ok=True)
        # .bak without any flag -> previous update confirmed, orphaned backup
        if bak_path.exists() and not flag_started.exists() and not flag_in_progress.exists():
            log(f"Cleaning orphaned .bak file (no update flags found)")
            bak_path.unlink(missing_ok=True)

    # Prevent Windows from sleeping while service is running.
    # Close the service window when you want the PC to sleep normally.
    try:
        import ctypes
        ES_CONTINUOUS      = 0x80000000
        ES_SYSTEM_REQUIRED = 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        log("Sleep prevention: active (display may still turn off)")
    except Exception as e:
        log(f"Sleep prevention: unavailable ({e})")

    log(f"Computer: {computer} | House: {house} | Modules: {modules}")
    log(f"ntfy topic: {ntfy_topic}")
    if gh_token:
        log("GitHub token: configured (5000 req/hr)")
    else:
        log("GitHub token: not set (60 req/hr unauthenticated)")
    # v2.54 marker line — Rule 24 requires a version-unique log line so a reboot
    # onto relabeled old bytes is detectable. Do not remove; update per release.
    log("[v2.54] Playback-trust core active: verified queue adds + Spotify Web-API resolution + auth canary")

    # Check for updates at startup
    self_update_check()

    # Load state ring buffer (cross-device state.json)
    _load_state_ring_buffer()

    # Drain any crash-persisted pending history
    if PENDING_PATH.exists():
        try:
            saved = json.loads(PENDING_PATH.read_text(encoding="utf-8"))
            if saved:
                # [honest v2.78 H4] this ran on ANY start that found unsent plays on disk and
                # said they came "from crash" -- a restart for an update, a Windows restart or a
                # webhook that was down leaves them here too. The line now says only what is
                # known. THE AGENT'S RESTART NOTE READS THESE TWO TEXTS (handle_sonos_event.ts:
                # the count from this line, the proof from the "[start-recovery]" flush line):
                # change them only together with that script.
                log(f"Sending {len(saved)} play(s) the previous run left unsent (kept on disk across the restart)...")
                with pending_buffer_lock:
                    pending_buffer.extend(saved)
                try: PENDING_PATH.unlink(missing_ok=True)
                except: pass
                flush_buffer(reason="start-recovery")
        except Exception as e:
            log(f"Warning: couldn't load crash buffer: {e}")

    # [honest v2.78 H7] AFTER the block above (see _h7_recover: post_history rewrites
    # pending_history.json from the buffer, so the plays waiting on disk must be in first)
    _h7_recover()

    # v2.71 [net-fp]: seed the WAN fingerprint from disk BEFORE threads start, so the
    # boot state push (heartbeat thread, first cycle) carries the last-known value.
    _net_fp_load()

    # Start background threads
    # v1.83: buffer_monitor_thread removed — direct SSE replaces real-time relay need.
    # Heartbeat thread (60 min) handles hourly batch flush of pending history.
    threads_to_start = [
        threading.Thread(target=heartbeat_thread,     daemon=True, name="heartbeat"),
        threading.Thread(target=version_check_thread, daemon=True, name="version"),
        threading.Thread(target=ntfy_listener_thread, daemon=True, name="ntfy"),
    ]
    if "backup" in modules:
        threads_to_start.append(threading.Thread(target=backup_thread, daemon=True, name="backup"))
    if "dev" in modules:
        threads_to_start.append(threading.Thread(target=dev_loop_thread, daemon=True, name="devloop"))

    for t in threads_to_start:
        t.start()
        log(f"Thread started: {t.name}")

    # -- Confirm successful update (clear rollback flags) --------------------
    # All threads started, Sonos about to run -- the update is good.
    if flag_started.exists():
        log(f"Update confirmed successful -- clearing rollback files")
        flag_started.unlink(missing_ok=True)
        flag_in_progress.unlink(missing_ok=True)
        bak_path.unlink(missing_ok=True)

    # -- Startup "boot" phase: LOG ONLY (v2.45) --------------------------------
    # The ready heartbeat (sent right after Sonos discovery, ~3s later) is the
    # single startup heartbeat. Boot+standalone+ready used to send 3 webhook
    # POSTs within 3 seconds, each spawning a redundant agent run.
    log(f"Boot phase reached (v{SERVICE_VERSION}) -- heartbeat deferred to ready phase")

    log(f"=== v{SERVICE_VERSION} init complete -- entering main loop ===")

    # Sonos runs on main thread (visible activity in console)
    if "sonos" in modules:
        try:
            sonos_main_loop()
        except Exception as e:
            crash_msg = f"Sonos crashed: {e}"
            crash_tb = traceback.format_exc()
            print(f"[FATAL] {crash_msg}")
            print(crash_tb)
            try: log(f"[FATAL] {crash_msg}"); log(crash_tb)
            except: pass
            try: post_error(f"Sonos module fatal crash: {e}",
                           context=crash_tb[:500], module="sonos")
            except: pass

    # No Sonos -- keep alive
    log("Service running (no Sonos). Press Ctrl+C to stop.")
    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        log("Stopping.")

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("[LifeLog] Stopped by Ctrl+C.")
    except Exception as e:
        msg = f"[FATAL] main() crashed: {e}"
        tb = traceback.format_exc()
        print(msg)
        print(tb)
        try: log(msg); log(tb)
        except: pass
        try: post_error(msg, context=tb[:500], module="main")
        except: pass
        # --- Crash heartbeat: send traceback so Tasklet can see what happened ---
        try:
            import requests as _rq
            _crash_payload = {
                "type": "heartbeat",
                "startup_phase": "crash",
                "client_id": globals().get("client_id", "unknown"),
                "client_type": "lifelog_service",
                "house": globals().get("house", "unknown"),
                "version": SERVICE_VERSION,
                "computer": globals().get("computer", "unknown"),
                "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "crash_error": str(e),
                "crash_traceback": tb[-2000:],  # last 2000 chars of traceback
                # v2.45: use the real ring buffers (were undefined globals -> always empty)
                "recent_logs": list(globals().get("_log_ring", []))[-30:],
                "recent_errors": list(globals().get("_error_ring", []))[-10:],
            }
            _wh = globals().get("WEBHOOK")
            if _wh:
                _rq.post(_wh, json=_crash_payload, timeout=10)
                print("[LifeLog] Crash heartbeat sent to webhook")
        except Exception as _ce:
            print(f"[LifeLog] Could not send crash heartbeat: {_ce}")
        input("Press Enter to exit...")
