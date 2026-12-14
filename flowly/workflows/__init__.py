"""Workflows: saved flows of steps that the profile host runs, records and resumes.

The feature is off unless ``workflows.enabled`` is true in the host's config.
"""

from __future__ import annotations

from typing import Any

__all__ = ["enabled"]


def enabled(config: Any) -> bool:
    """Whether workflows are on in ``config``; ``False`` on any error or odd value."""
    try:
        return config.workflows.enabled is True
    except Exception:
        return False
