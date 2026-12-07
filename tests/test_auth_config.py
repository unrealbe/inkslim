"""Tests for fail-closed Basic Auth environment configuration."""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402


@pytest.mark.parametrize(
    ("username", "password"),
    [
        ("me", ""),
        ("", "secret"),
    ],
)
def test_basic_auth_rejects_partial_configuration(username, password):
    with pytest.raises(RuntimeError, match="must either both be set or both be empty"):
        app.validate_auth_config(username, password)


@pytest.mark.parametrize(
    ("username", "password"),
    [
        ("", ""),
        ("me", "secret"),
    ],
)
def test_basic_auth_accepts_complete_configuration(username, password):
    assert app.validate_auth_config(username, password) is None
