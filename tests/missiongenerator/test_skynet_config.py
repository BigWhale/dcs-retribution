"""Runs the Lua test of the Skynet plugin's configuration, where lua is installed."""

from __future__ import annotations

import shutil
import subprocess

import pytest


@pytest.mark.skipif(shutil.which("lua") is None, reason="lua is not installed")
def test_skynet_config() -> None:
    result = subprocess.run(
        ["lua", "tests/missiongenerator/skynet_config_test.lua"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
