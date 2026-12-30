"""Stable per-failure identity shared with the Test Failure Detector.

The detector files a ``[TEST-FAILURE]`` issue keyed by the
``(test_name, test_file)`` pair runtest prints as ``<name> in tests/<file>.tcl``
(:func:`scripts.test_failure_detector.issue_renderer.fingerprint_for`), under
:data:`scripts.test_failure_detector.issue_renderer.MARKER_NAMESPACE`.

The dashboard names a failure by a display string. An attributed one has the
``<name> in tests/<file>.tcl`` shape; this module splits it with the
detector's own :func:`scripts.common.valkey_ci.test_in_file` and hashes the
pair through the detector's own function, so a scorecard row and its issue
share an id by construction rather than by a copied formula.

Every other display name (a cause such as an exception or a valgrind report, or
a per-job ``unattributed failure`` row) gets a ci_health-local id under its own
namespace. It is stable for deep links and can never collide with a detector
id, but it is not one.
"""

from __future__ import annotations

import re
from typing import Optional, Tuple

from scripts.common.incidents import compute_fingerprint
from scripts.common.valkey_ci import test_in_file
from scripts.test_failure_detector.issue_renderer import MARKER_NAMESPACE, fingerprint_for
from scripts.test_failure_detector.parse_failures import UniqueFailure

# Namespace element for ids only the dashboard knows. The detector's ids use
# the bare pair, so this cannot collide with them.
LOCAL_KIND = "ci_health"

# A cause is stored as ``[<status>]: <data>``. Even when it ends in
# `` in tests/<file>.tcl`` (the shutdown leak check does), the detector files it
# as a job cause, not as a test, so it gets no [TEST-FAILURE] id.
_CAUSE_RE = re.compile(r"^\[[A-Za-z]+\]: ")


def split_display_name(display_name: str) -> Optional[Tuple[str, str]]:
    """Return ``(test_name, test_file)`` for an attributed display name, else None.

    The split is the detector's: it takes the trailing ``in tests/...tcl``
    and folds a test client's state (``pid:NNN``, ``port NNN``) into its
    stable name, so both sides land on the same pair.
    """
    return test_in_file(display_name.strip())


def fingerprint_for_test(test_name: str, test_file: str) -> str:
    """The detector's ``[TEST-FAILURE]`` fingerprint for a ``(test_name, test_file)`` pair."""
    return fingerprint_for(UniqueFailure(test_name=test_name, test_file=test_file))


def fingerprint_for_name(display_name: str) -> str:
    """A stable id for a dashboard display name.

    An attributed name gets the detector's ``[TEST-FAILURE]`` fingerprint;
    any other name gets a ci_health-local id (see the module docstring).
    """
    pair = None if _CAUSE_RE.match(display_name) else split_display_name(display_name)
    if pair is not None:
        return fingerprint_for_test(*pair)
    return compute_fingerprint(namespace=(MARKER_NAMESPACE, LOCAL_KIND, display_name.strip()), shapes=())
