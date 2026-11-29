from __future__ import annotations

import re
import time
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar

import pytest

from tests.helpers import DockerRuntime, docker_available, run_command

IMAGE_TAG = "simplelogin-aio:pytest"
pytestmark = pytest.mark.integration


@pytest.fixture(scope="session")
def runtime() -> DockerRuntime:
    if not docker_available():
        pytest.skip("Docker is unavailable; integration tests require Docker/OrbStack.")

    runtime = DockerRuntime(IMAGE_TAG)
    runtime.build()
    return runtime


def test_happy_path_boot_and_restart(runtime: DockerRuntime) -> None:
    with runtime.container(env_overrides={"DISABLE_REGISTRATION": "1"}) as container:
        container.wait_for_http()
        container.wait_for_smtp()
        assert container.path_exists("/appdata/postgres/PG_VERSION")  # nosec B101
        assert container.path_exists("/appdata/sl/.initialized")  # nosec B101

        public_key = container.exec("openssl rsa -in /dkim.key -pubout").stdout
        assert container.exec("head -n 1 /dkim.key").stdout.strip() == (  # nosec B101
            "-----BEGIN RSA PRIVATE KEY-----"
        )
        encoding = container.exec(
            "su -s /bin/sh postgres -c \"psql -d simplelogin -Atc 'show server_encoding'\""
        )
        assert encoding.stdout.strip() == "UTF8"  # nosec B101
        # Exercise the upgrade path using the same key in the previous image's format.
        container.exec(
            "openssl pkcs8 -topk8 -nocrypt -in /dkim.key -out /appdata/dkim/previous.key "
            "&& mv /appdata/dkim/previous.key /appdata/dkim/dkim.key"
        )
        container.restart()
        container.wait_for_http()
        container.wait_for_smtp()
        assert container.path_exists("/appdata/postgres/PG_VERSION")  # nosec B101
        assert container.path_exists("/appdata/sl/.initialized")  # nosec B101
        assert (
            container.exec("openssl rsa -in /dkim.key -pubout").stdout == public_key
        )  # nosec B101
        assert container.exec("head -n 1 /dkim.key").stdout.strip() == (  # nosec B101
            "-----BEGIN RSA PRIVATE KEY-----"
        )
        container.exec(
            "queue=$(postconf -h queue_directory) && "
            'cmp /etc/resolv.conf "$queue/etc/resolv.conf" && '
            'cmp /etc/ssl/certs/ca-certificates.crt "$queue/etc/ssl/certs/ca-certificates.crt"'
        )


# The internal cluster as images before v4.83.6-aio.1 left it: initdb with no locale
# gives SQL_ASCII, where psycopg2 cannot send a name such as "Søren" (issue #122).
SQL_ASCII_CLUSTER = r"""
set -eu
pg_bin="$(find /usr/lib/postgresql -mindepth 2 -maxdepth 2 -type d -name bin | sort | head -n 1)"
as_pg() { su -s /bin/sh postgres -c "$1"; }
mkdir -p /appdata/postgres /run/postgresql
chown postgres:postgres /appdata/postgres /run/postgresql
chmod 700 /appdata/postgres
as_pg "$pg_bin/initdb --encoding=SQL_ASCII --locale=C -D /appdata/postgres" >/dev/null
printf '%s\n' legacy-internal-pass >/appdata/postgres/.sl_internal_pass
chown postgres:postgres /appdata/postgres/.sl_internal_pass
as_pg "$pg_bin/pg_ctl -D /appdata/postgres -o \"-c listen_addresses=''\" -w start" >/dev/null
as_pg "$pg_bin/psql -v ON_ERROR_STOP=1 -d postgres -qc \"CREATE ROLE simplelogin LOGIN PASSWORD 'legacy-internal-pass'\""
as_pg "$pg_bin/createdb -O simplelogin simplelogin"
as_pg "$pg_bin/psql -v ON_ERROR_STOP=1 -d simplelogin -qc \"CREATE TABLE aio_probe (name text); ALTER TABLE aio_probe OWNER TO simplelogin; INSERT INTO aio_probe VALUES ('ascii-before-upgrade')\""
as_pg "$pg_bin/pg_ctl -D /appdata/postgres -m fast -w stop" >/dev/null
"""

