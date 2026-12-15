#!/bin/sh
set -eu

# Safe restore procedure: verifies EXTERNAL_ACTIONS_PAUSED=true, checksum integrity,
# and optional AES-256 decryption before pg_restore.
if [ "$#" -lt 1 ]; then
  echo "Usage: $0 <path-to-backup.dump-or-enc>" >&2
  exit 1
fi

INPUT_FILE="$1"
if [ ! -f "$INPUT_FILE" ]; then
  echo "Backup file not found: $INPUT_FILE" >&2
  exit 1
fi

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
ROOT_DIR="$(dirname "$SCRIPT_DIR")"

cd "$ROOT_DIR/infra"
set -a
# shellcheck source=/dev/null
. ./.env
set +a

if [ "${EXTERNAL_ACTIONS_PAUSED:-false}" != "true" ]; then
  echo "ERROR: Set EXTERNAL_ACTIONS_PAUSED=true and stop n8n/api dispatchers before restore." >&2
  exit 1
fi

if [ -f "${INPUT_FILE}.sha256" ]; then
  sha256sum -c "${INPUT_FILE}.sha256"
fi

TEMP_PLAIN=""
cleanup() {
  if [ -n "$TEMP_PLAIN" ] && [ -f "$TEMP_PLAIN" ]; then
    rm -f "$TEMP_PLAIN"
  fi
}
trap cleanup EXIT

RESTORE_SOURCE="$INPUT_FILE"
case "$INPUT_FILE" in
  *.enc)
    if [ -z "${BACKUP_ENCRYPTION_KEY:-}" ]; then
      echo "ERROR: BACKUP_ENCRYPTION_KEY is required to decrypt $INPUT_FILE." >&2
      exit 1
    fi
    umask 077
    TEMP_PLAIN="$(mktemp)"
    BACKUP_ENCRYPTION_KEY="$BACKUP_ENCRYPTION_KEY" openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 \
      -in "$INPUT_FILE" -out "$TEMP_PLAIN" -pass env:BACKUP_ENCRYPTION_KEY
    RESTORE_SOURCE="$TEMP_PLAIN"
    ;;
esac

cat "$RESTORE_SOURCE" | docker compose exec -T postgres pg_restore -U "${POSTGRES_USER:-leadpilot}" -d "${POSTGRES_DB:-leadpilot}" --clean --if-exists --no-owner
echo "Database restored from $INPUT_FILE. Reconcile in-flight CRM/email jobs before unpausing."
