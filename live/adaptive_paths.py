"""Portable path resolution for the adaptive sidecar (Task 1).

Track A root: env TRACK_A_ROOT first, then adaptive_live_config.json track_a_root.
When the configured root does not exist as a directory (the Render case:
the config points at /workspace/paper-trading, a path that only exists on
the box, and Render sets no TRACK_A_ROOT), fall back to the repo-layout
root derived from this file's own location (<repo>/automation/paper-trading,
which the Render image preserves as /app/automation/paper-trading), when
that directory exists with a config.json. A configured path that exists
keeps winning, so box behaviour is unchanged; a fully missing root still
raises naming the configured path.
Report dir: env ADAPTIVE_REPORT_DIR, default '/workspace/reports/adaptive' (box behaviour unchanged).
Nothing here touches the network, Turso, or any Track A file; the namespace is only read
lazily, so importing a module that uses these helpers never crashes when the root is absent.
"""
import json, os
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_REPORT_DIR = '/workspace/reports/adaptive'
DEFAULT_TRACK_A_ROOT = '/workspace/paper-trading'


def report_dir():
    return Path(os.environ.get('ADAPTIVE_REPORT_DIR') or DEFAULT_REPORT_DIR)


def _repo_track_a_root():
    """Track A root derived from this file's location in the repo layout:
    <repo>/live/adaptive_paths.py -> <repo>/automation/paper-trading.
    Returns None unless that directory exists with a config.json."""
    root = HERE.parent / 'automation' / 'paper-trading'
    if root.is_dir() and (root / 'config.json').is_file():
        return root
    return None


def track_a_root(cfg=None):
    if os.environ.get('TRACK_A_ROOT'):
        return Path(os.environ['TRACK_A_ROOT'])
    if cfg is not None:
        configured = cfg.get('track_a_root')
        if configured:
            configured = Path(configured)
            if configured.is_dir():
                return configured
            # Configured root missing (Render: the box path is absent
            # and no TRACK_A_ROOT is set) -- use the installed
            # repo-layout root when it exists.
            repo = _repo_track_a_root()
            if repo is not None:
                return repo
            return configured
    repo = _repo_track_a_root()
    if repo is not None:
        return repo
    return Path(DEFAULT_TRACK_A_ROOT)


def track_a_namespace(root=None, cfg=None):
    """Read <track_a_root>/config.json namespace, lazily. Raises a clear
    RuntimeError('track_a_root_not_found:<path>') when the root or its config is missing."""
    root = Path(root) if root is not None else track_a_root(cfg)
    cfg_path = root / 'config.json'
    if not root.is_dir() or not cfg_path.is_file():
        raise RuntimeError(f'track_a_root_not_found:{root}')
    try:
        return json.loads(cfg_path.read_text())['namespace']
    except (KeyError, ValueError, OSError) as e:
        raise RuntimeError(f'track_a_root_not_found:{root}') from e
