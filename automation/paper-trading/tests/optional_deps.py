"""Skip guard for tests that need a requirements.txt dependency (B19).

A test interpreter without e.g. pyotp/PyYAML/cryptography installed
must report those tests as SKIPPED with the install step, not as
failures/errors that look like code regressions. Install step (from
automation/paper-trading/):

    python -m pip install -r requirements.txt

Usage: @requires('pyotp') on a test method or class. The check is
find_spec only -- the dependency is never imported by the guard, so a
broken-but-present install still fails loudly in the test itself.
"""
import importlib.util
import unittest

# Import name -> distribution name in requirements.txt, for the reason.
_DIST_NAMES = {'yaml': 'PyYAML'}


def missing_reason(*modules):
    """Skip reason naming every missing module, or None if all present."""
    missing = []
    for module in modules:
        try:
            present = importlib.util.find_spec(module) is not None
        except (ImportError, ValueError):
            present = False
        if not present:
            missing.append(module)
    if not missing:
        return None
    names = ', '.join(
        '%s (%s)' % (_DIST_NAMES[m], m) if m in _DIST_NAMES else m
        for m in missing)
    return ('%s not installed -- install requirements.txt: '
            'python -m pip install -r requirements.txt '
            '(from automation/paper-trading/)' % names)


def requires(*modules):
    """unittest.skipUnless decorator for requirements.txt dependencies."""
    reason = missing_reason(*modules)
    return unittest.skipUnless(reason is None, reason or '')
