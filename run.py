#!/usr/bin/env python3
"""
WoW Raid Recorder with Web frontend.
Runs the recorder and web interface in a single process with WebSocket communication.
"""

import os
import sys
import math
import shutil
import subprocess
import traceback
import json
import time
import signal
import argparse
import threading
import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from collections import deque

from urllib.parse import quote, urlsplit

from flask import Flask, render_template, jsonify, request
from flask_socketio import SocketIO, emit

from config_manager import ConfigManager
from obs_client import OBSClient
import obs_health
from state_manager import RecordingState
from combat_parser.parser import CombatParser
from log_watcher import LogMonitor
from typing import Optional


from sidecar_cache import sidecars, write_sidecar
from clip_export import is_clip, strip_clip_suffix
from wcr_format import normalize_category
from constants import (
    DEFAULT_WEB_HOST,
    DEFAULT_WEB_PORT,
    FLASK_SECRET_KEY,
    MAX_EVENT_LOG_SIZE,
    STATUS_BROADCAST_INTERVAL,
    CLOUD_STATUS_INTERVAL_SECONDS,
    OBS_RECONNECT_INTERVAL_SECONDS,
    POV_START_TOLERANCE_MS,
    LOW_DISK_SPACE_BYTES,
    DISK_CHECK_INTERVAL_SECONDS,
    LOG_PREFIXES,
    DIFFICULTIES,
)

from cloud_integration import (
    CloudUploadManager,
    initialize_cloud_upload,
    saved_pending_uploads,
    should_auto_upload,
)
from cloud_upload import UploadProgress
from cloud_pov_sync import DownloadProgress
from retention import apply_retention, plan_retention


# -----------------------------------------------------------------------------
# Application State
# -----------------------------------------------------------------------------

@dataclass
class AppState:
    """Holds all mutable runtime state for the application."""
    config_manager: Optional[ConfigManager] = None
    obs_client: Optional[OBSClient] = None
    state_manager: Optional[RecordingState] = None
    log_monitor: Optional[LogMonitor] = None
    combat_parser: Optional[CombatParser] = None
    # Replaced by restart_cloud_manager on config saves: read it once per
    # function into a local rather than re-reading the attribute.
    cloud_manager: Optional[CloudUploadManager] = None
    recorder_running: bool = False
    event_log: deque = field(default_factory=lambda: deque(maxlen=MAX_EVENT_LOG_SIZE))


# -----------------------------------------------------------------------------
# Flask App Setup
# -----------------------------------------------------------------------------

app = Flask(__name__)
app.config['SECRET_KEY'] = FLASK_SECRET_KEY
app.config['state'] = AppState()
# True while bound to loopback; main() clears it when --host exposes the UI.
app.config['RESTRICT_TO_LOOPBACK'] = True
# Default CORS policy: only the origin matching the request's Host header.
socketio = SocketIO(app)

# Single process-level event — legitimately not part of AppState
shutdown_event = threading.Event()

# Rolling console log buffer — captures all print()/stderr output
MAX_CONSOLE_LOG = 2000
console_log: deque = deque(maxlen=MAX_CONSOLE_LOG)


class LogCapture:
    """Wraps stdout/stderr to capture output into the console_log buffer."""
    def __init__(self, real_stream, tag: str = ''):
        self._real = real_stream
        self._tag = tag
        self._buf = ''
        # Every thread prints; without it partial lines interleave or get lost.
        self._lock = threading.Lock()

    def write(self, text: str):
        self._real.write(text)
        with self._lock:
            self._buf += text
            *lines, self._buf = self._buf.split('\n')
        # Emitted outside the lock: anything emit prints comes back here.
        for line in lines:
            if line:
                entry = {'ts': time.time(), 'stream': self._tag, 'line': line}
                console_log.append(entry)
                try:
                    socketio.emit('log_line', entry)
                except Exception:
                    pass  # reporting it would recurse into this writer

    def flush(self):
        self._real.flush()

    def fileno(self):
        return self._real.fileno()

    def __getattr__(self, name):
        return getattr(self._real, name)


def install_log_capture():
    sys.stdout = LogCapture(sys.stdout, 'stdout')
    sys.stderr = LogCapture(sys.stderr, 'stderr')


def get_state() -> AppState:
    """Accessor for the application state stored on the Flask app."""
    return app.config['state']


# -----------------------------------------------------------------------------
# Request origin checks
# -----------------------------------------------------------------------------

_LOOPBACK_HOSTNAMES = frozenset({'127.0.0.1', 'localhost', '::1'})
_STATE_CHANGING_METHODS = frozenset({'POST', 'PUT', 'PATCH', 'DELETE'})


def _is_foreign_host() -> bool:
    if not app.config['RESTRICT_TO_LOOPBACK']:
        return False
    return urlsplit('//' + request.host).hostname not in _LOOPBACK_HOSTNAMES


@app.before_request
def reject_cross_site_requests():
    """Block other websites from driving the local API.

    A foreign Host header on a loopback-bound server means DNS rebinding;
    a foreign Origin on a state-changing request means a cross-site form/fetch.
    """
    if _is_foreign_host():
        return jsonify({'error': 'Forbidden host'}), 403

    origin = request.headers.get('Origin')
    if request.method in _STATE_CHANGING_METHODS and origin is not None:
        if urlsplit(origin).netloc != request.host:
            return jsonify({'error': 'Cross-origin request rejected'}), 403
    return None


# -----------------------------------------------------------------------------
# Routes
# -----------------------------------------------------------------------------

def _render_recordings_page():
    # The page labels the live boss's difficulty with the same letters the
    # sidecars use.
    short_labels = {i: short for i, (_, short, _) in DIFFICULTIES.items()}
    return render_template('recordings.html', difficulty_short=short_labels)


@app.route('/')
def index():
    return _render_recordings_page()


@app.route('/config')
def config_page():
    """Serve the configuration page."""
    return render_template('config.html')


@app.route('/debug')
def debug_page():
    """Serve the debug console page."""
    return render_template('debug.html')


@app.route('/api/logs')
def get_logs():
    """Return the buffered console log as JSON."""
    return jsonify(list(console_log))


@app.route('/api/status')
def get_status():
    """Get current recorder status."""
    status = build_status()
    return jsonify(status)

@app.route('/api/recording/start', methods=['POST'])
def start_manual_recording():
    """Start a manual recording session."""
    s = get_state()
    if not s.combat_parser:
        return jsonify({'error': 'Recorder not initialized'}), 503
    if s.state_manager and s.state_manager.is_recording:
        return jsonify({'error': 'A recording is already active'}), 409
    success = s.combat_parser.start_manual_recording()
    if success:
        return jsonify({'success': True, 'message': 'Manual recording started'})
    return jsonify({'success': False, 'error': 'Failed to start recording'}), 500

@app.route('/api/recording/stop', methods=['POST'])
def stop_recording():
    """Stop the active recording: manual session, M+ run or boss encounter."""
    s = get_state()
    if not s.combat_parser:
        return jsonify({'error': 'Recorder not initialized'}), 503
    if s.combat_parser.stop_active_recording():
        return jsonify({'success': True, 'message': 'Recording stopped'})
    return jsonify({'error': 'Nothing is being recorded'}), 409

@app.route('/api/shutdown', methods=['POST'])
def request_shutdown():
    """Graceful exit for the Electron shell (SIGTERM is a hard kill on Windows)."""
    threading.Thread(target=_shutdown_and_exit, daemon=True).start()
    return jsonify({'success': True})


def _shutdown_and_exit():
    shutdown_event.set()
    shutdown_recorder()
    # socketio.run() owns the main thread and can't be stopped from here.
    os._exit(0)


