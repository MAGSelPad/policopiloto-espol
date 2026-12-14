import json
import os
import time
import hmac
import base64

import urllib.request

import boto3
from botocore.exceptions import ClientError

from secretos import leer_secreto

lambda_client = boto3.client("lambda")
tabla_vistos = boto3.resource("dynamodb").Table(os.environ["TABLA_UPDATES"])

SECRETO = leer_secreto("WEBHOOK_SECRET", "webhook_secret")
FUNCION_PROCESADORA = os.environ["FUNCION_PROCESADORA"]
TTL_UPDATES = os.environ["TTL_UPDATES"]
UPDATE_ID_TYPE = os.environ.get("UPDATE_ID_TYPE", "N")

def clave_update(update_id):
    return str(update_id) if UPDATE_ID_TYPE == "S" else int(update_id)

OK = {"statusCode": 200, "body": "ok"}

# Límite por persona (chat_id). Vacío en TABLA_LIMITES = sin límite (despliegue anterior).
NOMBRE_TABLA_LIMITES = os.environ.get("TABLA_LIMITES", "")
tabla_limites = boto3.resource("dynamodb").Table(NOMBRE_TABLA_LIMITES) if NOMBRE_TABLA_LIMITES else None
LIMITE_MIN = int(os.environ.get("LIMITE_MENSAJES_MIN", "8"))
LIMITE_DIA = int(os.environ.get("LIMITE_MENSAJES_DIA", "150"))
AVISO_MIN = "Estás enviando mensajes muy rápido. Espera un minuto e intenta de nuevo."
AVISO_DIA = "Alcanzaste el límite diario de consultas. Podrás seguir mañana."


def metrica(nombre, valor=1):
    """Escribe una métrica en formato EMF; CloudWatch la extrae de los logs."""
    print(json.dumps({
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [{
                "Namespace": "CopilotoG9",
                "Dimensions": [["Servicio"]],
                "Metrics": [{"Name": nombre, "Unit": "Count"}],
            }],
        },
        "Servicio": "receptor",
        nombre: valor,
    }))


def _sumar(clave, expira):
    resp = tabla_limites.update_item(
        Key={"clave": clave},
        UpdateExpression="ADD n :u SET expires_at = :e",
        ExpressionAttributeValues={":u": 1, ":e": expira},
        ReturnValues="UPDATED_NEW",
    )
    return int(resp["Attributes"]["n"])


def _chat_de(update):
    msg = update.get("message") or (update.get("callback_query") or {}).get("message")
    return (msg or {}).get("chat", {}).get("id")


def limite_excedido(update):
    """Devuelve el aviso a mostrar si la persona superó su límite; None si puede continuar.
    Ante un fallo de DynamoDB deja pasar el mensaje (disponibilidad) y lo registra."""
    chat_id = _chat_de(update)
    if tabla_limites is None or chat_id is None:
        return None
    ahora = int(time.time())
    try:
        n_min = _sumar(f"{chat_id}#m#{ahora // 60}", ahora + 180)
        if n_min > LIMITE_MIN:
            metrica("LimiteMinutoExcedido")
            return AVISO_MIN if n_min == LIMITE_MIN + 1 else ""  # avisa una sola vez por ventana
        n_dia = _sumar(f"{chat_id}#d#{ahora // 86400}", ahora + 172800)
        if n_dia > LIMITE_DIA:
            metrica("LimiteDiaExcedido")
            return AVISO_DIA if n_dia == LIMITE_DIA + 1 else ""
    except Exception:
        metrica("LimiteError")
    return None


def avisar(update, texto):
    """Mejor esfuerzo: un aviso breve y nada más; nunca rompe la respuesta 200 a Telegram."""
    try:
        token = leer_secreto("TELEGRAM_TOKEN", "token")
        callback = update.get("callback_query")
        if callback:
            metodo, datos = "answerCallbackQuery", {"callback_query_id": callback["id"], "text": texto}
        else:
            metodo, datos = "sendMessage", {"chat_id": _chat_de(update), "text": texto}
        urllib.request.urlopen(urllib.request.Request(
            f"https://api.telegram.org/bot{token}/{metodo}",
            data=json.dumps(datos).encode("utf-8"),
            headers={"Content-Type": "application/json"}), timeout=3).read()
    except Exception:
        pass


def lambda_handler(event, context):
    cabeceras = {k.lower(): str(v) for k, v in (event.get("headers") or {}).items()}
    if not hmac.compare_digest(cabeceras.get("x-telegram-bot-api-secret-token", ""), SECRETO):
        metrica("SecretoInvalido")
        return {"statusCode": 403, "body": "prohibido"}

    try:
        cuerpo = event.get("body") or "{}"
        if event.get("isBase64Encoded"):
            cuerpo = base64.b64decode(cuerpo)
        update = json.loads(cuerpo)
        update_id = update["update_id"]
        if type(update_id) is not int:
            raise ValueError("update_id inválido")
        update_key = clave_update(update_id)
    except (ValueError, TypeError, KeyError):
        return {"statusCode": 400, "body": "bad request"}

    try:
        tabla_vistos.put_item(
            Item={"update_id": update_key, TTL_UPDATES: int(time.time()) + 86400},
            ConditionExpression="attribute_not_exists(update_id) OR #ttl <= :now",
            ExpressionAttributeNames={"#ttl": TTL_UPDATES},
            ExpressionAttributeValues={":now": int(time.time())},
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            metrica("DuplicadosDescartados")
            return OK
        raise

    aviso = limite_excedido(update)
    if aviso is not None:
        if aviso:
            avisar(update, aviso)
        return OK

    try:
        invocacion = lambda_client.invoke(
            FunctionName=FUNCION_PROCESADORA,
            InvocationType="Event",
            Payload=json.dumps(update).encode("utf-8"),
        )
        if invocacion.get("StatusCode") != 202:
            raise RuntimeError("invocación no aceptada")
    except Exception:
        tabla_vistos.delete_item(Key={"update_id": update_key})
        raise

    metrica("UpdatesRecibidos")
    return OK
