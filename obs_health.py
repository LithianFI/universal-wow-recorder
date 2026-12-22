"""
OBS settings check: flags settings that make recording cost the game more
than it needs to. Pure rules over what OBSClient.get_health_info() read.
"""

import os
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import List, Optional

SEVERITY_WARN = 'warn'
SEVERITY_INFO = 'info'

# Encoder ids as OBS stores them: Simple-mode names and Advanced-mode ids.
_SOFTWARE_ENCODERS = frozenset({
    'x264', 'x264_lowcpu', 'obs_x264', 'obs_x265', 'ffmpeg_openh264',
    'svt_av1', 'aom_av1', 'ffmpeg_svt_av1', 'ffmpeg_aom_av1',
})
_HARDWARE_ENCODER_MARKERS = ('nvenc', 'qsv', 'amf', 'amd', 'vaapi', 'videotoolbox', 'apple', 'vulkan')

# Input kinds by how they capture. Game captures hook the game's frames;
# the others copy the whole screen or a window through the compositor.
_GAME_CAPTURE_KINDS = frozenset({'game_capture', 'vkcapture-source'})
_SCREEN_CAPTURE_KINDS = frozenset({
    'monitor_capture', 'xshm_input', 'pipewire-screen-capture-source',
    'pipewire-desktop-capture-source', 'screen_capture', 'display_capture',
})
_WINDOW_CAPTURE_KINDS = frozenset({
    'window_capture', 'xcomposite_input', 'pipewire-window-capture-source',
})

_MAX_COMFORTABLE_HEIGHT = 1440
_MAX_COMFORTABLE_FPS = 60

_LOCAL_HOSTS = frozenset({'localhost', '127.0.0.1', '::1'})


@dataclass(frozen=True)
class Finding:
    severity: str   # SEVERITY_WARN or SEVERITY_INFO
    title: str
    detail: str


def _profile(info: dict, key: str) -> str:
    return str((info.get('profile') or {}).get(key) or '')


def recording_encoder(info: dict) -> str:
    """Encoder id OBS records with; '' when it can't be told (custom FFmpeg
    output, Simple-mode Lossless)."""
    if _profile(info, 'Output.Mode') == 'Advanced':
        if _profile(info, 'AdvOut.RecType') == 'FFmpeg':
            return ''
        encoder = _profile(info, 'AdvOut.RecEncoder')
        # 'none' = "(Use stream encoder)"
        return _profile(info, 'AdvOut.Encoder') if encoder in ('', 'none') else encoder
    quality = _profile(info, 'SimpleOutput.RecQuality')
    if quality == 'Lossless':
        return ''
    if quality == 'Stream':
        return _profile(info, 'SimpleOutput.StreamEncoder')
    return _profile(info, 'SimpleOutput.RecEncoder')


def encoder_kind(encoder: str) -> str:
    """'software', 'hardware' or 'unknown'."""
    if not encoder:
        return 'unknown'
    if encoder in _SOFTWARE_ENCODERS:
        return 'software'
    if any(marker in encoder.lower() for marker in _HARDWARE_ENCODER_MARKERS):
        return 'hardware'
    return 'unknown'


def _encoder_findings(info: dict) -> List[Finding]:
    if _profile(info, 'Output.Mode') != 'Advanced' and _profile(info, 'SimpleOutput.RecQuality') == 'Lossless':
        return [Finding(SEVERITY_WARN, 'Recording quality is Lossless',
                        'Lossless output is CPU-encoded and writes several GB per minute. '
                        'Pick "High Quality" with a hardware encoder in Settings → Output.')]
    encoder = recording_encoder(info)
    if encoder_kind(encoder) == 'software':
        return [Finding(SEVERITY_WARN, f'Software encoder ({encoder})',
                        'The CPU encodes every frame, taking CPU time from the game. '
                        'Choose a hardware encoder (NVENC, AMF, QuickSync or VAAPI) in Settings → Output.')]
    return []


def _video_findings(info: dict) -> List[Finding]:
    findings = []
    width, height = info.get('output_width') or 0, info.get('output_height') or 0
    fps = round(info.get('fps') or 0, 2)
    if height > _MAX_COMFORTABLE_HEIGHT:
        findings.append(Finding(SEVERITY_INFO, f'Recording at {width}x{height}',
                                'Above 1440p costs noticeably more to encode and store. 1080p or 1440p '
                                'is plenty for reviewing pulls (Settings → Video → Output Resolution).'))
    if fps > _MAX_COMFORTABLE_FPS:
        findings.append(Finding(SEVERITY_INFO, f'Recording at {fps:g} fps',
                                'Above 60 fps doubles the encoding work for little gain when reviewing. '
                                '30 or 60 fps is enough (Settings → Video → FPS).'))
    return findings


def _capture_findings(info: dict) -> List[Finding]:
    kinds = {i.get('kind') for i in info.get('capture_inputs') or []}
    if kinds & _GAME_CAPTURE_KINDS:
        return []
    if kinds & _SCREEN_CAPTURE_KINDS:
        what = 'screen'
    elif kinds & _WINDOW_CAPTURE_KINDS:
        what = 'window'
    else:
        return []
    return [Finding(SEVERITY_INFO, f'Scene uses {what} capture',
                    f'{what.capitalize()} capture copies frames through the desktop compositor, which costs more '
                    'than hooking the game. On Windows use Game Capture; on Linux the obs-vkcapture plugin '
                    'captures WoW running under DXVK.')]


def _disk_findings(same_disk: Optional[bool]) -> List[Finding]:
    if not same_disk:
        return []
    return [Finding(SEVERITY_INFO, 'Recordings go to the same drive as WoW',
                    'On a hard drive, writing video while the game loads can cause stutter. '
                    'On an SSD this rarely matters; otherwise point OBS at another drive.')]


def evaluate(info: dict, same_disk: Optional[bool] = None) -> dict:
    """Findings (most severe first) and what was detected, for the UI."""
    findings = (_encoder_findings(info) + _video_findings(info)
                + _capture_findings(info) + _disk_findings(same_disk))
    findings.sort(key=lambda f: f.severity != SEVERITY_WARN)
    encoder = recording_encoder(info)
    return {
        'findings': [asdict(f) for f in findings],
        'detected': {
            'output_mode': _profile(info, 'Output.Mode') or 'Simple',
            'encoder': encoder,
            'encoder_kind': encoder_kind(encoder),
            'resolution': f"{info.get('output_width') or 0}x{info.get('output_height') or 0}",
            'fps': round(info.get('fps') or 0, 2),
            'capture_inputs': [i.get('kind') for i in info.get('capture_inputs') or []],
        },
    }


def is_local_host(host: str) -> bool:
    """Whether OBS runs on this machine, so its paths are ours to stat."""
    return (host or '').strip().lower() in _LOCAL_HOSTS


def same_disk(path_a: Optional[Path], path_b: Optional[Path]) -> Optional[bool]:
    """Whether two paths live on one filesystem; None if either can't be read.

    Separate filesystems on one physical disk read as different, so this only
    ever under-reports.
    """
    if not path_a or not path_b:
        return None
    try:
        return os.stat(path_a).st_dev == os.stat(path_b).st_dev
    except OSError:
        return None
