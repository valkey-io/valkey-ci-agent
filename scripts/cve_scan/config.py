"""Settings loader for the CVE scan workflow.

What is scanned is fixed here: valkey-container is the only target. How it is
scanned is driven by CVE_SCAN_* env vars with defaults (repo house style; no
config file). Invalid values raise immediately: an env typo must not silently
scan nothing.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from scripts.cve_scan.models import Severity

# The list of published images, the Docker Hub repository their tags belong
# to, and whether the ``unstable`` images are scanned too.
VERSIONS_URL = (
    "https://raw.githubusercontent.com/valkey-io/valkey-container"
    "/mainline/versions.json"
)
REPOSITORY = "valkey/valkey"
INCLUDE_UNSTABLE = False
_DEFAULT_SEVERITY_THRESHOLD = "HIGH"

# Verified published platforms for valkey images (via buildx imagetools inspect).
# linux/386 is NOT published; linux/ppc64le IS.
DEFAULT_PLATFORMS: list[str] = [
    "linux/amd64",
    "linux/arm64",
    "linux/arm/v7",
    "linux/ppc64le",
]

_DEFAULT_PLATFORMS_STR = ",".join(DEFAULT_PLATFORMS)


class CveScanConfigError(Exception):
    """Raised when CVE scan settings are missing or invalid."""


@dataclass(frozen=True)
class CveScanSettings:
    """Typed, immutable settings for the CVE scan workflow."""

    versions_url: str
    repository: str
    include_unstable: bool
    severity_threshold: Severity
    images: list[str] = field(default_factory=list)
    platforms: list[str] = field(default_factory=list)


def load_settings() -> CveScanSettings:
    """Build CveScanSettings from CVE_SCAN_* env vars with defaults.

    Raises CveScanConfigError on invalid values.
    """
    severity_raw = os.environ.get(
        "CVE_SCAN_SEVERITY_THRESHOLD", _DEFAULT_SEVERITY_THRESHOLD
    ).strip()
    try:
        severity_threshold = Severity.from_str(severity_raw)
    except ValueError as exc:
        raise CveScanConfigError(
            f"Invalid CVE_SCAN_SEVERITY_THRESHOLD: {exc}"
        ) from exc

    images_raw = os.environ.get("CVE_SCAN_IMAGES", "")
    images = [img.strip() for img in images_raw.split(",") if img.strip()]

    platforms_raw = os.environ.get("CVE_SCAN_PLATFORMS", _DEFAULT_PLATFORMS_STR)
    platforms = [p.strip() for p in platforms_raw.split(",") if p.strip()]
    if not platforms:
        raise CveScanConfigError(
            "CVE_SCAN_PLATFORMS must contain at least one non-empty platform"
        )

    return CveScanSettings(
        versions_url=VERSIONS_URL,
        repository=REPOSITORY,
        include_unstable=INCLUDE_UNSTABLE,
        severity_threshold=severity_threshold,
        images=images,
        platforms=platforms,
    )
