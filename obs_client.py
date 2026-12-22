"""
OBS WebSocket Client for WoW Raid Recorder.
Handles communication with OBS Studio for recording control.
"""

import functools
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

import obsws_python as obs
from obsws_python.error import OBSSDKRequestError

from constants import (
    DEFAULT_OBS_HOST,
    DEFAULT_OBS_PORT,
    DEFAULT_OBS_TIMEOUT,
    LOG_PREFIXES,
)


# Profile parameters that decide the recording encoder (see obs_health).
_HEALTH_PROFILE_PARAMETERS = (
    ('Output', 'Mode'),
    ('SimpleOutput', 'RecQuality'),
    ('SimpleOutput', 'RecEncoder'),
    ('SimpleOutput', 'StreamEncoder'),
    ('AdvOut', 'RecType'),
    ('AdvOut', 'RecEncoder'),
    ('AdvOut', 'Encoder'),
)


@dataclass(frozen=True)
class StopResult:
    """Outcome of a stop request.

    ``stopped`` is False when nothing was recording or the request failed, so
    callers must not treat any file on disk as this recording.
    ``output_path`` is the file OBS wrote; None if OBS didn't report it.
    """
    stopped: bool
    output_path: Optional[Path] = None


def _locked(method):
    """Run *method* under the client's lock.

    The status loop, the reconnect route and the parser's OBS worker all use
    one client; without the lock a reconnect could replace (and leak) a
    ReqClient, or tear it down in the middle of another thread's request.
    """
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


