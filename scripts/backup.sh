#!/bin/sh
set -eu

# Nightly/on-demand encrypted PostgreSQL backup for LeadPilot AI.
# Produces custom-format pg_dump, optional/production-required AES-256-CBC PBKDF2 encryption,
# SHA-256 verification checksum, and optional off-host archival copy.
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
ROOT_DIR="$(dirname "$SCRIPT_DIR")"
BACKUP_DIR="${BACKUP_DIR:-$ROOT_DIR/backups}"
TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"

mkdir -p "$BACKUP_DIR"

cd "$ROOT_DIR/infra"
set -a
# shellcheck source=/dev/null
. ./.env
set +a

if [ "${APP_ENV:-development}" = "production" ] || [ "${APP_ENV:-development}" = "staging" ]; then
  if [ -z "${BACKUP_ENCRYPTION_KEY:-}" ]; then
    echo "ERROR: BACKUP_ENCRYPTION_KEY is required in ${APP_ENV}." >&2
    exit 1
  fi
fi

RAW_DUMP="$BACKUP_DIR/leadpilot_${TIMESTAMP}.dump"
docker compose exec -T postgres pg_dump -U "${POSTGRES_USER:-leadpilot}" -d "${POSTGRES_DB:-leadpilot}" -Fc > "$RAW_DUMP"

FINAL_FILE="$RAW_DUMP"
if [ -n "${BACKUP_ENCRYPTION_KEY:-}" ]; then
  ENC_FILE="${RAW_DUMP}.enc"
  umask 077
  BACKUP_ENCRYPTION_KEY="$BACKUP_ENCRYPTION_KEY" openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt \
    -in "$RAW_DUMP" -out "$ENC_FILE" -pass env:BACKUP_ENCRYPTION_KEY
  rm -f "$RAW_DUMP"
  FINAL_FILE="$ENC_FILE"
fi

sha256sum "$FINAL_FILE" > "${FINAL_FILE}.sha256"
echo "Backup written to $FINAL_FILE (checksum: ${FINAL_FILE}.sha256)"

if [ -n "${BACKUP_OFFHOST_DIR:-}" ]; then
  mkdir -p "$BACKUP_OFFHOST_DIR"
  cp "$FINAL_FILE" "${FINAL_FILE}.sha256" "$BACKUP_OFFHOST_DIR/"
  echo "Backup copied off-host to $BACKUP_OFFHOST_DIR"
fi
