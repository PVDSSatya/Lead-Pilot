#!/bin/sh
set -eu

# Provision n8n credentials from runtime environment (never committed to Git),
# import all 5 LeadPilot workflows into the pinned n8n container, and publish them.
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
ROOT_DIR="$(dirname "$SCRIPT_DIR")"

cd "$ROOT_DIR/infra"
set -a
# shellcheck source=/dev/null
. ./.env
set +a

WEBHOOK_HEADER_NAME="${WEBHOOK_HEADER_NAME:-X-Intake-Secret}"
WEBHOOK_HEADER_VALUE="${INTAKE_WEBHOOK_SECRET:-${INTAKE_SOURCE_TOKEN}}"

# Create credentials file strictly inside container /tmp, import, and remove immediately.
docker compose exec -T -e LP_SERVICE_TOKEN="$N8N_SERVICE_TOKEN" \
  -e LP_INTAKE_TOKEN="$INTAKE_SOURCE_TOKEN" \
  -e LP_WH_NAME="$WEBHOOK_HEADER_NAME" \
  -e LP_WH_VALUE="$WEBHOOK_HEADER_VALUE" \
  n8n node -e "
const fs = require('fs');
const creds = [
  {
    id: 'leadpilot-n8n-service-token',
    name: 'LeadPilot Internal Service Token',
    type: 'httpBearerAuth',
    data: { token: process.env.LP_SERVICE_TOKEN }
  },
  {
    id: 'leadpilot-intake-source-token',
    name: 'LeadPilot Intake Source Token',
    type: 'httpBearerAuth',
    data: { token: process.env.LP_INTAKE_TOKEN }
  },
  {
    id: 'leadpilot-webhook-header-auth',
    name: 'LeadPilot Webhook Header Auth',
    type: 'httpHeaderAuth',
    data: { name: process.env.LP_WH_NAME, value: process.env.LP_WH_VALUE }
  }
];
fs.writeFileSync('/tmp/lp-creds.json', JSON.stringify(creds));
"

docker compose exec -T n8n sh -c "n8n import:credentials --input=/tmp/lp-creds.json && rm -f /tmp/lp-creds.json"

for wf in "$ROOT_DIR"/workflows/[0-9][0-9]-*.json; do
  base="$(basename "$wf")"
  cat "$wf" | docker compose exec -T n8n sh -c "cat > '/tmp/$base' && n8n import:workflow --input='/tmp/$base' && rm -f '/tmp/$base'"
done

for wf_id in \
  leadpilot-wf-04-error-handler \
  leadpilot-wf-01-intake \
  leadpilot-wf-02-qualify \
  leadpilot-wf-03-dispatch-approved \
  leadpilot-wf-05-expiry-and-report
do
  docker compose exec -T n8n n8n publish:workflow --id="$wf_id"
done

docker compose restart n8n
echo "Imported, published, and activated all LeadPilot workflows in n8n."
