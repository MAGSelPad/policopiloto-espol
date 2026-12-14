#!/usr/bin/env bash
# Guarda el token del bot en Secrets Manager SIN mostrarlo ni dejarlo en el historial.
# Conserva el webhook_secret generado por la pila. Uso: bash scripts/configurar_secreto.sh policopiloto-sam
set -euo pipefail
PREFIJO=${1:?uso: configurar_secreto.sh <Prefijo>}
R=us-east-2
read -r -s -p "Token del bot (no se mostrara): " TOKEN; echo
[ -n "$TOKEN" ] || { echo "token vacio"; exit 1; }
ACTUAL=$(aws secretsmanager get-secret-value --secret-id "$PREFIJO/telegram" --region $R --query SecretString --output text)
NUEVO=$(ACTUAL="$ACTUAL" TOKEN="$TOKEN" python3 -I -c 'import json,os;d=json.loads(os.environ["ACTUAL"]);d["token"]=os.environ["TOKEN"];print(json.dumps(d))')
aws secretsmanager put-secret-value --secret-id "$PREFIJO/telegram" --region $R --secret-string "$NUEVO" >/dev/null
unset TOKEN ACTUAL NUEVO
echo "Secreto actualizado."