@app.route('/api/obs/reconnect', methods=['POST'])
def reconnect_obs():
    """Attempt to reconnect to OBS WebSocket."""
    s = get_state()
    if not s.obs_client:
        return jsonify({'error': 'OBS client not initialized'}), 503
    try:
        success = s.obs_client.is_connected or s.obs_client.connect()
        if success:
            _on_obs_connected(s)
            return jsonify({'success': True, 'message': 'Reconnected to OBS'})
        return jsonify({'success': False, 'error': 'Failed to connect to OBS'}), 500
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/obs/health', methods=['GET'])
def obs_health_check():
    """Check OBS settings that affect game performance."""
    s = get_state()
    if not s.obs_client or not s.obs_client.is_connected:
        return jsonify({'connected': False})
    report = _obs_health_report(s)
    if report is None:
        return jsonify({'connected': False, 'error': 'Could not read OBS settings'})
    return jsonify({'connected': True, **report})


def _obs_health_report(s: AppState) -> Optional[dict]:
    """obs_health findings for the connected OBS; None if it can't be read."""
    info = s.obs_client.get_health_info()
    if info is None:
        return None
    same_disk = None
    if obs_health.is_local_host(s.config_manager.OBS_HOST):
        settings = s.obs_client.get_recording_settings() or {}
        record_dir = settings.get('record_directory')
        same_disk = obs_health.same_disk(Path(record_dir) if record_dir else None,
                                         s.config_manager.LOG_DIR)
    return obs_health.evaluate(info, same_disk)


def _on_obs_connected(s: AppState):
    """After any (re)connect: remember the recording path, report settings issues."""
    _persist_obs_recording_path(s.obs_client, s.config_manager)
    report = _obs_health_report(s)
    for finding in (report or {}).get('findings', []):
        icon = '⚠️' if finding['severity'] == obs_health.SEVERITY_WARN else 'ℹ️'
        print(f"{LOG_PREFIXES['OBS']} {icon} {finding['title']}: {finding['detail']}")


@app.route('/api/config', methods=['GET'])
def get_config():
    """Return current configuration as JSON."""
    s = get_state()
    if s.config_manager is None:
        return jsonify({'error': 'Config not initialized'}), 500

    cm = s.config_manager
    config_data = {
        'general': {
            'log_dir': str(cm.LOG_DIR),
            'log_pattern': cm.config.get('General', 'log_pattern', raw=True),
            'recording_extension': cm.RECORDING_EXTENSION,
            'ffmpeg_path': cm.FFMPEG_PATH,
        },
        'obs': {
            'host': cm.OBS_HOST,
            'port': cm.OBS_PORT,
            'password': '[set]' if cm.OBS_PASSWORD else '',
        },
        'recording': {
            'rename_delay': cm.RENAME_DELAY,
            'min_recording_duration': cm.MIN_RECORDING_DURATION,
            'delete_short_recordings': cm.DELETE_SHORT_RECORDINGS,
            'recording_path_fallback': str(cm.RECORDING_PATH_FALLBACK or ''),
            'track_player_deaths': cm.TRACK_PLAYER_DEATHS,
            'organize_by_date': cm.ORGANIZE_BY_DATE,
            'retention_max_age_days': cm.RETENTION_MAX_AGE_DAYS,
            'retention_max_per_group': cm.RETENTION_MAX_PER_GROUP,
        },
        'difficulties': {
            'record_lfr': cm.RECORD_LFR,
            'record_normal': cm.RECORD_NORMAL,
            'record_heroic': cm.RECORD_HEROIC,
            'record_mythic': cm.RECORD_MYTHIC,
            'record_other': cm.RECORD_OTHER,
            'record_mplus': cm.RECORD_MPLUS,
        },
        'cloud_upload': {
            'enabled': cm.CLOUD_UPLOAD_ENABLED,
            'provider': cm.CLOUD_UPLOAD_PROVIDER,
            'auto_upload': cm.CLOUD_AUTO_UPLOAD,
            'delete_after_upload': cm.CLOUD_DELETE_AFTER_UPLOAD,
            'upload_rate_limit_mbps': cm.UPLOAD_RATE_LIMIT_MBPS,
            **{f'upload_{kind}': cm.is_upload_kind_enabled(kind) for kind in cm.UPLOAD_CONTENT_KINDS},
            'wcr_username': cm.WCR_USERNAME,
            'wcr_password': '[set]' if cm.WCR_PASSWORD else '',
            'wcr_guild': cm.WCR_GUILD,
            'gdrive_credentials_file': cm.GDRIVE_CREDENTIALS_FILE,
            'gdrive_folder_id': cm.GDRIVE_FOLDER_ID,
            'pov_sync_enabled': cm.POV_SYNC_ENABLED,
            'pov_sync_interval': cm.POV_SYNC_INTERVAL,
            'pov_auto_download': cm.POV_AUTO_DOWNLOAD,
            'pov_download_dir': cm.POV_DOWNLOAD_DIR,
        },
    }

    return jsonify(config_data)


@app.route('/api/config', methods=['POST'])
def save_config():
    """Save configuration changes."""
    s = get_state()
    if s.config_manager is None:
        return jsonify({'error': 'Config not initialized'}), 500

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Expected a JSON object'}), 400

    try:
        # Snapshot cloud-relevant settings before applying changes so we can
        # tell whether a reinitialisation is needed.
        _CLOUD_KEYS = {
            'cloud_upload_enabled', 'cloud_upload_provider',
            'wcr_username', 'wcr_password', 'wcr_guild',
            'gdrive_credentials_file', 'gdrive_folder_id',
            'pov_sync_enabled',
        }
        before = {k: getattr(s.config_manager, k.upper(), None) for k in _CLOUD_KEYS}

        s.config_manager.update_from_dict(data)

        after = {k: getattr(s.config_manager, k.upper(), None) for k in _CLOUD_KEYS}
        cloud_changed = before != after

        if cloud_changed:
            threading.Thread(target=restart_cloud_manager, name='cloud-reinit', daemon=True).start()

        return jsonify({'success': True, 'message': 'Configuration saved'})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': f'Could not save configuration: {e}'}), 500


# -----------------------------------------------------------------------------
# Recordings
# -----------------------------------------------------------------------------

class _PathTraversalError(Exception):
    """Raised when a requested filename escapes the recordings directory."""


def _resolve_recording_path(record_dir: Path, filename: str) -> Path:
    """Resolve filename relative to record_dir and guard against path traversal.

    Raises:
        _PathTraversalError: if the resolved path is outside record_dir.
    """
    resolved = (record_dir / filename).resolve()
    if not resolved.is_relative_to(record_dir.resolve()):
        raise _PathTraversalError(filename)
    return resolved


@app.route('/api/recordings/<path:filename>', methods=['DELETE'])
def delete_recording_endpoint(filename: str):
    try:
        record_dir = get_recording_directory()
        if not record_dir:
            return jsonify({'error': 'Recording directory not available'}), 500
        try:
            file_path = _resolve_recording_path(record_dir, filename)
        except _PathTraversalError:
            return jsonify({'error': 'Invalid path'}), 403
        if not file_path.exists():
            return jsonify({'error': 'File not found'}), 404
        # missing_ok: a video gone by now (retention, delete after upload)
        # still counts as deleted, and its sidecar must not be left behind.
        file_path.unlink(missing_ok=True)
        file_path.with_suffix('.json').unlink(missing_ok=True)
    except OSError as e:
        return jsonify({'error': f'Could not delete {filename}: {e}'}), 500
    print(f"[RECORDINGS] Deleted (user request): {filename}")
    socketio.emit('recordings_updated')
    return jsonify({'success': True, 'message': f'Deleted {filename}'})