NON_ASCII_ROUND_TRIP = (
    "DB_URI=$(cat /run/s6/container_environment/DB_URI) /code/.venv/bin/python -c "
    "\"import os, psycopg2; c = psycopg2.connect(os.environ['DB_URI']); cur = c.cursor(); "
    "cur.execute('insert into aio_probe values (%s)', ('S\\u00f8ren',)); c.commit(); "
    "cur.execute('select count(*) from aio_probe where name = %s', ('S\\u00f8ren',)); "
    'print(cur.fetchone()[0])"'
)


def test_sql_ascii_database_from_older_images_becomes_utf8(
    runtime: DockerRuntime,
) -> None:
    def psql(container, database: str, sql: str) -> str:
        return container.exec(
            f"su -s /bin/sh postgres -c \"psql -d {database} -Atc '{sql}'\""
        ).stdout.strip()

    with runtime.container(
        env_overrides={"DISABLE_REGISTRATION": "1"},
        preseed_appdata=[SQL_ASCII_CLUSTER],
    ) as container:
        container.wait_for_http()
        assert (  # nosec B101
            psql(container, "simplelogin", "show server_encoding") == "UTF8"
        )
        assert (  # nosec B101
            psql(container, "simplelogin", "select name from aio_probe")
            == "ascii-before-upgrade"
        )
        assert (  # nosec B101
            psql(container, "simplelogin", "select count(*) from users") == "0"
        )
        databases = psql(container, "postgres", "select datname from pg_database")
        legacy = [
            name
            for name in databases.splitlines()
            if name.startswith("simplelogin_sql_ascii_")
        ]
        assert len(legacy) == 1  # nosec B101
        assert (  # nosec B101
            psql(container, legacy[0], "show server_encoding") == "SQL_ASCII"
        )
        backups = container.exec("ls /appdata/backups").stdout.split()
        assert len(backups) == 1  # nosec B101
        assert backups[0].startswith("simplelogin-sql-ascii-")  # nosec B101
        assert container.exec(NON_ASCII_ROUND_TRIP).stdout.strip() == "1"  # nosec B101

        container.restart()
        container.wait_for_http()
        assert (  # nosec B101
            psql(container, "simplelogin", "show server_encoding") == "UTF8"
        )
        assert (  # nosec B101
            psql(container, "postgres", "select datname from pg_database").splitlines()
            == databases.splitlines()
        )
        assert (  # nosec B101
            container.exec("ls /appdata/backups").stdout.split() == backups
        )


# Settings SimpleLogin 4.83.7 reads that the template gained. Unraid passes blank
# fields as empty variables, which int() and the storage check reject.
NEW_SETTINGS = (
    "EVENT_WEBHOOK_TOKEN",
    "MAX_PROVIDER_COMPLAINTS_1D",
    "MAX_DOMAIN_CHECKS",
    "POSTFIX_BACKUP_PORT",
    "MEM_STORE_SOCKET_TIMEOUT",
    "SESSION_JSON_SERIALIZATION",
    "SESSION_PICKLE_FALLBACK",
    "UNSENT_EMAIL_STORAGE",
    "UNSENT_EMAIL_S3_PREFIX",
    "UNSENT_EMAIL_BACKOFF_BASE_SECS",
    "UNSENT_EMAIL_MAX_ATTEMPTS",
    "NOREPLIES",
    "METRICS_BACKENDS",
    "PROMETHEUS_METRICS_TOKEN",
    "PROMETHEUS_METRIC_PREFIX",
    "PROMETHEUS_MULTIPROC_DIR",
    "METRICS_SERVER_PORT",
    "METRICS_SERVER_HOST",
    "EMAIL_HANDLER_HEALTH_ADDRESS",
    "EMAIL_HANDLER_READY_ADDRESS",
)


