#!/bin/sh
set -eu

# Validate identifier format to eliminate SQL injection via env vars
validate_ident() {
  case "$1" in
    ''|*[!a-z0-9_]*|[0-9]*)
      echo "ERROR: Invalid PostgreSQL identifier: '$1'" >&2
      exit 1
      ;;
  esac
}

: "${POSTGRES_DB:?POSTGRES_DB must be set}"
: "${POSTGRES_USER:?POSTGRES_USER must be set}"
: "${N8N_DB_NAME:?N8N_DB_NAME must be set}"
: "${N8N_DB_USER:?N8N_DB_USER must be set}"
: "${N8N_DB_PASSWORD:?N8N_DB_PASSWORD must be set}"

validate_ident "$POSTGRES_DB"
validate_ident "$POSTGRES_USER"
validate_ident "$N8N_DB_NAME"
validate_ident "$N8N_DB_USER"

if [ "$N8N_DB_NAME" = "$POSTGRES_DB" ] || [ "$N8N_DB_USER" = "$POSTGRES_USER" ]; then
  echo "ERROR: n8n database and user must be distinct from LeadPilot database and user." >&2
  exit 1
fi

psql -v ON_ERROR_STOP=1 \
  --username "$POSTGRES_USER" \
  --dbname "$POSTGRES_DB" \
  -v n8n_user="$N8N_DB_USER" \
  -v n8n_db="$N8N_DB_NAME" \
  -v n8n_password="$N8N_DB_PASSWORD" \
  -v app_db="$POSTGRES_DB" \
  -v app_user="$POSTGRES_USER" <<'EOSQL'
SELECT format(
  'CREATE ROLE %I WITH LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE',
  :'n8n_user',
  :'n8n_password'
)
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'n8n_user')
\gexec

SELECT format('CREATE DATABASE %I OWNER %I', :'n8n_db', :'n8n_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'n8n_db')
\gexec

SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'app_db') \gexec
SELECT format('GRANT CONNECT, TEMPORARY ON DATABASE %I TO %I', :'app_db', :'app_user') \gexec

SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'n8n_db') \gexec
SELECT format('GRANT ALL PRIVILEGES ON DATABASE %I TO %I', :'n8n_db', :'n8n_user') \gexec
EOSQL