class OBSClient:
    """Client for OBS WebSocket communication."""
    
    # ---------------------------------------------------------------------
    # Initialization
    # ---------------------------------------------------------------------
    
    def __init__(self, host: str = DEFAULT_OBS_HOST, 
                 port: int = DEFAULT_OBS_PORT, 
                 password: str = '', 
                 timeout: int = DEFAULT_OBS_TIMEOUT):
        """Initialize OBS client.
        
        Args:
            host: OBS WebSocket host
            port: OBS WebSocket port
            password: OBS WebSocket password
            timeout: Connection timeout in seconds
        """
        self.host = host
        self.port = port
        self.password = password
        self.timeout = timeout
        self.client = None
        self._is_connected = False
        self._cached_record_directory: str = ''
        self._lock = threading.RLock()
    
    # ---------------------------------------------------------------------
    # Connection Management
    # ---------------------------------------------------------------------
    
    @_locked
    def connect(self) -> bool:
        """Establish connection to OBS WebSocket.
        
        Returns:
            True if connected successfully, False otherwise
        """
        # Always tear down any previous client before creating a new one.
        # obsws_python's ReqClient spawns a background thread on init; leaving
        # a stale instance alive blocks the new connection attempt.
        if self.client is not None:
            try:
                self.client.disconnect()
            except Exception:
                pass
            self.client = None
            self._is_connected = False

        try:
            self.client = obs.ReqClient(
                host=self.host,
                port=self.port,
                password=self.password,
                timeout=self.timeout
            )
            self._is_connected = True
            print(f"{LOG_PREFIXES['OBS']} ✅ Connected to OBS WebSocket")
            return True
            
        except Exception as e:
            print(f"{LOG_PREFIXES['OBS']} ❌ Failed to connect: {e}")
            self.client = None
            self._is_connected = False
            return False
    
    @_locked
    def disconnect(self):
        """Disconnect from OBS WebSocket."""
        # Also closes a client already marked dead, whose socket thread is
        # still running.
        if self.client:
            try:
                self.client.disconnect()
                print(f"{LOG_PREFIXES['OBS']} 🔌 Disconnected from OBS")
            except Exception as e:
                print(f"{LOG_PREFIXES['OBS']} ⚠️ Error during disconnect: {e}")
            finally:
                self.client = None
                self._is_connected = False
    
    @property
    def is_connected(self) -> bool:
        """Check if client is connected."""
        return self._is_connected and self.client is not None
    
    # ---------------------------------------------------------------------
    # Recording Control
    # ---------------------------------------------------------------------
    
    @_locked
    def start_recording(self) -> bool:
        """Start OBS recording.
        
        Returns:
            True if recording started successfully, False otherwise
        """
        if not self._ensure_connection():
            return False
        
        try:
            status = self.get_recording_status()
            if status and status.get('is_recording', False):
                print(f"{LOG_PREFIXES['OBS']} ⚠️ Recording already active")
                return True

            self.client.start_record()
            print(f"{LOG_PREFIXES['OBS']} ⏺️ Recording started")
            
            # Brief pause to ensure recording initializes
            time.sleep(0.5)
            return True
            
        except Exception as e:
            print(f"{LOG_PREFIXES['OBS']} ❌ Failed to start recording: {e}")
            self._note_request_failure(e)
            return False
    
    @_locked
    def stop_recording(self) -> StopResult:
        """Stop OBS recording and report the file it wrote."""
        if not self._ensure_connection():
            return StopResult(stopped=False)

        try:
            status = self.get_recording_status()
            if not status or not status.get('is_recording', False):
                print(f"{LOG_PREFIXES['OBS']} ⚠️ No active recording to stop")
                return StopResult(stopped=False)

            response = self.client.stop_record()
            output_path = getattr(response, 'output_path', None)
            print(f"{LOG_PREFIXES['OBS']} ⏹️ Recording stopped")

            # Wait for recording to finalize
            time.sleep(1)
            return StopResult(stopped=True, output_path=Path(output_path) if output_path else None)

        except Exception as e:
            print(f"{LOG_PREFIXES['OBS']} ❌ Failed to stop recording: {e}")
            self._note_request_failure(e)
            return StopResult(stopped=False)


    # ---------------------------------------------------------------------
    # Recording Status and Information
    # ---------------------------------------------------------------------
    
    @_locked
    def get_recording_status(self) -> Optional[dict]:
        """Get current recording status.
        
        Returns:
            Dictionary with recording status information, or None on error
        """
        if not self._ensure_connection():
            return None
        
        try:
            response = self.client.get_record_status()
            status = {}

            attributes = ['output_active', 'output_paused', 'output_timecode',
                         'output_duration', 'output_bytes']
            
            for attr in attributes:
                if hasattr(response, attr):
                    status[attr] = getattr(response, attr)
            
            # Convert to more intuitive names
            status['is_recording'] = status.get('output_active', False)
            status['is_paused'] = status.get('output_paused', False)
            status['duration'] = status.get('output_duration', 0)
            status['bytes'] = status.get('output_bytes', 0)
            
            return status
            
        except Exception as e:
            print(f"[OBS] ⚠️ Failed to get recording status: {e}")
            self._note_request_failure(e)
            return None
    
    @_locked
    def get_recording_settings(self) -> Optional[dict]:
        """Get recording settings including output directory.
        
        Returns:
            Dictionary with recording settings, or None on error
        """
        if not self._ensure_connection():
            if self._cached_record_directory:
                return {'record_directory': self._cached_record_directory}
            return None
        
        try:
            settings = {}

            response = self.client.get_record_directory()
            if hasattr(response, 'record_directory'):
                settings['record_directory'] = response.record_directory
                self._cached_record_directory = response.record_directory

            return settings
            
        except Exception as e:
            print(f"[OBS] ⚠️ Failed to get recording settings: {e}")
            self._note_request_failure(e)
            if self._cached_record_directory:
                return {'record_directory': self._cached_record_directory}
            return None
    
    @_locked
    def get_health_info(self) -> Optional[dict]:
        """Read what obs_health needs: output profile parameters, video
        settings and the capture inputs of the program scene.

        Returns None when OBS is unreachable or a request fails.
        """
        if not self._ensure_connection():
            return None
        try:
            video = self.client.get_video_settings()
            scene = self.client.get_current_program_scene().current_program_scene_name
            return {
                'profile': {f'{category}.{name}': self._profile_parameter(category, name)
                            for category, name in _HEALTH_PROFILE_PARAMETERS},
                'output_width': video.output_width,
                'output_height': video.output_height,
                'fps': video.fps_numerator / video.fps_denominator if video.fps_denominator else 0,
                'capture_inputs': self._scene_inputs(scene, is_group=False, visited=set()),
            }
        except Exception as e:
            print(f"{LOG_PREFIXES['OBS']} ⚠️ Failed to read OBS settings: {e}")
            self._note_request_failure(e)
            return None

    # ---------------------------------------------------------------------
    # Helper Methods
    # ---------------------------------------------------------------------

    def _profile_parameter(self, category: str, name: str) -> str:
        """A profile parameter, or its default when the profile doesn't set it."""
        try:
            response = self.client.get_profile_parameter(category, name)
        except OBSSDKRequestError:
            return ''  # not a parameter this OBS version knows
        return response.parameter_value or response.default_parameter_value or ''

    def _scene_inputs(self, name: str, is_group: bool, visited: set) -> List[dict]:
        """Enabled inputs of a scene, including nested scenes and groups.

        *visited* stops a scene nested in itself (or twice) being read again.
        """
        if name in visited:
            return []
        visited.add(name)
        fetch = self.client.get_group_scene_item_list if is_group else self.client.get_scene_item_list
        inputs = []
        for item in fetch(name).scene_items:
            if not item.get('sceneItemEnabled', True):
                continue
            source = item.get('sourceName', '')
            if item.get('isGroup'):
                inputs += self._scene_inputs(source, is_group=True, visited=visited)
            elif item.get('sourceType') == 'OBS_SOURCE_TYPE_SCENE':
                inputs += self._scene_inputs(source, is_group=False, visited=visited)
            elif item.get('inputKind'):
                inputs.append({'name': source, 'kind': item['inputKind']})
        return inputs

    def _note_request_failure(self, error: Exception):
        """Drop the connection unless OBS itself rejected the request.

        A request error means the socket works; anything else (closed socket,
        timeout after an OBS restart) leaves a dead client that would otherwise
        keep reporting connected, so neither _ensure_connection nor the
        periodic reconnect would ever replace it.
        """
        if not isinstance(error, OBSSDKRequestError):
            self._is_connected = False

    def _ensure_connection(self) -> bool:
        """Ensure client is connected to OBS.

        Returns:
            True if connected, False otherwise
        """
        if self.is_connected:
            return True

        print("[OBS] 🔌 Not connected to OBS, attempting to reconnect...")
        return self.connect()

    # ---------------------------------------------------------------------
    # Context Manager Support
    # ---------------------------------------------------------------------
    
    def __enter__(self):
        """Context manager entry."""
        self.connect()
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit."""
        self.disconnect()
    
    # ---------------------------------------------------------------------
    # String Representation
    # ---------------------------------------------------------------------
    
    def __str__(self) -> str:
        """String representation of OBS client."""
        status = "Connected" if self.is_connected else "Disconnected"
        return f"OBSClient(host={self.host}:{self.port}, status={status})"