def test_new_settings_blank_or_set_reach_simplelogin(runtime: DockerRuntime) -> None:
    env = {name: "" for name in NEW_SETTINGS}
    env.update({"METRICS_BACKENDS": "noop", "UNSENT_EMAIL_MAX_ATTEMPTS": "5"})
    with runtime.container(env_overrides=env) as container:
        container.wait_for_http()
        container.wait_for_smtp()
        rendered = container.exec("cat /code/.env").stdout.splitlines()
        assert "METRICS_BACKENDS=noop" in rendered  # nosec B101
        assert "UNSENT_EMAIL_MAX_ATTEMPTS=5" in rendered  # nosec B101
        written = [line for line in rendered if line.split("=", 1)[0] in NEW_SETTINGS]
        assert sorted(written) == [  # nosec B101
            "METRICS_BACKENDS=noop",
            "UNSENT_EMAIL_MAX_ATTEMPTS=5",
        ]
        for flag in ("MAINTENANCE_MODE", "ALLOW_NEW_OAUTH_CLIENTS"):
            assert f"{flag}=1" not in rendered  # nosec B101
        assert container.is_running()  # nosec B101


def _submit_registration(container, email: str) -> str:
    register_url = f"http://127.0.0.1:{container.http_port}/auth/register"
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(CookieJar())
    )
    register_page = (
        opener.open(register_url, timeout=20).read().decode("utf-8", "replace")
    )
    csrf_match = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', register_page)
    assert csrf_match is not None  # nosec B101

    post_data = urllib.parse.urlencode(
        {
            "csrf_token": csrf_match.group(1),
            "email": email,
            "password": "x" * 16,
        }
    ).encode()
    request = urllib.request.Request(
        register_url,
        data=post_data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": register_url,
        },
    )
    return opener.open(request, timeout=20).read().decode("utf-8", "replace")


def test_registration_uses_external_personal_mailbox(runtime: DockerRuntime) -> None:
    with runtime.container(
        env_overrides={
            "DISABLE_REGISTRATION": "false",
            "NOT_SEND_EMAIL": "true",
        }
    ) as container:
        container.wait_for_http()
        container.wait_for_smtp()

        _submit_registration(container, "first-user@proton.me")
        container.wait_for_log("send email to first-user@proton.me")

        rejected_body = _submit_registration(container, "alias-user@example.com")
        assert (  # nosec B101
            "You cannot use this email address as your personal inbox." in rejected_body
        )

        users = container.exec(
            "su -s /bin/sh postgres -c "
            "\"psql -d simplelogin -Atc 'select email,activated from users order by email;'\""
        ).stdout.strip()
        assert users == "first-user@proton.me|f"  # nosec B101


@pytest.mark.parametrize(
    ("case_name", "env_overrides"),
    [
        ("legacy-admin-fido-default", {"ADMIN_FIDO_REQUIRED": "|none|any|hardware"}),
        (
            "legacy-admin-fido-no-leading-pipe",
            {"ADMIN_FIDO_REQUIRED": "none|any|hardware"},
        ),
        ("blank-admin-fido", {"ADMIN_FIDO_REQUIRED": ""}),
        ("admin-fido-any", {"ADMIN_FIDO_REQUIRED": "any"}),
        ("admin-fido-hardware", {"ADMIN_FIDO_REQUIRED": "hardware"}),
    ],
)
def test_admin_fido_runtime_compatibility(
    runtime: DockerRuntime, case_name: str, env_overrides: dict[str, str]
) -> None:
    with runtime.container(env_overrides=env_overrides) as container:
        container.wait_for_http()
        container.wait_for_smtp()


def test_oidc_key_generation(runtime: DockerRuntime) -> None:
    with runtime.container(env_overrides={"ENABLE_OIDC_SERVER": "1"}) as container:
        container.wait_for_http()
        container.wait_for_smtp()
        container.exec(
            'python -c "from pathlib import Path; '
            "paths={'/appdata/sl/jwtRS256.key':'0o600','/appdata/sl/jwtRS256.key.pub':'0o644'}; "
            "[((lambda p,e: (p.is_file() and oct(p.stat().st_mode & 0o777)==e) or "
            "(_ for _ in ()).throw(SystemExit(f'{p}:{oct(p.stat().st_mode & 0o777) if p.exists() else \\\"missing\\\"}!={e}')))"
            '(Path(path), expected)) for path, expected in paths.items()]"'
        )