@app.route('/video/<path:filename>')
def serve_video(filename: str):
    from flask import send_file, abort
    record_dir = get_recording_directory()
    if not record_dir:
        abort(500)
    try:
        file_path = _resolve_recording_path(record_dir, filename)
    except _PathTraversalError:
        abort(403)
    if not file_path.exists() or not file_path.is_file():
        abort(404)
    return send_file(file_path, conditional=True)


def _external_pov_dir(record_dir: Path) -> Optional[Path]:
    """The POV download dir if it lies outside the recordings tree, else None."""
    from cloud_pov_sync import resolve_pov_download_dir
    s = get_state()
    if not s.config_manager:
        return None
    pov_dir = resolve_pov_download_dir(s.config_manager, record_dir).resolve()
    if not pov_dir.exists() or pov_dir.is_relative_to(record_dir.resolve()):
        return None
    return pov_dir


@app.route('/pov-video/<path:filename>')
def serve_pov_video(filename: str):
    """Serve a downloaded POV from a download dir outside the recordings tree."""
    from flask import send_file, abort
    record_dir = get_recording_directory()
    pov_dir = _external_pov_dir(record_dir) if record_dir else None
    if not pov_dir:
        abort(404)
    try:
        file_path = _resolve_recording_path(pov_dir, filename)
    except _PathTraversalError:
        abort(403)
    if not file_path.is_file():
        abort(404)
    return send_file(file_path, conditional=True)


def _reveal_in_file_manager(path: Path):
    """Open the folder containing *path* in the OS file manager."""
    if sys.platform == 'win32':
        os.startfile(path.parent)
    elif sys.platform == 'darwin':
        subprocess.Popen(['open', '-R', str(path)])
    else:
        # A PyInstaller build points LD_LIBRARY_PATH at its bundled libs, which
        # can break the system file manager; give it the original value back.
        env = dict(os.environ)
        if 'LD_LIBRARY_PATH_ORIG' in env:
            env['LD_LIBRARY_PATH'] = env['LD_LIBRARY_PATH_ORIG']
        else:
            env.pop('LD_LIBRARY_PATH', None)
        subprocess.Popen(['xdg-open', str(path.parent)], env=env)


@app.route('/api/recordings/<path:filename>/show-in-folder', methods=['POST'])
def show_in_folder(filename: str):
    record_dir = get_recording_directory()
    if not record_dir:
        return jsonify({'error': 'Recording directory not available'}), 500
    try:
        file_path = _resolve_recording_path(record_dir, filename)
    except _PathTraversalError:
        return jsonify({'error': 'Invalid path'}), 403
    if not file_path.exists():
        return jsonify({'error': 'File not found'}), 404
    try:
        _reveal_in_file_manager(file_path)
    except OSError as e:
        return jsonify({'error': f'Could not open file manager: {e}'}), 500
    return jsonify({'success': True})


def _non_negative_int(value, fallback: int) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return fallback


@app.route('/api/retention/preview', methods=['POST'])
def preview_retention():
    """What a retention sweep would delete with the given (unsaved) limits."""
    s = get_state()
    record_dir = get_recording_directory()
    if not record_dir or not s.config_manager:
        return jsonify({'error': 'Recording directory not available'}), 500
    payload = request.get_json(silent=True) or {}
    max_age = _non_negative_int(payload.get('max_age_days'), s.config_manager.RETENTION_MAX_AGE_DAYS)
    max_per = _non_negative_int(payload.get('max_per_group'), s.config_manager.RETENTION_MAX_PER_GROUP)
    plan = plan_retention(record_dir, max_age, max_per, _pending_upload_check())

    def names(paths):
        return [p.relative_to(record_dir).as_posix() for p in paths]

    return jsonify({
        'scanned': plan.scanned,
        'by_age': names(plan.by_age),
        'by_count': names(plan.by_count),
    })


