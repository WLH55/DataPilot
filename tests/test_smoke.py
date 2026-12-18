"""Offline baseline smoke tests for DataPilot CI."""

from __future__ import annotations

import sys

import pytest

import datapilot


def test_python_version_is_3_12_or_higher() -> None:
    """Verify the runtime matches the Python 3.12 baseline."""
    assert sys.version_info >= (3, 12)


def test_datapilot_package_is_importable() -> None:
    """Verify the src/datapilot package is installed and exposes version metadata."""
    assert datapilot.__version__ == "0.1.0"


@pytest.mark.eval
def test_eval_marker_is_registered() -> None:
    """Ensure the `eval` marker is registered and excluded in offline CI."""
    assert True


@pytest.mark.integration
def test_integration_marker_is_registered() -> None:
    """Ensure the `integration` marker is registered and excluded in offline CI."""
    assert True