def test_pgp_key_generation(runtime: DockerRuntime) -> None:
    with runtime.container(env_overrides={"AUTO_GENERATE_PGP": "1"}) as container:
        container.wait_for_http()
        container.wait_for_smtp()
        container.exec(
            'python -c "from pathlib import Path; '
            "paths={'/pgp/server_private_key.asc':'0o600','/pgp/server_public_key.asc':'0o644'}; "
            "[((lambda p,e: (p.is_file() and oct(p.stat().st_mode & 0o777)==e) or "
            "(_ for _ in ()).throw(SystemExit(f'{p}:{oct(p.stat().st_mode & 0o777) if p.exists() else \\\"missing\\\"}!={e}')))"
            '(Path(path), expected)) for path, expected in paths.items()]"'
        )


@pytest.mark.parametrize(
    ("case_name", "env_overrides", "expected_line"),
    [
        (
            "relay-brevo",
            {
                "RELAY_MODE": "brevo",
                "BREVO_USERNAME": "brevo-user",
                "BREVO_PASSWORD": "brevo-pass",  # nosec B105
            },
            "[smtp-relay.brevo.com]:587 brevo-user:brevo-pass",  # nosec B105
        ),
        (
            "relay-protonmail",
            {
                "RELAY_MODE": "protonmail",
                "PROTONMAIL_TOKEN": "proton-token",
            },  # nosec B105
            "[smtp.protonmail.ch]:587 support@example.com:proton-token",  # nosec B105
        ),
        (
            "relay-gmail",
            {
                "RELAY_MODE": "gmail",
                "GMAIL_USERNAME": "user@gmail.com",
                "GMAIL_APP_PASSWORD": "abcdefghijklmnop",  # nosec B105
            },
            "[smtp.gmail.com]:587 user@gmail.com:abcdefghijklmnop",  # nosec B105
        ),
        (
            "relay-mailgun",
            {
                "RELAY_MODE": "mailgun",
                "MAILGUN_USERNAME": "postmaster@example.com",
                "MAILGUN_PASSWORD": "mailgun-pass",  # nosec B105
            },
            "[smtp.mailgun.org]:587 postmaster@example.com:mailgun-pass",  # nosec B105
        ),
        (
            "relay-custom",
            {
                "RELAY_MODE": "custom",
                "CUSTOM_RELAYHOST": "[smtp.example.net]:587",
                "CUSTOM_USERNAME": "smtp-user",
                "CUSTOM_PASSWORD": "smtp-pass",  # nosec B105
                "RELAY_TLS_SECURITY_LEVEL": "encrypt",
            },
            "[smtp.example.net]:587 smtp-user:smtp-pass",  # nosec B105
        ),
    ],
)
def test_relay_modes(
    runtime: DockerRuntime,
    case_name: str,
    env_overrides: dict[str, str],
    expected_line: str,
) -> None:
    with runtime.container(env_overrides=env_overrides) as container:
        container.wait_for_http()
        container.wait_for_smtp()
        result = container.exec("cat /etc/postfix/sasl_passwd")
        assert expected_line in result.stdout  # nosec B101
        tls_level = container.exec("postconf -h smtp_tls_security_level").stdout
        assert tls_level.strip() == env_overrides.get(  # nosec B101
            "RELAY_TLS_SECURITY_LEVEL", "secure"
        )


