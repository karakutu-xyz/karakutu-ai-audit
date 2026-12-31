"""Offline checks for the Docker deployment files and the smoke suite's fake model."""
import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("filename", ["compose.yaml", "compose.search.yaml"])
def test_live_services_restart_unless_stopped(filename):
    import yaml

    services = yaml.safe_load((ROOT / filename).read_text())["services"]
    assert services
    for name, service in services.items():
        assert service.get("restart") == "unless-stopped", name


def test_api_stop_leaves_time_to_requeue_running_audits():
    # Docker kills after 10 seconds by default, and the server waits for open requests
    # without a limit; a killed API records its running automatic audits as failed.
    import yaml

    api = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]["karakutu-audit-api"]
    command = json.loads(re.search(
        r"^CMD (\[.*\])$", (ROOT / "backend/Dockerfile").read_text(), re.M).group(1))
    requests = int(command[command.index("--timeout-graceful-shutdown") + 1])
    grace = int(api["stop_grace_period"].removesuffix("s"))
    assert 0 < requests < 10 and grace >= requests + 20


def load_fake_model():
    spec = importlib.util.spec_from_file_location("fake_model", ROOT / "scripts/smoke/fake_model.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_published_ports_are_overridable_and_default_to_loopback():
    compose = (ROOT / "compose.yaml").read_text()
    search = (ROOT / "compose.search.yaml").read_text()
    assert '"${KARAKUTU_BIND_ADDRESS:-127.0.0.1}:${KARAKUTU_API_PORT:-2200}:2200"' in compose
    assert '"${KARAKUTU_BIND_ADDRESS:-127.0.0.1}:${KARAKUTU_WEB_PORT:-2201}:2201"' in compose
    assert '"127.0.0.1:${KARAKUTU_SEARCH_PORT:-2202}:8080"' in search


def test_api_container_sees_the_published_bind_address():
    # Without it the API cannot refuse a public bind that lacks API_AUTH_TOKEN.
    compose = (ROOT / "compose.yaml").read_text()
    assert re.search(r"^\s+KARAKUTU_BIND_ADDRESS: \$\{KARAKUTU_BIND_ADDRESS:-127\.0\.0\.1\}$", compose, re.M)


def test_search_startup_is_optional_for_api_in_compose_and_tilt():
    import yaml

    compose = yaml.safe_load((ROOT / 'compose.yaml').read_text())
    assert compose['include'] == ['compose.search.yaml']
    services = compose['services']
    search_services = yaml.safe_load((ROOT / 'compose.search.yaml').read_text())['services']
    assert 'karakutu-audit-search' in search_services
    api = services['karakutu-audit-api']
    assert api['depends_on']['karakutu-audit-search'] == {
        'condition': 'service_started', 'required': False,
    }
    assert search_services['karakutu-audit-search']['profiles'] == ['searxng']
    assert all('profiles' not in service for service in services.values())
    test = (ROOT / 'compose.test.yaml').read_text()
    assert 'depends_on: !reset {}' in test
    assert 'karakutu-audit-search' not in test
    tilt = (ROOT / 'Tiltfile.stack').read_text()
    assert "profiles=['searxng']" in tilt
    api_block = tilt.split("'karakutu-ai-audit-api',", 1)[1].split('local_resource(', 1)[0]
    assert 'resource_deps=' not in api_block


@pytest.mark.parametrize('configured,caller,enabled', [
    (None, None, False), ('disabled', None, False), ('brave', None, False),
    ('mojeek', None, False), ('staan', None, False), ('searxng', None, True),
    ('searxng', '', False), ('searxng', 'brave', False), ('brave', 'searxng', True),
])
@pytest.mark.parametrize('caller_profiles', ['', 'invented,another'])
def test_make_live_selects_search_profile(tmp_path, configured, caller, enabled,
                                        caller_profiles):
    import os
    import subprocess

    (tmp_path / 'scripts').symlink_to(ROOT / 'scripts', target_is_directory=True)
    (tmp_path / '.env').write_text(
        '' if configured is None else f"SEARCH_PROVIDER='{configured}'\n")
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    events = tmp_path / 'events'
    docker = bin_dir / 'docker'
    docker.write_text('''#!/usr/bin/env python3
import json
import os
import sys
with open(os.environ['COMPOSE_TEST_EVENTS'], 'a') as output:
    output.write(json.dumps({'args': sys.argv[1:],
                             'profiles': os.environ.get('COMPOSE_PROFILES')}) + '\\n')
''')
    docker.chmod(0o700)
    env = {k: v for k, v in os.environ.items()
           if k not in {'ARCHIVE_WALLET_PATH', 'SEARCH_PROVIDER', 'COMPOSE_PROFILES'}}
    env.update(PATH=str(bin_dir) + os.pathsep + env['PATH'],
               COMPOSE_TEST_EVENTS=str(events), COMPOSE_PROFILES=caller_profiles)
    if caller is not None:
        env['SEARCH_PROVIDER'] = caller
    result = subprocess.run(['make', '--no-print-directory', '-f', str(ROOT / 'Makefile'),
                             'live'], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    commands = [json.loads(line) for line in events.read_text().splitlines()]
    assert all(command['profiles'] == caller_profiles for command in commands)
    start = next(command['args'] for command in commands if 'up' in command['args'])
    assert ('--profile' in start) == enabled
    if enabled:
        selected = [start[index + 1] for index, arg in enumerate(start) if arg == '--profile']
        assert selected == [*filter(None, caller_profiles.split(',')), 'searxng']
        assert all(index < start.index('up') for index, arg in enumerate(start)
                   if arg == '--profile')
    test_down = next(command['args'] for command in commands if 'down' in command['args'])
    assert '--profile' not in test_down


def test_make_targets_take_their_own_project_names():
    makefile = (ROOT / "Makefile").read_text()
    assert "PROJECT ?= karakutu-ai-audit" in makefile
    assert "TEST_PROJECT ?= $(PROJECT)-test" in makefile
    assert "-p karakutu-ai-audit " not in makefile


def test_fake_model_answers_json_object_requests_from_the_prompt_schema():
    from audit.model import JSON_SCHEMA_INSTRUCTION
    from audit.workflow.relevance import RelevanceAnswer
    from audit.workflow.web_search import WebSearchResult

    fake = load_fake_model()
    assert fake.SCHEMA_MARKER in JSON_SCHEMA_INSTRUCTION
    for result_type in (RelevanceAnswer, WebSearchResult):
        system = "Fictional instructions." + JSON_SCHEMA_INSTRUCTION + json.dumps(
            result_type.model_json_schema(), sort_keys=True)
        reply = fake.answer([{"role": "system", "content": system}, {"role": "user", "content": "x"}])
        result_type.model_validate_json(reply)


def test_fake_model_fills_unknown_schemas_with_valid_minimal_values():
    from pydantic import BaseModel

    class Invented(BaseModel):
        name: str
        score: float
        flags: list[str]
        nested: dict[str, int] | None = None

    fake = load_fake_model()
    system = "x" + fake.SCHEMA_MARKER + json.dumps(Invented.model_json_schema())
    Invented.model_validate_json(fake.answer([{"role": "system", "content": system}]))


def test_every_long_running_service_has_a_healthcheck():
    import yaml

    for name in ("compose.yaml", "compose.search.yaml"):
        services = yaml.safe_load((ROOT / name).read_text())["services"]
        for service, spec in services.items():
            assert "healthcheck" in spec, f"{name}:{service} has no healthcheck"


def test_backup_never_archives_the_reserved_restore_directory():
    # volume_restore.py refuses archives holding it, so a leftover copy must not poison backups.
    spec = importlib.util.spec_from_file_location("volume_restore", ROOT / "scripts/volume_restore.py")
    volume_restore = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(volume_restore)
    makefile = (ROOT / "Makefile").read_text()
    assert f"--exclude=./{volume_restore.ASIDE} -C /data ." in makefile


def test_postgres_is_optional_and_loopback_only():
    import yaml

    text = (ROOT / "compose.postgres.yaml").read_text()
    service = yaml.safe_load(text)["services"]["db"]
    assert service["image"] == "postgres:17-alpine"
    assert service["ports"] == ["127.0.0.1:5432:5432"]
    assert "POSTGRES_PASSWORD:?" in service["environment"]["POSTGRES_PASSWORD"]
    assert "healthcheck" in service and service["volumes"]
    makefile = (ROOT / "Makefile").read_text()
    assert "LIVE_FILES ?= -f compose.yaml" in makefile
    assert "$(MAKE) test-postgres" in makefile
    assert "backup: storage-sqlite" in makefile
    assert "restore: storage-sqlite" in makefile


def test_postgres_runner_cleans_up_without_printing_passwords(tmp_path):
    import os
    import subprocess

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    events = tmp_path / "events"
    fake = '''#!/usr/bin/env python3
import os
from pathlib import Path
import re
import subprocess
import sys
name = Path(sys.argv[0]).name
args = sys.argv[1:]
if name == "docker":
    with open(os.environ["POSTGRES_TEST_EVENTS"], "a") as output:
        output.write(" ".join(args) + "\\n")
    if args[0] == "run":
        assert re.fullmatch("[a-f0-9]{32}", os.environ["POSTGRES_PASSWORD"])
        if os.environ["POSTGRES_TEST_FAIL"] == "run":
            sys.exit(1)
        print("invented-container-id")
else:
    # Every marked test in the whole folder: never a list of files that can go stale.
    assert args == ["run", "pytest", "-q", "-m", "postgres", "backend/tests"]
    from urllib.parse import urlsplit
    url = urlsplit(os.environ["TEST_POSTGRES_URL"])
    assert re.fullmatch("[a-f0-9]{32}", url.password)
    assert url.hostname == "127.0.0.1" and url.port == 25432
    sys.exit(1 if os.environ["POSTGRES_TEST_FAIL"] == "pytest" else 0)
'''
    for name in ("docker", "uv"):
        path = bin_dir / name
        path.write_text(fake)
        path.chmod(0o700)
    # Avoid even reserving a port; the fake Docker command never opens a socket.
    python = bin_dir / "python3"
    python.write_text("#!/bin/sh\nif [ \"$1\" = - ]; then cat >/dev/null; "
                      "echo 25432; else exec \"$POSTGRES_TEST_PYTHON\" \"$@\"; fi\n")
    python.chmod(0o700)
    import sys
    for failure in ("none", "pytest", "run"):
        events.write_text("")
        env = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
               "POSTGRES_TEST_EVENTS": str(events), "POSTGRES_TEST_FAIL": failure,
               "POSTGRES_TEST_PYTHON": sys.executable}
        result = subprocess.run(["bash", str(ROOT / "scripts/test_postgres.sh")],
                                env=env, capture_output=True, text=True)
        assert result.returncode == (0 if failure == "none" else 1)
        commands = events.read_text().splitlines()
        assert commands[0].startswith("run --rm -d")
        assert "-e POSTGRES_PASSWORD " in commands[0]
        assert "127.0.0.1:25432:5432" in commands[0]
        if failure == "run":
            assert len(commands) == 1
        else:
            assert commands[-1] == "rm -f invented-container-id"
        assert result.stdout == result.stderr == ""


def test_volume_guard_refuses_postgres_before_any_database_access():
    import os
    import subprocess
    import sys

    makefile = (ROOT / "Makefile").read_text()
    guard = re.search(r"^\t  '(import os,sys;[^\n]+)'$", makefile, re.M).group(1)
    url = "postgresql+psycopg://audit:fictional-private-password@db.example.invalid/audit"
    env = {**os.environ, "DATABASE_URL": url,
           "PYTHONPATH": str(ROOT / "backend")}
    refused = subprocess.run([sys.executable, "-c", guard], env=env,
                             capture_output=True, text=True)
    assert refused.returncode == 1
    assert refused.stderr.strip() == (
        "backup/restore supports SQLite only; use PostgreSQL provider backups")
    assert "fictional-private-password" not in refused.stdout + refused.stderr
    env["DATABASE_URL"] = ""
    allowed = subprocess.run([sys.executable, "-c", guard], env=env,
                             capture_output=True, text=True)
    assert allowed.returncode == 0 and not allowed.stdout + allowed.stderr


def test_wallet_override_only_supplies_the_api_secret():
    import yaml

    base = yaml.safe_load((ROOT / 'compose.yaml').read_text())
    assert base['services']['karakutu-audit-api']['environment']['ARCHIVE_WALLET_PATH'] == ''
    text = (ROOT / 'compose.wallet.yaml').read_text()
    override = yaml.safe_load(text)
    assert override['secrets'] == {'archive_wallet': {'file': '${ARCHIVE_WALLET_PATH}'}}
    assert override['services'] == {'karakutu-audit-api': {
        'secrets': ['archive_wallet'],
        'environment': {'ARCHIVE_WALLET_PATH': '/run/secrets/archive_wallet'}}}
    assert 'compose.wallet.yaml' in (ROOT / 'backend/Dockerfile').read_text()
    assert 'compose.yaml compose.wallet.yaml' in (ROOT / 'scripts/docker_smoke.sh').read_text()


def test_make_wallet_selection_and_preflight_are_value_free(tmp_path):
    import os
    import subprocess

    # Only these temporary files and a fake Docker executable are touched.
    (tmp_path / 'scripts').symlink_to(ROOT / 'scripts', target_is_directory=True)
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    events = tmp_path / 'events'
    docker = bin_dir / 'docker'
    docker.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$COMPOSE_TEST_EVENTS"\n')
    docker.chmod(0o700)
    wallet = tmp_path / 'fabricated wallet.json'
    wallet.write_text('{}')
    backup = tmp_path / 'fabricated-backup.tar.gz'
    backup.write_text('fabricated; fake Docker never opens this')
    env = {k: v for k, v in os.environ.items() if k != 'ARCHIVE_WALLET_PATH'}
    env.update(PATH=str(bin_dir) + os.pathsep + env['PATH'], COMPOSE_TEST_EVENTS=str(events))

    def run(target, value, *, caller=None):
        events.write_text('')
        (tmp_path / '.env').write_text(f"ARCHIVE_WALLET_PATH='{value}'\n")
        effective = dict(env)
        if caller is not None:
            effective['ARCHIVE_WALLET_PATH'] = caller
        result = subprocess.run([
            'make', '--no-print-directory', '-f', str(ROOT / 'Makefile'), target,
            f'BACKUP_FILE={backup}', f'BACKUP_DIR={tmp_path}',
        ], cwd=tmp_path, env=effective, capture_output=True, text=True)
        assert str(wallet) not in result.stdout + result.stderr
        return result, events.read_text().splitlines()

    for target in ('live', 'restore', 'backup'):
        for configured in ('', str(wallet)):
            result, commands = run(target, configured)
            assert result.returncode == 0, result.stderr
            starts = [command for command in commands if ' up ' in command]
            assert starts
            assert all((' -f compose.wallet.yaml ' in command) == bool(configured)
                       for command in starts)
            assert all('compose.wallet.yaml' not in command for command in commands
                       if '-p karakutu-ai-audit-test ' in command)
    # An explicitly empty caller variable overrides .env, as with Compose.
    result, commands = run('live', str(wallet), caller='')
    assert result.returncode == 0
    assert all('compose.wallet.yaml' not in command for command in commands)
    # Caller configuration takes precedence over an empty .env.
    result, commands = run('live', '', caller=str(wallet))
    assert result.returncode == 0
    assert any('compose.wallet.yaml' in command for command in commands)
    for target in ('live', 'restore', 'backup'):
        result, commands = run(target, str(tmp_path / 'absent'))
        assert result.returncode != 0 and not commands
        assert 'ARCHIVE_WALLET_PATH must name an existing file' in result.stderr
        assert str(tmp_path / 'absent') not in result.stdout + result.stderr


def test_api_runs_the_same_search_provider_the_compose_wrapper_follows():
    # scripts/compose_live.py picks the searxng profile from the caller environment, then
    # .env; Compose interpolation has the same precedence, while env_file alone does not.
    compose = (ROOT / "compose.yaml").read_text()
    assert re.search(r"^\s+SEARCH_PROVIDER: \$\{SEARCH_PROVIDER:-disabled\}$", compose, re.M)


def test_teardown_and_mode_switch_include_the_optional_search_profile():
    # Compose leaves services of inactive profiles running; without the profile a SearXNG
    # started by `make live` would survive `make down`, `make test` or a provider switch.
    result = subprocess.run(['make', '-n', '--no-print-directory', '-f', str(ROOT / 'Makefile'),
                             'down', 'test'], capture_output=True, text=True, check=True,
                            cwd=ROOT)
    downs = [line for line in result.stdout.splitlines()
             if line.endswith(' down') and '-test' not in line]
    assert downs and all('--profile searxng' in line for line in downs)
    makefile = (ROOT / 'Makefile').read_text()
    live = makefile.split('\nlive:\n', 1)[1].split('\n\n', 1)[0]
    assert '$(LIVE_ALL) rm --stop --force karakutu-audit-search' in live
    assert live.index('rm --stop --force') < live.index('$(LIVE_START) up')
