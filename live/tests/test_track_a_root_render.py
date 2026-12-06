"""Tests for the adaptive_eod TRACK_A_ROOT failure on Render (4 Dec 2026).

On Render the adaptive_eod child died at startup with
``track_a_root_not_found:/workspace/paper-trading``: the config
``live/adaptive_live_config.json`` points track_a_root at a path that only
exists on Grok's box, Render sets no TRACK_A_ROOT env var, and the
Dockerfile image has no /workspace at all. The installed Track A root on
Render is ``/app/automation/paper-trading`` -- the repo layout preserved
by the image (``live/`` next to ``automation/paper-trading/``).

The fix: when the configured Track A root does not exist as a directory,
``adaptive_paths.track_a_root`` falls back to the repo-layout root derived
from this file's own location (``<live-parent>/automation/paper-trading``)
when that directory exists with a config.json. The box is unchanged: its
configured path exists, so it keeps winning; env TRACK_A_ROOT still wins
over everything.

These tests are hermetic: they build a fake installed layout in a temp dir
and point the module at it, so they fail on main and pass with the fix on
any machine (including the box, where /workspace/paper-trading exists).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import adaptive_paths as apath  # noqa: E402

BOX_PATH = '/nonexistent-box-path-xyz'
NAMESPACE = 'paper_v2'


def _make_track_a(root):
    """A minimal Track A root: a directory with config.json."""
    root.mkdir(parents=True, exist_ok=True)
    (root / 'config.json').write_text(json.dumps({'namespace': NAMESPACE}))
    return root


class TrackARootRenderFallback(unittest.TestCase):
    """Configured box path missing -> repo-layout root (the Render case)."""

    def _layout(self, t):
        """Fake installed layout: <t>/live (module home) and
        <t>/automation/paper-trading (Track A root)."""
        live = Path(t) / 'live'
        live.mkdir()
        return live, _make_track_a(Path(t) / 'automation' / 'paper-trading')

    def _cfg(self, track_a_root=BOX_PATH):
        return {'track_a_root': track_a_root}

    def test_configured_box_path_missing_falls_back_to_repo_layout(self):
        with tempfile.TemporaryDirectory() as t:
            live, track_a = self._layout(t)
            with mock.patch.dict(os.environ, {}, clear=True), \
                    mock.patch.object(apath, 'HERE', live):
                self.assertEqual(apath.track_a_root(self._cfg()), track_a)

    def test_namespace_resolves_from_repo_layout(self):
        with tempfile.TemporaryDirectory() as t:
            live, _track_a = self._layout(t)
            with mock.patch.dict(os.environ, {}, clear=True), \
                    mock.patch.object(apath, 'HERE', live):
                self.assertEqual(
                    apath.track_a_namespace(cfg=self._cfg()), NAMESPACE)

    def test_render_layout_copy_resolves_namespace(self):
        """The module file itself, placed in a Render-like installed
        layout and imported from there, resolves the namespace -- the
        exact way Render launches it (no TRACK_A_ROOT, box path absent).
        Fails on main with track_a_root_not_found."""
        with tempfile.TemporaryDirectory() as t:
            live, _track_a = self._layout(t)
            shutil.copy2(HERE / 'adaptive_paths.py',
                         live / 'adaptive_paths.py')
            code = (
                "import sys, json; sys.path.insert(0, %r); "
                "import adaptive_paths as ap; "
                "print(ap.track_a_namespace(cfg={'track_a_root': %r}))"
                % (str(live), BOX_PATH))
            env = {'PATH': os.environ.get('PATH', '')}
            r = subprocess.run([sys.executable, '-c', code],
                               capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip(), NAMESPACE)


class TrackARootExistingBehaviourUnchanged(unittest.TestCase):
    """Guards: env override and an existing configured path keep winning,
    and a fully missing root still raises naming the configured path."""

    def test_env_override_still_wins(self):
        with tempfile.TemporaryDirectory() as t:
            custom = _make_track_a(Path(t) / 'custom')
            live = Path(t) / 'live'
            live.mkdir()
            _make_track_a(Path(t) / 'automation' / 'paper-trading')
            with mock.patch.dict(os.environ, {'TRACK_A_ROOT': str(custom)}), \
                    mock.patch.object(apath, 'HERE', live):
                self.assertEqual(
                    apath.track_a_root({'track_a_root': BOX_PATH}), custom)

    def test_existing_configured_path_still_wins(self):
        with tempfile.TemporaryDirectory() as t:
            configured = _make_track_a(Path(t) / 'box' / 'track-a')
            live = Path(t) / 'live'
            live.mkdir()
            _make_track_a(Path(t) / 'automation' / 'paper-trading')
            with mock.patch.dict(os.environ, {}, clear=True), \
                    mock.patch.object(apath, 'HERE', live):
                self.assertEqual(
                    apath.track_a_root({'track_a_root': str(configured)}),
                    configured)

    def test_missing_everywhere_still_raises_naming_configured_path(self):
        with tempfile.TemporaryDirectory() as t:
            live = Path(t) / 'live'
            live.mkdir()
            with mock.patch.dict(os.environ, {}, clear=True), \
                    mock.patch.object(apath, 'HERE', live):
                with self.assertRaises(RuntimeError) as cm:
                    apath.track_a_namespace(cfg={'track_a_root': BOX_PATH})
                self.assertIn('track_a_root_not_found:%s' % BOX_PATH,
                              str(cm.exception))


if __name__ == '__main__':
    unittest.main()