@pytest.mark.parametrize(
    ("case_name", "env_overrides", "expected_log", "expected_fatal_log"),
    [
        (
            "invalid-admin-fido",
            {"ADMIN_FIDO_REQUIRED": "definitely-not-valid"},
            "ADMIN_FIDO_REQUIRED='definitely-not-valid' is invalid",
            "Fatal raw-env validation failure. Stopping container before normalization or long-running services start.",
        ),
        (
            "invalid-relay-mode",
            {"RELAY_MODE": "bogus"},
            "RELAY_MODE='bogus' is invalid",
            "Fatal raw-env validation failure. Stopping container before normalization or long-running services start.",
        ),
        (
            "invalid-enable-oidc-server",
            {"ENABLE_OIDC_SERVER": "maybe"},
            "ENABLE_OIDC_SERVER='maybe' is invalid",
            "Fatal raw-env validation failure. Stopping container before normalization or long-running services start.",
        ),
        (
            "invalid-enable-spamassassin",
            {"ENABLE_SPAM_ASSASSIN": "maybe"},
            "ENABLE_SPAM_ASSASSIN='maybe' is invalid",
            "Fatal raw-env validation failure. Stopping container before normalization or long-running services start.",
        ),
        (
            "invalid-disable-registration",
            {"DISABLE_REGISTRATION": "maybe"},
            "DISABLE_REGISTRATION='maybe' is invalid",
            "Fatal raw-env validation failure. Stopping container before normalization or long-running services start.",
        ),
        (
            "missing-url",
            {"URL": ""},
            "[ERROR] URL is not set.",
            "Validation failed with 1 error(s). Container startup halted.",
        ),
    ],
)
def test_fatal_preflight_cases(
    runtime: DockerRuntime,
    case_name: str,
    env_overrides: dict[str, str],
    expected_log: str,
    expected_fatal_log: str,
) -> None:
    with runtime.container(env_overrides=env_overrides) as container:
        container.wait_for_log(expected_log)
        container.wait_for_log(expected_fatal_log)
        container.wait_for_exit()
        logs = container.logs()
        assert "Starting gunicorn" not in logs  # nosec B101
        assert "Running SimpleLogin database migrations..." not in logs  # nosec B101


def test_external_db_and_redis(runtime: DockerRuntime) -> None:
    network_name = f"simplelogin-aio-pytest-net-{int(time.time())}"
    postgres_name = f"simplelogin-aio-pytest-postgres-{int(time.time())}"
    redis_name = f"simplelogin-aio-pytest-redis-{int(time.time())}"

    run_command(["docker", "network", "create", network_name])
    try:
        run_command(
            [
                "docker",
                "run",
                "-d",
                "--platform",
                "linux/amd64",
                "--name",
                postgres_name,
                "--network",
                network_name,
                "-e",
                "POSTGRES_DB=simplelogin",
                "-e",
                "POSTGRES_USER=simplelogin",
                "-e",
                "POSTGRES_PASSWORD=simpleloginpass",  # nosec B105
                "postgres:14",
            ]
        )
        run_command(
            [
                "docker",
                "run",
                "-d",
                "--platform",
                "linux/amd64",
                "--name",
                redis_name,
                "--network",
                network_name,
                "redis:6",
            ]
        )

        deadline = time.time() + 120
        while time.time() < deadline:
            postgres_ready = (
                run_command(
                    [
                        "docker",
                        "exec",
                        postgres_name,
                        "pg_isready",
                        "-U",
                        "simplelogin",
                        "-d",
                        "simplelogin",
                    ],
                    check=False,
                ).returncode
                == 0
            )
            redis_ready = (
                run_command(
                    ["docker", "exec", redis_name, "redis-cli", "ping"],
                    check=False,
                ).returncode
                == 0
            )
            if postgres_ready and redis_ready:
                break
            time.sleep(2)
        else:
            raise AssertionError(
                "External PostgreSQL/Redis test services did not become ready in time."
            )

        with runtime.container(
            env_overrides={
                "DB_URI": f"postgresql://simplelogin:simpleloginpass@{postgres_name}:5432/simplelogin",  # nosec B105
                "REDIS_URL": f"redis://{redis_name}:6379/0",
            },
            network=network_name,
        ) as container:
            container.wait_for_http()
            container.wait_for_smtp()
            postgres_result = container.exec(
                "! ps -eo args | grep -E '(^| )/usr/lib/postgresql/.*/bin/postgres -D /appdata/postgres' >/dev/null"
            )
            redis_result = container.exec("! pgrep -x redis-server >/dev/null")
            assert postgres_result.returncode == 0  # nosec B101
            assert redis_result.returncode == 0  # nosec B101
    finally:
        run_command(["docker", "rm", "-f", postgres_name, redis_name], check=False)
        run_command(["docker", "network", "rm", network_name], check=False)
