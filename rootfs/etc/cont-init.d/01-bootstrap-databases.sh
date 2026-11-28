#!/command/with-contenv bash
# shellcheck shell=bash
set -euo pipefail
# trunk-ignore(shellcheck/SC1091)
source /etc/simplelogin-aio/env-helpers.sh

echo "Checking internal database requirements..."

chmod 755 /appdata
mkdir -p /appdata/postgres /appdata/redis /appdata/dkim /appdata/sl/upload /pgp /custom-assets /run/postgresql
chown -R redis:redis /appdata/redis
chown -R postgres:postgres /appdata/postgres /run/postgresql
chown -R simplelogin:simplelogin /appdata/sl /pgp /custom-assets
chmod 700 /appdata/sl
chmod 700 /appdata/postgres /appdata/redis /pgp
chmod 700 /pgp

rm -rf /code/static/upload
ln -sfn /appdata/sl/upload /code/static/upload

as_postgres() {
	s6-setuidgid postgres "$@"
}

# Images before v4.83.6-aio.1 ran initdb with no locale, which gives a SQL_ASCII
# cluster. psycopg2 then encodes every query as ASCII, so a contact name such as
# "Søren" fails and its mail is dropped (issue #122). Convert such a database once:
# dump it, restore it into a UTF8 database, and swap the names, keeping the
# original database and the dump. A restore error leaves the original in place.
convert_sql_ascii_database() {
	local encoding stamp dump legacy
	as_postgres "${PG_BIN_DIR}/pg_ctl" -D /appdata/postgres -o "-c listen_addresses=''" -w start >/dev/null
	encoding="$(as_postgres "${PG_BIN_DIR}/psql" -d postgres -Atc "SELECT pg_encoding_to_char(encoding) FROM pg_database WHERE datname = 'simplelogin'")"
	if [[ ${encoding} == "SQL_ASCII" ]]; then
		stamp="$(date -u +%Y%m%dT%H%M%SZ)"
		dump="/appdata/backups/simplelogin-sql-ascii-${stamp}.dump"
		legacy="simplelogin_sql_ascii_${stamp,,}"
		echo "Converting the internal simplelogin database from SQL_ASCII to UTF8 (backup: ${dump})..."
		install -d -o postgres -g postgres -m 0700 /appdata/backups
		as_postgres "${PG_BIN_DIR}/pg_dump" -Fc -d simplelogin -f "${dump}"
		as_postgres "${PG_BIN_DIR}/psql" -d postgres -v ON_ERROR_STOP=1 -qc "DROP DATABASE IF EXISTS simplelogin_utf8"
		as_postgres "${PG_BIN_DIR}/createdb" -O simplelogin -E UTF8 -T template0 --locale=C.UTF-8 simplelogin_utf8
		if s6-setuidgid postgres "${PG_BIN_DIR}/pg_restore" --exit-on-error --single-transaction -d simplelogin_utf8 "${dump}"; then
			as_postgres "${PG_BIN_DIR}/psql" -d postgres -v ON_ERROR_STOP=1 -1 -q \
				-c "ALTER DATABASE simplelogin RENAME TO ${legacy}" \
				-c "ALTER DATABASE simplelogin_utf8 RENAME TO simplelogin"
			echo "The simplelogin database is now UTF8. The original is kept as ${legacy}; drop it once mail flows."
		else
			as_postgres "${PG_BIN_DIR}/dropdb" simplelogin_utf8
			echo "WARNING: the simplelogin database holds bytes that are not UTF-8 and stays SQL_ASCII; non-ASCII names will still fail. Backup: ${dump}" >&2
		fi
	fi
	as_postgres "${PG_BIN_DIR}/pg_ctl" -D /appdata/postgres -m fast -w stop >/dev/null
}

DB_URI_VALUE="${DB_URI-}"
if [[ -z ${DB_URI_VALUE} ]]; then
	echo "No external DB_URI provided. Bootstrapping internal PostgreSQL..."

	PG_BIN_DIR="$(find /usr/lib/postgresql -mindepth 2 -maxdepth 2 -type d -name bin | sort | head -n 1)"
	if [[ -z ${PG_BIN_DIR} ]]; then
		echo "Unable to locate PostgreSQL binaries under /usr/lib/postgresql."
		exit 1
	fi

	if [[ ! -f "/appdata/postgres/PG_VERSION" ]]; then
		echo "Initializing bare Postgres cluster..."
		su -s /bin/bash postgres -c "${PG_BIN_DIR}/initdb --encoding=UTF8 --locale=C.UTF-8 --auth-local=peer --auth-host=scram-sha-256 -D /appdata/postgres"

		INTERNAL_PG_PASS=$(openssl rand -hex 24)
		printf '%s\n' "${INTERNAL_PG_PASS}" >/appdata/postgres/.sl_internal_pass
		chown postgres:postgres /appdata/postgres/.sl_internal_pass

		su -s /bin/bash postgres -c "${PG_BIN_DIR}/pg_ctl -D /appdata/postgres -o \"-c listen_addresses='127.0.0.1'\" -w start"
		su -s /bin/bash postgres -c "psql postgres <<'SQL'
DO \$\$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'simplelogin') THEN
        CREATE ROLE simplelogin LOGIN PASSWORD '${INTERNAL_PG_PASS}';
    ELSE
        ALTER ROLE simplelogin WITH PASSWORD '${INTERNAL_PG_PASS}';
    END IF;
END
\$\$;
SQL"
		su -s /bin/bash postgres -c "psql postgres -tAc \"SELECT 1 FROM pg_database WHERE datname='simplelogin'\" | grep -qx 1 || createdb -O simplelogin simplelogin"
		su -s /bin/bash postgres -c "${PG_BIN_DIR}/pg_ctl -D /appdata/postgres -m fast -w stop"
	else
		convert_sql_ascii_database
	fi

	INTERNAL_PG_PASS=$(cat /appdata/postgres/.sl_internal_pass)
	DB_URI_VALUE="postgresql://simplelogin:${INTERNAL_PG_PASS}@127.0.0.1:5432/simplelogin"
fi

REDIS_URL_VALUE="${REDIS_URL:-redis://127.0.0.1:6379/0}"

sync_env_value "DB_URI" "${DB_URI_VALUE}"
sync_env_value "REDIS_URL" "${REDIS_URL_VALUE}"