@app.route('/api/log-files')
def list_log_files():
    """Return combat log files available in the configured log directory, newest first."""
    s = get_state()
    if not s.config_manager:
        return jsonify({'error': 'Config not available'}), 500
    log_dir = s.config_manager.LOG_DIR
    if not log_dir.exists():
        return jsonify({'files': [], 'log_dir': str(log_dir), 'error': 'Log directory not found'})
    try:
        pattern = s.config_manager.LOG_PATTERN
        files = sorted(
            [f for f in log_dir.iterdir() if f.is_file() and pattern.search(f.name)],
            key=lambda f: f.stat().st_mtime,
            reverse=True,
        )
        return jsonify({
            'log_dir': str(log_dir),
            'files': [{'name': f.name, 'path': str(f), 'mtime': f.stat().st_mtime} for f in files],
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/recordings/<path:filename>/metadata')
def get_recording_metadata(filename: str):
    record_dir = get_recording_directory()
    if not record_dir:
        return jsonify({'error': 'Recording directory not available'}), 500
    try:
        video_path = _resolve_recording_path(record_dir, filename)
    except _PathTraversalError:
        return jsonify({'error': 'Invalid path'}), 403
    json_path = video_path.with_suffix('.json')
    if not json_path.exists():
        return jsonify({'error': 'No metadata found'}), 404
    try:
        with open(json_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return jsonify(data)
    except Exception as e:
        print(f"[RECORDINGS] Error reading metadata for {filename}: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/recordings/<path:filename>/protect', methods=['POST'])
def protect_recording(filename: str):
    """Keep (or stop keeping) a recording. Body: {"protected": true|false}.

    Uses WCR's `protected` field: retention and delete-after-upload skip the
    file, and the cloud copy is protected from WCR's housekeeper too.
    """
    body = request.get_json(silent=True) or {}
    if not isinstance(body.get('protected'), bool):
        return jsonify({'error': '"protected" must be true or false'}), 400
    protect = body['protected']

    record_dir = get_recording_directory()
    if not record_dir:
        return jsonify({'error': 'Recording directory not available'}), 500
    try:
        video_path = _resolve_recording_path(record_dir, filename)
    except _PathTraversalError:
        return jsonify({'error': 'Invalid path'}), 403
    if not video_path.is_file():
        return jsonify({'error': 'File not found'}), 404

    json_path = video_path.with_suffix('.json')
    try:
        data = json.loads(json_path.read_text(encoding='utf-8')) if json_path.exists() else {}
    except (OSError, ValueError) as e:
        return jsonify({'error': f'Could not read metadata: {e}'}), 500
    if not isinstance(data, dict):
        return jsonify({'error': 'Metadata is not a JSON object'}), 500

    data['protected'] = protect
    try:
        write_sidecar(json_path, data)
    except OSError as e:
        return jsonify({'error': f'Could not write metadata: {e}'}), 500

    s = get_state()
    cloud_manager = s.cloud_manager
    cloud_synced = bool(cloud_manager) and cloud_manager.set_cloud_protection(video_path.stem, protect)
    socketio.emit('recordings_updated')
    return jsonify({'protected': protect, 'cloud': cloud_synced})


@app.route('/api/recordings/<path:filename>/scan-cooldowns', methods=['POST'])
def scan_recording_cooldowns(filename: str):
    """Retroactively scan a combat log file for cooldown casts for this recording.

    Request body (JSON):
      { "log_file": "/absolute/path/to/WoWCombatLog-XXXXXX_XXXXXX.txt" }

    Reads start/duration from the recording's existing metadata JSON, runs the
    scanner, patches cooldownCasts into the JSON, and returns the cast list.
    """
    from combat_parser.cooldown_scanner import scan_log_for_cooldowns

    record_dir = get_recording_directory()
    if not record_dir:
        return jsonify({'error': 'Recording directory not available'}), 500
    try:
        video_path = _resolve_recording_path(record_dir, filename)
    except _PathTraversalError:
        return jsonify({'error': 'Invalid path'}), 403

    json_path = video_path.with_suffix('.json')
    if not json_path.exists():
        return jsonify({'error': 'No metadata JSON found for this recording'}), 404

    data = request.get_json(silent=True) or {}
    log_file = data.get('log_file')
    if not isinstance(log_file, str) or not log_file.strip():
        return jsonify({'error': 'log_file is required'}), 400

    s = get_state()
    if not s.config_manager:
        return jsonify({'error': 'Config not initialized'}), 500
    # Only combat logs may be read through this route.
    log_path = Path(log_file.strip()).resolve()
    if not log_path.is_relative_to(s.config_manager.LOG_DIR.resolve()):
        return jsonify({'error': 'Invalid log file path'}), 403
    if not log_path.is_file():
        return jsonify({'error': f'Log file not found: {log_path.name}'}), 400

    try:
        with open(json_path, 'r', encoding='utf-8') as f:
            metadata = json.load(f)
    except Exception as e:
        return jsonify({'error': f'Could not read metadata: {e}'}), 500

    start_ms = metadata.get('start')
    duration_s = metadata.get('duration')
    if not start_ms or not duration_s:
        return jsonify({'error': 'Metadata missing start or duration fields'}), 400

    try:
        casts = scan_log_for_cooldowns(log_path, int(start_ms), int(duration_s))
    except Exception as e:
        return jsonify({'error': f'Scan failed: {e}'}), 500

    metadata['cooldownCasts'] = casts
    try:
        write_sidecar(json_path, metadata)
    except OSError as e:
        return jsonify({'error': f'Could not write metadata: {e}'}), 500

    print(f"[RECORDINGS] Retroactive cooldown scan: {len(casts)} casts written to {json_path.name}")
    return jsonify({'cooldownCasts': casts, 'count': len(casts)})


@app.route('/api/recordings/<path:filename>/clip', methods=['POST'])
def create_clip(filename: str):
    """Export a clip [start, end] seconds from a recording using ffmpeg."""
    from clip_export import export_clip, ClipError, ffmpeg_available

    record_dir = get_recording_directory()
    if not record_dir:
        return jsonify({'error': 'Recording directory not available'}), 500

    try:
        source_path = _resolve_recording_path(record_dir, filename)
    except _PathTraversalError:
        return jsonify({'error': 'Invalid path'}), 403

    if not source_path.exists() or not source_path.is_file():
        return jsonify({'error': 'File not found'}), 404

    config_manager = get_state().config_manager
    ffmpeg_path = config_manager.FFMPEG_PATH if config_manager else ''
    if not ffmpeg_available(ffmpeg_path):
        return jsonify({'error': 'ffmpeg not found — install it or set its path in Config'}), 503

    payload = request.get_json(silent=True) or {}
    try:
        start = float(payload.get('start', 0))
        end = float(payload.get('end', 0))
    except (TypeError, ValueError):
        return jsonify({'error': 'start and end must be numbers'}), 400
    if not (math.isfinite(start) and math.isfinite(end)):
        return jsonify({'error': 'start and end must be finite'}), 400

    # Run ffmpeg in a background thread so the request doesn't block;
    # emit a socket event when done so the recordings list refreshes.
    def _worker():
        try:
            result = export_clip(source_path, start, end, ffmpeg_path=ffmpeg_path)
            print(f"[CLIP] Created: {result.output_path.name}")
            socketio.emit('clips_updated')
            socketio.emit('clip_complete', {
                'source': filename,
                'output': result.output_path.name,
                'duration': round(result.duration_seconds, 1),
            })
        except Exception as e:
            # Any failure must reach the UI, or its "Exporting…" state never clears.
            if not isinstance(e, ClipError):
                traceback.print_exc()
            print(f"[CLIP] Failed: {e}")
            socketio.emit('clip_complete', {
                'source': filename,
                'error': str(e),
            })

    threading.Thread(target=_worker, daemon=True).start()
    return jsonify({'success': True, 'message': 'Clip export started'})

@app.route('/api/cloud/upload/retry-failed', methods=['POST'])
def retry_failed_uploads():
    s = get_state()
    cloud_manager = s.cloud_manager
    if not cloud_manager or not cloud_manager.is_ready():
        return jsonify({'error': 'Cloud upload not available'}), 503
    count = cloud_manager.retry_failed_uploads()
    return jsonify({'success': True, 'requeued': count})


@app.route('/api/cloud/upload/<path:filename>', methods=['POST'])
def queue_cloud_upload(filename: str):
    s = get_state()
    cloud_manager = s.cloud_manager
    if not cloud_manager or not cloud_manager.is_ready():
        return jsonify({'error': 'Cloud upload not available'}), 503
    try:
        record_dir = get_recording_directory()
        if not record_dir:
            return jsonify({'error': 'Recording directory not available'}), 500
        try:
            file_path = _resolve_recording_path(record_dir, filename)
        except _PathTraversalError:
            return jsonify({'error': 'Invalid path'}), 403
        if not file_path.exists():
            return jsonify({'error': 'File not found'}), 404

        from cloud_upload import VideoMetadata
        metadata = VideoMetadata.for_file(file_path)

        success = cloud_manager.queue_upload(file_path=file_path, metadata=metadata)
        if success:
            return jsonify({'success': True, 'message': f'Queued {filename} for upload'})
        return jsonify({'success': False, 'error': 'Failed to queue upload'}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    
@app.route('/recordings')
def recordings_page():
    return _render_recordings_page()


@app.route('/stats')
def stats_page():
    return render_template('stats.html')


@app.route('/clips')
def clips_page():
    return render_template('clips.html')


@app.route('/api/clips')
def get_clips():
    """List all exported clip files."""
    record_dir = get_recording_directory()
    if not record_dir:
        return jsonify({'clips': [], 'directory': None})
    try:
        s = get_state()
        ext = s.config_manager.RECORDING_EXTENSION.lower() if s.config_manager else '.mp4'
        clips = []
        for file in record_dir.rglob(f'*{ext}'):
            if is_clip(file) and file.is_file():
                stat = _stat_or_none(file)
                if not stat:
                    continue
                clips.append({
                    'name': str(file.relative_to(record_dir)),
                    'size': stat.st_size,
                    'modified': stat.st_mtime,
                })
        clips.sort(key=lambda x: x['modified'], reverse=True)
        return jsonify({'clips': clips, 'directory': str(record_dir)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/clips/<path:filename>', methods=['DELETE'])
def delete_clip(filename: str):
    """Delete a clip file."""
    record_dir = get_recording_directory()
    if not record_dir:
        return jsonify({'error': 'Recording directory not available'}), 500
    try:
        clip_path = _resolve_recording_path(record_dir, filename)
    except _PathTraversalError:
        return jsonify({'error': 'Invalid path'}), 403
    if not is_clip(clip_path):
        return jsonify({'error': 'Not a clip file'}), 400
    if not clip_path.exists():
        return jsonify({'error': 'File not found'}), 404
    try:
        clip_path.unlink()
        socketio.emit('clips_updated')
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/clips/<path:filename>/rename', methods=['POST'])
def rename_clip(filename: str):
    """Rename a clip file. Expects JSON body: {"name": "new display name"}"""
    record_dir = get_recording_directory()
    if not record_dir:
        return jsonify({'error': 'Recording directory not available'}), 500
    try:
        clip_path = _resolve_recording_path(record_dir, filename)
    except _PathTraversalError:
        return jsonify({'error': 'Invalid path'}), 403
    if not is_clip(clip_path):
        return jsonify({'error': 'Not a clip file'}), 400
    if not clip_path.exists():
        return jsonify({'error': 'File not found'}), 404

    payload = request.get_json(silent=True) or {}
    new_name = str(payload.get('name') or '').strip()
    if not new_name:
        return jsonify({'error': 'Name is required'}), 400

    # Sanitise: strip characters that are invalid in filenames
    invalid_chars = r'<>:"/\\|?*'
    for ch in invalid_chars:
        new_name = new_name.replace(ch, '_')
    new_name = new_name.strip('. ')
    if not new_name:
        return jsonify({'error': 'Name is invalid after sanitisation'}), 400

    # Preserve the _clip_START-END suffix and extension
    clip_suffix = clip_path.stem[len(strip_clip_suffix(clip_path.stem)):]
    new_stem = new_name + clip_suffix
    new_path = clip_path.parent / (new_stem + clip_path.suffix)

    if new_path == clip_path:
        return jsonify({'success': True, 'name': str(new_path.relative_to(record_dir))})
    if new_path.exists():
        return jsonify({'error': 'A file with that name already exists'}), 409

    try:
        clip_path.rename(new_path)
        socketio.emit('clips_updated')
        return jsonify({'success': True, 'name': str(new_path.relative_to(record_dir))})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/stats')
def get_stats():
    """Aggregate statistics across all recording JSON sidecars."""
    record_dir = get_recording_directory()
    if not record_dir:
        return jsonify({'error': 'Recording directory not available'}), 500

    encounters = []
    for json_path in sidecars.json_files(record_dir):
        data = sidecars.read(json_path)
        # Skip files that don't look like recording metadata
        if not data or ('encounterName' not in data and 'category' not in data):
            continue
        # Downloaded POVs are other players' copies of pulls, not yours.
        if data.get('pov'):
            continue
        # Cached sidecars are shared: copy before correcting old category spellings.
        encounters.append({**data, 'category': normalize_category(data.get('category'))})

    return jsonify({'encounters': encounters})


def _persist_obs_recording_path(obs_client, config_manager):
    """Read the recording directory from OBS and save it as recording_path_fallback.

    This means the recordings page keeps working even when OBS is not running,
    because get_recording_directory() falls back to the stored path.
    """
    try:
        settings = obs_client.get_recording_settings()
        record_dir = settings.get('record_directory') if settings else None
        if not record_dir:
            return
        current = str(config_manager.RECORDING_PATH_FALLBACK or '')
        if current == record_dir:
            return  # already up to date — skip the write
        config_manager.config.set('Recording', 'recording_path_fallback', record_dir)
        config_manager.save()
        print(f"[CONFIG] Saved OBS recording path: {record_dir}")
    except Exception as e:
        print(f"[CONFIG] Could not persist OBS recording path: {e}")


def get_recording_directory() -> Optional[Path]:
    s = get_state()
    if s.combat_parser and s.combat_parser.file_manager:
        try:
            record_dir = s.combat_parser.file_manager.get_recording_directory()
            if record_dir and record_dir.exists():
                return record_dir
        except Exception as e:
            print(f"[RECORDINGS] Error getting directory from file_manager: {e}")

    if s.config_manager and s.config_manager.RECORDING_PATH_FALLBACK:
        fallback = s.config_manager.RECORDING_PATH_FALLBACK
        if fallback.exists():
            return fallback

    return None


def _stat_or_none(path: Path) -> Optional[os.stat_result]:
    """stat(), or None if the file vanished (retention, a delete) mid-scan."""
    try:
        return path.stat()
    except OSError:
        return None


def _recording_summary(meta: dict) -> dict:
    """The sidecar fields the recordings list shows."""
    return {
        'result': meta.get('result'),
        'duration': meta.get('duration'),
        'deaths': meta.get('deaths', []),
        'uniqueHash': meta.get('uniqueHash'),
        'start': meta.get('start'),
        # Lets the UI show recordings regardless of filename scheme.
        'encounterName': meta.get('encounterName'),
        'difficulty': meta.get('difficulty'),
        'difficultyID': meta.get('difficultyID'),
        'bossPercent': meta.get('bossPercent'),
        'category': meta.get('category'),
        'player': (meta.get('player') or {}).get('_name'),
        'protected': bool(meta.get('protected')),
    }


def list_recording_files() -> list:
    s = get_state()
    record_dir = get_recording_directory()
    if not record_dir or not record_dir.exists():
        return []

    ext = s.config_manager.RECORDING_EXTENSION.lower() if s.config_manager else '.mp4'
    recordings = []

    for file in record_dir.rglob(f'*{ext}'):
        # Clips have their own page (/api/clips) and no sidecar.
        if is_clip(file) or not file.is_file():
            continue
        stat = _stat_or_none(file)
        if not stat:
            continue
        # A missing or unreadable sidecar still lists the file (meta None),
        # so the user can see and delete it.
        meta = sidecars.read(file.with_suffix('.json'))
        if meta and meta.get('pov'):
            continue
        summary = _recording_summary(meta) if meta else None
        recordings.append({
            'name': str(file.relative_to(record_dir)),
            'size': stat.st_size,
            'modified': stat.st_mtime,
            'meta': summary,
        })

    recordings.sort(key=lambda x: x['modified'], reverse=True)
    return recordings


@app.route('/api/recordings')
def get_recordings():
    try:
        recordings = list_recording_files()
        record_dir = get_recording_directory()
        return jsonify({
            'recordings': recordings,
            'directory': str(record_dir) if record_dir else None,
        })
    except Exception as e:
        print(f"[RECORDINGS] Error in get_recordings: {e}")
        return jsonify({'error': str(e)}), 500

# -----------------------------------------------------------------------------
# Cloud Upload API Routes
# -----------------------------------------------------------------------------

@app.route('/api/cloud/status')
def get_cloud_status():
    """Get current cloud upload status (same shape as the cloud_status event)."""
    return jsonify(_cloud_status())


@app.route('/api/recordings/<path:filename>/local-povs')
def get_local_povs_for_recording(filename: str):
    """Return local downloaded POV files that share this recording's uniqueHash."""
    record_dir = get_recording_directory()
    if not record_dir:
        return jsonify({'povs': []}), 200
    try:
        video_path = _resolve_recording_path(record_dir, filename)
    except _PathTraversalError:
        return jsonify({'error': 'Invalid path'}), 403

    json_path = video_path.with_suffix('.json')
    meta = sidecars.read(json_path)
    if meta is None:
        return jsonify({'povs': []}), 200

    unique_hash = meta.get('uniqueHash', '')
    main_start = meta.get('start', 0)
    if not unique_hash:
        return jsonify({'povs': []}), 200

    s = get_state()
    ext = s.config_manager.RECORDING_EXTENSION.lower() if s.config_manager else '.mp4'
    povs = []

    roots = [(record_dir, '/video/')]
    pov_dir = _external_pov_dir(record_dir)
    if pov_dir:
        roots.append((pov_dir, '/pov-video/'))

    for root, url_prefix, candidate_json in (
            (root, prefix, j) for root, prefix in roots for j in sidecars.json_files(root)):
        if candidate_json == json_path:
            continue
        try:
            pov_meta = sidecars.read(candidate_json)
            if not pov_meta or pov_meta.get('uniqueHash') != unique_hash:
                continue
            if not pov_meta.get('pov'):
                continue
            c_start = int(pov_meta.get('start') or 0)
            if c_start and main_start and abs(c_start - main_start) > POV_START_TOLERANCE_MS:
                continue
            video_file = candidate_json.with_suffix(ext)
            if not video_file.exists():
                continue
            name = video_file.relative_to(root).as_posix()
            povs.append({
                'name': name,
                'url': url_prefix + '/'.join(quote(part) for part in name.split('/')),
                'start': pov_meta.get('start', 0),
                'duration': pov_meta.get('duration', 0),
                'player': pov_meta.get('player'),
                'pov': pov_meta.get('pov', False),
            })
        except Exception:
            continue

    return jsonify({'povs': povs, 'main_start': main_start})


@app.route('/api/cloud/povs')
def get_available_povs():
    """
    Return POVs available for download, grouped by uniqueHash.

    Response shape:
      {
        "enabled": bool,
        "povs": {
          "<uniqueHash>": [
            { videoKey, videoName, encounterName, difficulty, result,
              duration, player, category, start }, ...
          ]
        }
      }
    """
    s = get_state()
    cloud_manager = s.cloud_manager
    if not cloud_manager or not cloud_manager.pov_sync:
        return jsonify({'enabled': False, 'povs': {}})

    raw = cloud_manager.get_available_povs()
    # Strip heavy/stale signed URLs before sending to the browser
    safe = {}
    for h, videos in raw.items():
        safe[h] = [_safe_pov_video(v) for v in videos]

    return jsonify({'enabled': True, 'povs': safe})


def _safe_pov_video(v: dict) -> dict:
    """Return a browser-safe subset of a cloud video object (no signed URLs)."""
    return {
        'videoKey':     v.get('videoKey', ''),
        'videoName':    v.get('videoName', ''),
        'uniqueHash':   v.get('uniqueHash', ''),
        'encounterName': v.get('encounterName', ''),
        'difficulty':   v.get('difficulty', ''),
        'difficultyID': v.get('difficultyID'),
        'result':       v.get('result', False),
        'duration':     v.get('duration', 0),
        'category':     v.get('category', ''),
        'start':        v.get('start', 0),
        'player':       v.get('player'),
    }


@app.route('/api/cloud/povs/<path:unique_hash>/download', methods=['POST'])
def download_povs_for_hash(unique_hash: str):
    """Queue all available POVs for a specific encounter uniqueHash."""
    s = get_state()
    cloud_manager = s.cloud_manager
    if not cloud_manager or not cloud_manager.pov_sync:
        return jsonify({'error': 'POV sync not available'}), 503

    count = cloud_manager.queue_all_povs_for_hash(unique_hash)
    return jsonify({'success': True, 'queued': count})


@app.route('/api/cloud/povs/download', methods=['POST'])
def download_single_pov():
    """Queue a single POV for download by videoKey. Body: {"videoKey": "..."}"""
    s = get_state()
    cloud_manager = s.cloud_manager
    if not cloud_manager or not cloud_manager.pov_sync:
        return jsonify({'error': 'POV sync not available'}), 503

    data = request.get_json(silent=True) or {}
    video_key = (data.get('videoKey') or '').strip()
    if not video_key:
        return jsonify({'error': 'videoKey is required'}), 400

    ok = cloud_manager.queue_pov_download(video_key)
    if ok:
        return jsonify({'success': True})
    return jsonify({'success': False, 'error': 'Video not found or already downloaded'}), 404


@app.route('/api/cloud/pov-sync/status')
def get_pov_sync_status():
    """Return POV sync status (last sync time, queue size, etc.)."""
    s = get_state()
    cloud_manager = s.cloud_manager
    if not cloud_manager:
        return jsonify({'enabled': False})
    return jsonify(cloud_manager.get_pov_status())


@app.route('/api/cloud/pov-sync/trigger', methods=['POST'])
def trigger_pov_sync():
    """Force an immediate POV sync."""
    s = get_state()
    cloud_manager = s.cloud_manager
    if not cloud_manager or not cloud_manager.pov_sync:
        return jsonify({'error': 'POV sync not available'}), 503
    cloud_manager.trigger_pov_sync()
    return jsonify({'success': True, 'message': 'Sync triggered'})


@app.route('/api/cloud/test-connection', methods=['POST'])
def test_cloud_connection():
    """Test cloud connection with provided credentials."""
    s = get_state()
    if not s.config_manager:
        return jsonify({'error': 'Config not initialized'}), 500

    try:
        loop = asyncio.new_event_loop()
        result = loop.run_until_complete(_test_cloud_connection_async())
        loop.close()
        return jsonify(result)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


async def _test_cloud_connection_async():
    """Log in with the saved settings; nothing is started, so nothing leaks."""
    from cloud_integration import CloudUploadManager
    s = get_state()
    try:
        if await CloudUploadManager(s.config_manager).authenticate_only():
            return {'success': True, 'message': 'Connection successful'}
        return {'success': False, 'error': 'Failed to connect'}
    except Exception as e:
        return {'success': False, 'error': str(e)}


# -----------------------------------------------------------------------------
# WebSocket Events
# -----------------------------------------------------------------------------

@socketio.on('connect')
def handle_connect(auth=None):
    """Handle client connection - send current status and event log."""
    # Socket.IO bypasses before_request, so repeat the DNS-rebinding check.
    if _is_foreign_host():
        return False
    s = get_state()
    print(f"{LOG_PREFIXES['WEBSOCKET']} Client connected")
    status = build_status()
    emit('status', status)
    emit('event_log', list(s.event_log))
    emit('console_log_init', list(console_log))


@socketio.on('request_status')
def handle_status_request(auth=None):
    """Handle explicit status request from client."""
    print(f"{LOG_PREFIXES['WEBSOCKET']} Status requested by client")
    status = build_status()
    emit('status', status)


# -----------------------------------------------------------------------------
# Status
# -----------------------------------------------------------------------------

_disk_status_cache = {'checked_at': 0.0, 'value': None}


def _disk_status() -> Optional[dict]:
    """Free space on the recordings drive, refreshed at most every
    DISK_CHECK_INTERVAL_SECONDS."""
    now = time.time()
    if now - _disk_status_cache['checked_at'] < DISK_CHECK_INTERVAL_SECONDS:
        return _disk_status_cache['value']
    _disk_status_cache['checked_at'] = now
    value = None
    record_dir = get_recording_directory()
    if record_dir:
        try:
            usage = shutil.disk_usage(record_dir)
            value = {
                'free_gb': round(usage.free / 1024 ** 3, 1),
                'total_gb': round(usage.total / 1024 ** 3, 1),
                'is_low': usage.free < LOW_DISK_SPACE_BYTES,
            }
        except OSError as e:
            print(f"[STATUS] Could not read disk usage: {e}")
    _disk_status_cache['value'] = value
    return value


def build_status() -> dict:
    """Build current status dictionary."""
    s = get_state()

    recorder_state = {}
    if s.state_manager:
        summary = s.state_manager.summary()
        recorder_state = {
            'recording': summary.get('recording', False),
            'manual_recording': summary.get('manual_recording', False),
            'encounter_active': summary.get('encounter_active', False),
            'boss_name': summary.get('boss_name'),
            'boss_id': summary.get('boss_id'),
            'difficulty_id': summary.get('difficulty_id'),
            'encounter_duration': round(summary.get('encounter_duration', 0), 1),
            'recording_duration': round(summary.get('recording_duration', 0), 1),
            'dungeon_active': summary.get('dungeon_active', False),
            'dungeon_name': summary.get('dungeon_name'),
            'dungeon_level': summary.get('dungeon_level'),
        }

    monitor_state = {}
    if s.log_monitor:
        monitor_status = s.log_monitor.get_status()
        current_log = monitor_status.get('current_log')
        monitor_state = {
            'is_monitoring': monitor_status.get('is_monitoring', False),
            'is_tailing': monitor_status.get('is_tailing', False),
            'current_log': Path(current_log).name if current_log else None,
            'current_log_full': current_log,
            'directory': monitor_status.get('directory'),
        }

    return {
        'timestamp': time.time(),
        'recorder_running': s.recorder_running,
        'obs_connected': s.obs_client.is_connected if s.obs_client else False,
        'recorder': recorder_state,
        'log_monitor': monitor_state,
        'disk': _disk_status(),
    }


def _cloud_status() -> dict:
    """Cloud upload state for the UI (queue counters flattened, full queue
    status under 'queue')."""
    cloud_manager = get_state().cloud_manager
    if not cloud_manager:
        return {'enabled': False, 'authenticated': False, 'error': 'Cloud manager not initialized'}
    queue_status = cloud_manager.get_queue_status()
    return {
        'enabled': True,
        'authenticated': cloud_manager.is_ready(),
        'provider': queue_status.get('provider', ''),
        'queue_size': queue_status.get('queue_size', 0),
        'active_upload': queue_status.get('active_upload'),
        'waiting_for_recording': queue_status.get('waiting_for_recording', False),
        'completed_count': queue_status.get('completed_count', 0),
        'failed_count': queue_status.get('failed_count', 0),
        'storage': cloud_manager.get_storage_info() or None,
        'queue': queue_status,
    }


def broadcast_cloud_status():
    """Broadcast current cloud upload status to all clients."""
    socketio.emit('cloud_status', _cloud_status())


def broadcast_upload_progress(progress: UploadProgress):
    """Broadcast upload progress to all clients."""
    data = {
        'video_name': progress.video_name,
        'progress_percent': round(progress.progress_percent, 1),
        'uploaded_mb': round(progress.uploaded_bytes / (1024**2), 1),
        'total_mb': round(progress.total_bytes / (1024**2), 1),
        'upload_speed': format_upload_speed(progress.upload_speed),
        'status': progress.status,
        'error': progress.error,
    }
    socketio.emit('upload_progress', data)


def broadcast_download_progress(progress: DownloadProgress):
    """Broadcast POV download progress to all clients."""
    data = {
        'video_key': progress.video_key,
        'progress_percent': round(progress.progress_percent, 1),
        'downloaded_mb': round(progress.downloaded_bytes / (1024**2), 1),
        'total_mb': round(progress.total_bytes / (1024**2), 1),
        'status': progress.status,
        'error': progress.error,
    }
    socketio.emit('pov_download_progress', data)
    if progress.status == 'completed':
        socketio.emit('recordings_updated')


def format_upload_speed(bytes_per_sec: float) -> str:
    """Format upload speed for display."""
    if bytes_per_sec < 1024:
        return f"{bytes_per_sec:.0f} B/s"
    elif bytes_per_sec < 1024**2:
        return f"{bytes_per_sec / 1024:.1f} KB/s"
    else:
        return f"{bytes_per_sec / (1024**2):.1f} MB/s"


# -----------------------------------------------------------------------------
# Status Broadcast Loop
# -----------------------------------------------------------------------------

def _reconnect_obs(s: AppState):
    if s.obs_client.connect():
        print(f"{LOG_PREFIXES['OBS']} ✅ Auto-reconnected to OBS")
        _on_obs_connected(s)


class _ObsReconnector:
    """Passively reconnects to OBS while it is down (e.g. started after the
    recorder). connect() blocks up to the OBS timeout, so it runs on its own
    thread and never stalls status pushes."""

    def __init__(self):
        self._last_attempt = 0.0
        self._thread: Optional[threading.Thread] = None

    def maybe_reconnect(self, s: AppState):
        if not s.obs_client or s.obs_client.is_connected:
            return
        if self._thread and self._thread.is_alive():
            return
        now = time.time()
        if now - self._last_attempt < OBS_RECONNECT_INTERVAL_SECONDS:
            return
        self._last_attempt = now
        self._thread = threading.Thread(
            target=_reconnect_obs, args=(s,), name='obs-reconnect', daemon=True)
        self._thread.start()


def _status_change_key(status: dict) -> tuple:
    """The status fields whose change is worth a push to clients."""
    recorder = status.get('recorder') or {}
    log_mon = status.get('log_monitor') or {}
    return (
        recorder.get('recording'),
        recorder.get('encounter_active'),
        recorder.get('boss_name'),
        recorder.get('dungeon_active'),
        recorder.get('dungeon_name'),
        log_mon.get('current_log'),
        status.get('obs_connected'),
        (status.get('disk') or {}).get('is_low'),
    )


def status_broadcast_loop():
    """Background thread that broadcasts status updates."""
    last_status = None
    last_cloud_broadcast = 0.0
    reconnector = _ObsReconnector()

    while not shutdown_event.is_set():
        try:
            reconnector.maybe_reconnect(get_state())

            status = build_status()
            status_key = _status_change_key(status)
            if status_key != last_status:
                socketio.emit('status', status)
                last_status = status_key

            now = time.time()
            if now - last_cloud_broadcast >= CLOUD_STATUS_INTERVAL_SECONDS:
                broadcast_cloud_status()
                last_cloud_broadcast = now

        except Exception as e:
            print(f"{LOG_PREFIXES['WEBSOCKET']} Error: {e}")

        shutdown_event.wait(STATUS_BROADCAST_INTERVAL)


# -----------------------------------------------------------------------------
# Event Handling
# -----------------------------------------------------------------------------

def handle_combat_event(event: dict):
    """Handle combat events from the parser."""
    s = get_state()
    s.event_log.append(event)
    socketio.emit('combat_event', event)


def _pending_upload_check():
    """Predicate for files retention must leave alone because they still
    have to upload. Without a running manager the saved queue is read."""
    s = get_state()
    cloud_manager = s.cloud_manager
    if cloud_manager:
        return cloud_manager.is_upload_pending
    if not (s.config_manager and s.config_manager.CLOUD_UPLOAD_ENABLED):
        return lambda _path: False
    pending = saved_pending_uploads(s.config_manager)
    return lambda path: path.resolve() in pending


def _run_retention_sweep():
    """Run the retention policy if either rule is configured. Safe to call
    at any time — no-ops when both rules are 0."""
    s = get_state()
    if not s.config_manager:
        return
    max_age = s.config_manager.RETENTION_MAX_AGE_DAYS
    max_per = s.config_manager.RETENTION_MAX_PER_GROUP
    if max_age <= 0 and max_per <= 0:
        return
    record_dir = get_recording_directory()
    if not record_dir:
        return
    if not (s.combat_parser and s.combat_parser.file_manager):
        return
    try:
        apply_retention(
            record_dir=record_dir,
            file_manager=s.combat_parser.file_manager,
            max_age_days=max_age,
            max_per_group=max_per,
            is_pending_upload=_pending_upload_check(),
        )
    except Exception as e:
        print(f"[Retention] Error during sweep: {e}")


def handle_recording_saved(recording_info: dict = None):
    """Handle recording saved event — notify clients and trigger cloud upload."""
    s = get_state()
    cloud_manager = s.cloud_manager
    socketio.emit('recordings_updated')

    # Retention sweeps after every save. Cheap when disabled.
    _run_retention_sweep()

    if not (cloud_manager and cloud_manager.is_ready() and s.combat_parser):
        return

    info = recording_info or {}
    duration = info.get('duration', 0)
    # The fight's own metadata: the parser's current_metadata may already
    # belong to the next pull.
    parsed_meta = info.get('metadata')
    if parsed_meta is None:
        print("[Cloud] Saved recording has no metadata; skipping upload")
        return

    if not should_auto_upload(s.config_manager, duration,
                              parsed_meta.category, parsed_meta.difficulty_id):
        return

    if not info.get('path'):
        print("[Cloud] Saved recording has no path; skipping upload")
        return

    try:
        file_path = Path(info['path'])

        from cloud_upload import VideoMetadata
        metadata = VideoMetadata.for_file(file_path)
        cloud_manager.queue_upload(file_path=file_path, metadata=metadata)
        print(f"[Cloud] Queued for upload: {file_path.name}")

    except Exception as e:
        print(f"[Cloud] Error queuing upload: {e}")


_cloud_restart_lock = threading.Lock()


def restart_cloud_manager():
    """(Re)build the cloud manager from the current config. Blocking.

    Serialised, so the startup login and config saves in quick succession
    never run two managers (each with an upload worker) at once.
    """
    s = get_state()
    with _cloud_restart_lock:
        old = s.cloud_manager
        if old:
            s.cloud_manager = None
            try:
                asyncio.run(old.shutdown(wait_for_workers=True))
            except Exception as e:
                print(f"[Cloud] ⚠️ Error shutting down the old cloud manager: {e}")
        asyncio.run(init_cloud_manager())
        broadcast_cloud_status()


async def init_cloud_manager():
    """Initialize cloud upload manager asynchronously."""
    s = get_state()

    if not s.config_manager.CLOUD_UPLOAD_ENABLED:
        print("[Cloud] Cloud upload disabled in config")
        return

    try:
        def _is_recording() -> bool:
            sm = get_state().state_manager
            return bool(sm and sm.is_recording)

        manager = await initialize_cloud_upload(
            s.config_manager,
            get_recording_dir_fn=get_recording_directory,
            is_recording_fn=_is_recording,
        )
        if not manager:
            print("[Cloud] ❌ Failed to initialize cloud manager")
            return
        manager.set_progress_callback(broadcast_upload_progress)
        manager.on_local_copy_deleted = lambda: socketio.emit('recordings_updated')
        manager.set_pov_progress_callback(broadcast_download_progress)
        s.cloud_manager = manager
        print("[Cloud] ✅ Cloud manager initialized")
    except Exception as e:
        print(f"[Cloud] ❌ Initialization error: {e}")
        traceback.print_exc()


# -----------------------------------------------------------------------------
# Recorder Initialization
# -----------------------------------------------------------------------------

def init_recorder(config_path: Path) -> bool:
    """Initialize recorder components."""
    s = get_state()

    try:
        s.config_manager = ConfigManager(config_path)

        print(f"{LOG_PREFIXES['RECORDER']} Connecting to OBS...")
        s.obs_client = OBSClient(
            host=s.config_manager.OBS_HOST,
            port=s.config_manager.OBS_PORT,
            password=s.config_manager.OBS_PASSWORD
        )

        if not s.obs_client.connect():
            print(f"{LOG_PREFIXES['RECORDER']} Warning: Could not connect to OBS")
            print(f"{LOG_PREFIXES['RECORDER']} Recording will not work until OBS is connected")
        else:
            print(f"{LOG_PREFIXES['RECORDER']} Connected to OBS")
            _on_obs_connected(s)

        s.state_manager = RecordingState()

        s.combat_parser = CombatParser(s.obs_client, s.state_manager, s.config_manager)
        s.combat_parser.on_event = handle_combat_event
        s.combat_parser.on_recording_saved = handle_recording_saved

        s.log_monitor = LogMonitor(s.config_manager.LOG_DIR, s.combat_parser)

        s.combat_parser.get_log_path = lambda: s.log_monitor.handler.current_log if s.log_monitor.handler else None

        if s.config_manager.LOG_DIR.exists():
            s.log_monitor.start()
            print(f"{LOG_PREFIXES['RECORDER']} Monitoring: {s.config_manager.LOG_DIR}")
        else:
            print()
            print(f"⚠️  {LOG_PREFIXES['RECORDER']} LOG DIRECTORY NOT FOUND")
            print(f"   Path: {s.config_manager.LOG_DIR}")
            print("   Please update 'log_dir' in your config.ini")
            print()

        # Cloud login (Google OAuth, WCR) can take minutes; don't hold up the
        # web server, which Electron waits on.
        threading.Thread(target=restart_cloud_manager, name='cloud-init', daemon=True).start()

        # One-off retention sweep on startup (no-op if disabled in config)
        _run_retention_sweep()

        s.recorder_running = True
        return True

    except Exception as e:
        print(f"{LOG_PREFIXES['RECORDER']} Initialization error: {e}")
        return False


_shutdown_lock = threading.Lock()
_has_shut_down = False


def shutdown_recorder():
    """Clean shutdown of recorder components. Safe to call more than once."""
    global _has_shut_down
    with _shutdown_lock:
        if _has_shut_down:
            return
        _has_shut_down = True

    s = get_state()

    print("[RECORDER] Shutting down...")
    s.recorder_running = False

    if s.log_monitor:
        s.log_monitor.stop()

    # Drains the parser's OBS queue first, so a start still queued there
    # can't run after the stop below.
    if s.combat_parser:
        s.combat_parser.shutdown()

    # Leaving OBS recording after we exit would record forever.
    if s.obs_client and s.state_manager and s.state_manager.recording:
        print("[RECORDER] Stopping active OBS recording")
        s.obs_client.stop_recording()

    if s.cloud_manager:
        print("[Cloud] Shutting down cloud manager...")
        try:
            asyncio.run(s.cloud_manager.shutdown())
        except Exception as e:
            print(f"[Cloud] Error during shutdown: {e}")

    if s.obs_client:
        s.obs_client.disconnect()

    print("[RECORDER] Shutdown complete")


# -----------------------------------------------------------------------------
# Main Entry Point
# -----------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description='WoW Raid Recorder with Web frontend')
    parser.add_argument('--config', type=Path, default=Path('config.ini'),
                        help='Path to configuration file')
    parser.add_argument('--host', default=DEFAULT_WEB_HOST,
                        help=f'Web server host (default: {DEFAULT_WEB_HOST})')
    parser.add_argument('--port', type=int, default=DEFAULT_WEB_PORT,
                        help=f'Web server port (default: {DEFAULT_WEB_PORT})')
    parser.add_argument('--no-recorder', action='store_true',
                        help='Start web GUI only, without recorder')
    parser.add_argument('--debug', action='store_true',
                        help='Enable debug mode')

    args = parser.parse_args()
    app.config['RESTRICT_TO_LOOPBACK'] = args.host in _LOOPBACK_HOSTNAMES

    def signal_handler(sig, frame):
        print("\n[APP] Shutdown requested...")
        shutdown_event.set()
        shutdown_recorder()
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    install_log_capture()

    if not args.no_recorder:
        if not init_recorder(args.config):
            print("[APP] Warning: Recorder initialization failed")
    else:
        get_state().config_manager = ConfigManager(args.config)

    broadcast_thread = threading.Thread(target=status_broadcast_loop, daemon=True)
    broadcast_thread.start()

    print(f"[APP] Starting web server at http://{args.host}:{args.port}")
    socketio.run(app, host=args.host, port=args.port, debug=args.debug, allow_unsafe_werkzeug=True)


if __name__ == '__main__':
    main()
