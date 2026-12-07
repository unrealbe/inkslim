"""Tests for fail-closed Basic Auth environment configuration."""

import os
import subprocess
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


@pytest.mark.parametrize(
    ("configured_name", "configured_value"),
    [
        ("BASIC_AUTH_USER", "me"),
        ("BASIC_AUTH_PASS", "secret"),
    ],
)
def test_app_import_rejects_partial_basic_auth_environment(
    configured_name, configured_value
):
    """The application must fail during startup if only one auth variable is set."""
    env = os.environ.copy()
    env.pop("BASIC_AUTH_USER", None)
    env.pop("BASIC_AUTH_PASS", None)
    env[configured_name] = configured_value

    result = subprocess.run(
        [sys.executable, "-c", "import app"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode != 0
    assert (
        "BASIC_AUTH_USER and BASIC_AUTH_PASS must either both be set or both be empty"
        in result.stderr
    )
