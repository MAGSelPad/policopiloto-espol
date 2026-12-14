#!/usr/bin/env bash
# Registra el webhook leyendo token y secreto desde Secrets Manager (no se imprimen).
# Uso: bash scripts/set_webhook.sh policopiloto-sam https://ID.execute-api.us-east-2.amazonaws.com
set -euo pipefail
PREFIJO=${1:?uso: set_webhook.sh <Prefijo> <ApiUrl>}; URL_API=${2:?falta ApiUrl}
S=$(aws secretsmanager get-secret-value --secret-id "$PREFIJO/telegram" --region us-east-2 --query SecretString --output text)
TOKEN=$(S="$S" python3 -I -c 'import json,os;print(json.loads(os.environ["S"])["token"])')
WH=$(S="$S" python3 -I -c 'import json,os;print(json.loads(os.environ["S"])["webhook_secret"])')
case "$TOKEN" in REEMPLAZAR*) echo "Primero corre configurar_secreto.sh"; exit 1;; esac
echo "Webhook actual (solo URL y errores):"
curl -sS "https://api.telegram.org/bot${TOKEN}/getWebhookInfo" | python3 -I -c 'import json,sys;r=json.load(sys.stdin)["result"];print({k:r.get(k) for k in ("url","pending_update_count","last_error_message")})'
read -r -p "Registrar ${URL_API}/telegram para este bot? (escribe SI): " C; [ "$C" = "SI" ] || { echo cancelado; exit 1; }
curl -sS -X POST "https://api.telegram.org/bot${TOKEN}/setWebhook" \
  --data-urlencode "url=${URL_API}/telegram" --data-urlencode "secret_token=${WH}" \
  --data-urlencode 'allowed_updates=["message","callback_query"]' | python3 -I -c 'import json,sys;print(json.load(sys.stdin))'
unset TOKEN WH S
