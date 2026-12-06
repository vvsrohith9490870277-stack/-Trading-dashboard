"""Tests for F-01: the Render image must contain server/.

The adaptive daily step hashes the harness module named by
``adaptive_policy.json`` ``harness_dashboard_read_module``
(``../../server/automation-read.mjs``, resolved from
``/app/automation/paper-trading``). ``deploy/render/Dockerfile`` used to
copy only ``automation/`` and ``live/``, so the daily step died on Render
with ``harness_file_missing`` and the shadow never ran (0 rows ever).
"""
import json
import posixpath
import re
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
DEPLOY = ROOT / 'deploy' / 'render'
DOCKERFILE = DEPLOY / 'Dockerfile'
POLICY = HERE.parent / 'adaptive_policy.json'

# The policy path is resolved from the paper-trading dir inside the
# image, exactly as the adaptive code resolves it at runtime.
IMAGE_PAPER_TRADING = '/app/automation/paper-trading'

COPY_RE = re.compile(r'^COPY\s+(.+?)\s+(\S+)\s*$')
WORKDIR_RE = re.compile(r'^WORKDIR\s+(\S+)\s*$')


def copied_image_dirs(dockerfile_text):
    """Return the set of absolute image dirs a Dockerfile COPY creates.

    Only directory COPYs (source ends with '/') are tracked; file COPYs
    (requirements.txt, package.json) cannot contain the harness module.
    """
    workdir = '/'
    dirs = set()
    for raw in dockerfile_text.splitlines():
        line = raw.strip()
        m = WORKDIR_RE.match(line)
        if m:
            workdir = m.group(1)
            continue
        m = COPY_RE.match(line)
        if not m:
            continue
        srcs, dest = m.group(1).split(), m.group(2)
        is_dir_copy = any(s.endswith('/') for s in srcs)
        if not is_dir_copy:
            continue
        if not dest.startswith('/'):
            dest = posixpath.join(workdir, dest)
        dirs.add(posixpath.normpath(dest))
    return dirs


def harness_image_path(policy):
    """Resolve harness_dashboard_read_module to an absolute image path."""
    rel = policy['harness_dashboard_read_module']
    return posixpath.normpath(
        posixpath.join(IMAGE_PAPER_TRADING, rel))


class DockerfileServerTests(unittest.TestCase):
    def test_dockerfile_copies_server(self):
        # F-01: without this line the image has no /app/server/ and the
        # adaptive daily step dies with harness_file_missing.
        text = DOCKERFILE.read_text()
        self.assertIn('COPY server/', text)

    def test_harness_module_is_inside_a_copied_directory(self):
        policy = json.loads(POLICY.read_text())
        target = harness_image_path(policy)
        dirs = copied_image_dirs(DOCKERFILE.read_text())
        self.assertTrue(
            any(target == d or target.startswith(d + '/') for d in dirs),
            'harness module %s is not inside any directory the '
            'Dockerfile copies: %s' % (target, sorted(dirs)))

    def test_harness_module_source_exists_in_repo(self):
        # The COPY is only meaningful if the source file exists.
        policy = json.loads(POLICY.read_text())
        rel = policy['harness_dashboard_read_module']
        source = (HERE.parent / rel).resolve()
        self.assertTrue(
            source.is_file(),
            'harness module source missing from repo: %s' % source)

    def test_dockerignore_does_not_exclude_server(self):
        # A .dockerignore pattern matching server/ would silently undo
        # the COPY. Only a pattern that names server/ (or a glob that
        # matches it) counts; generic patterns do not match it.
        text = (ROOT / '.dockerignore').read_text()
        for line in text.splitlines():
            pat = line.strip()
            if not pat or pat.startswith('#'):
                continue
            self.assertFalse(
                pat in ('server', 'server/', '/server', '/server/'),
                '.dockerignore excludes server/: %r' % pat)


if __name__ == '__main__':
    unittest.main()
