"""Verify the nginx refresh through the actual deploy script with stubbed commands."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "conditional_reload.sh"
pytestmark = pytest.mark.skipif(
    os.name == "nt" or not shutil.which("bash"), reason="Linux host deployment script",
)


def deploy(tmp_path, *, change, services="api\nnginx", config_check_status=0, migrate="1"):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "Dockerfile").write_text("FROM python:3.12-slim\n", encoding="utf-8")
    commands_path = tmp_path / "commands"
    commands_path.touch()
    stubs = {
        "git": 'printf "%s\n" "$FIXTURE_CHANGE"\n',
        "docker": (
            'printf "%s\n" "$*" >> "$FIXTURE_COMMANDS"\n'
            'case "$*" in\n'
            '  *"config --services") printf "%s\n" "$FIXTURE_SERVICES" ;;\n'
            '  *"exec -T nginx nginx -t") exit "$FIXTURE_NGINX_CHECK_STATUS" ;;\n'
            'esac\n'
        ),
    }
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "COGNITIVE_REPO_DIR": str(tmp_path),
        "COGNITIVE_MIGRATE": migrate,
        "FIXTURE_CHANGE": change,
        "FIXTURE_SERVICES": services,
        "FIXTURE_COMMANDS": str(commands_path),
        "FIXTURE_NGINX_CHECK_STATUS": str(config_check_status),
    }
    run = subprocess.run(
        ["bash", str(SCRIPT), "old", "new"], env=env, text=True, capture_output=True, timeout=20,
    )
    return run, commands_path.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("change", "up", "migrate"),
    [
        ("app/api/user.py", " up -d --build api", "1"),
        ("docker-compose.prod.yml", " up -d --build", "1"),
        ("app/api/user.py", " up -d --build api", "0"),
    ],
)
def test_refreshes_proxy_after_api_replacement(tmp_path, change, up, migrate):
    run, commands = deploy(tmp_path, change=change, migrate=migrate)
    assert run.returncode == 0, run.stderr
    expected = [up]
    if migrate == "1":
        expected.append(" exec -T api alembic upgrade head")
    expected.extend((" exec -T nginx nginx -t", " exec -T nginx nginx -s reload"))
    assert commands[0].endswith(" config --services")
    assert commands[1] == "pull python:3.12-slim"
    for command, suffix in zip(commands[2:], expected, strict=True):
        assert command.endswith(suffix)


def test_failed_nginx_validation_stops_release_without_signalling_nginx(tmp_path):
    run, commands = deploy(tmp_path, change="app/api/user.py", config_check_status=42)
    assert run.returncode == 42
    assert commands[-1].endswith(" exec -T nginx nginx -t")


@pytest.mark.parametrize(
    ("change", "services"), [("app/api/user.py", "api"), ("mcp_server/server.py", "api\nmcp\nnginx")],
)
def test_does_not_reload_nginx_unless_api_is_rebuilt_with_a_proxy(tmp_path, change, services):
    run, commands = deploy(tmp_path, change=change, services=services)
    assert run.returncode == 0, run.stderr
    assert not any("exec -T nginx" in command for command in commands)
