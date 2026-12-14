"""Lambda del vigilante de documentos oficiales (revision programada, sin aprobar nada).

Cada corrida:
  1. Compara cada PDF de `documents/` con su `official_url` (misma logica que scripts/vigilar_documentos.py).
  2. Deja las versiones nuevas completas en `incoming/` (zona de espera que NO se indexa). Nunca toca `documents/`.
  3. Guarda el reporte en `_vigilante/ultimo_reporte.json` y el estado en `_vigilante/estado.json`.
  4. Avisa por SNS solo si hay hallazgos NUEVOS (cambiado o posible_cambio) respecto a la corrida anterior,
     o siempre si AVISAR_SIEMPRE=true. Una persona decide con comparar_versiones.py y --aprobar/--descartar.
  5. Emite metricas EMF (namespace CopilotoG9, dimension Servicio=vigilante).

Evento opcional para pruebas manuales: {"solo": "PRO-CIB", "avisar": true}
  solo   -> revisa solo los PDF cuya ruta contiene ese texto (no actualiza el estado guardado)
  avisar -> fuerza el aviso por SNS aunque no haya hallazgos nuevos
"""
import json
import os
import time

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

import vigilar_documentos as vd

BUCKET = os.environ.get("BUCKET_DOCS", "")
PREFIJO = os.environ.get("PREFIJO_DOCS", "documents/")
TEMA_ARN = os.environ.get("TEMA_ARN", "")
AVISAR_SIEMPRE = os.environ.get("AVISAR_SIEMPRE", "false").lower() == "true"
PAUSA_S = float(os.environ.get("PAUSA_S", "1"))
MARGEN_MS = 90_000          # se detiene la revision cuando faltan menos de 90 s para el limite de la Lambda
ESTADOS_ALERTA = ("cambiado", "posible_cambio")
CLAVE_ESTADO = "_vigilante/estado.json"
CLAVE_REPORTE = "_vigilante/ultimo_reporte.json"

_CFG = Config(retries={"max_attempts": 5, "mode": "standard"})
_s3 = None
_sns = None


def clientes():
    global _s3, _sns
    if _s3 is None:
        _s3 = boto3.client("s3", config=_CFG)
        _sns = boto3.client("sns", config=_CFG)
    return _s3, _sns


def leer_json(s3, bucket, clave):
    """Devuelve el JSON guardado o None si no existe. Cualquier otro error se propaga (para que salte la alarma)."""
    try:
        return json.loads(s3.get_object(Bucket=bucket, Key=clave)["Body"].read())
    except ClientError as e:
        if e.response["Error"]["Code"] in ("NoSuchKey", "404"):
            return None
        raise


def guardar_json(s3, bucket, clave, obj):
    s3.put_object(Bucket=bucket, Key=clave, Body=json.dumps(obj, ensure_ascii=False, indent=1).encode("utf8"),
                  ContentType="application/json", ServerSideEncryption="AES256")


def firmas(informe):
    """Hallazgos que piden revision humana, como 'estado|clave' (comparables entre corridas)."""
    return sorted(f"{i['estado']}|{i['clave']}" for i in informe if i["estado"] in ESTADOS_ALERTA)


def resumir(informe):
    r = {}
    for i in informe:
        r[i["estado"]] = r.get(i["estado"], 0) + 1
    return r


def construir_mensaje(informe, resumen, bucket, incompleto):
    cambiados = [i for i in informe if i["estado"] == "cambiado"]
    dudosos = [i for i in informe if i["estado"] == "posible_cambio"]
    con_error = [i for i in informe if i["estado"] in ("error_fuente", "descarga_incompleta", "revisar_a_mano")]
    L = ["PoliCopiloto ESPOL: revision programada de documentos oficiales.", ""]
    if cambiados:
        L.append(f"VERSIONES NUEVAS ({len(cambiados)}). Quedaron en incoming/ y NO estan indexadas:")
        L += [f"  - {i['clave']}" for i in cambiados]
        L.append("")
    if dudosos:
        L.append(f"POSIBLE CAMBIO ({len(dudosos)}). La fuente declara otro tamano y no se pudo bajar completa; revisa en el navegador:")
        for i in dudosos:
            L.append(f"  - {i['clave']}")
            L.append(f"    {i.get('detalle', '')}")
            if i.get("url"):
                L.append(f"    Fuente: {i['url']}")
        L.append("")
    if not cambiados and not dudosos:
        L += ["No hay cambios nuevos que revisar.", ""]
    if con_error:
        L.append(f"No verificables automaticamente: {len(con_error)} (errores del portal u otro formato). Detalle en _vigilante/ultimo_reporte.json.")
        L.append("")
    if incompleto:
        L += ["AVISO: la revision se corto por tiempo; algunos PDF quedaron como sin_revisar.", ""]
    L.append("Resumen por estado: " + ", ".join(f"{k}={v}" for k, v in sorted(resumen.items())))
    if cambiados:
        L += ["", "Que hacer (CloudShell, carpeta del proyecto):",
              f"  python3 scripts/comparar_versiones.py --bucket {bucket}",
              f"  python3 scripts/vigilar_documentos.py --bucket {bucket} --aprobar CLAVE     (o --descartar CLAVE)",
              f"  python3 scripts/sincronizar_kb.py --kb KB_ID --ds DS_ID --bucket {bucket} --apply --solo ARCHIVO.pdf"]
    L += ["", "Este aviso no cambia nada por si solo: documents/ y la Knowledge Base no se tocan sin aprobacion."]
    return "\n".join(L)


def emitir_metricas(resumen, total, incompleto):
    errores = sum(resumen.get(k, 0) for k in ("error_fuente", "descarga_incompleta", "revisar_a_mano"))
    m = {"DocsRevisados": total, "DocsCambiados": resumen.get("cambiado", 0),
         "DocsPosibleCambio": resumen.get("posible_cambio", 0), "FuentesConError": errores,
         "RevisionIncompleta": 1 if incompleto else 0}
    print(json.dumps({"_aws": {"Timestamp": int(time.time() * 1000),
                               "CloudWatchMetrics": [{"Namespace": "CopilotoG9", "Dimensions": [["Servicio"]],
                                                      "Metrics": [{"Name": n, "Unit": "Count"} for n in m]}]},
                      "Servicio": "vigilante", **m}))


def lambda_handler(event, context):
    if not BUCKET:
        raise RuntimeError("Falta la variable BUCKET_DOCS")
    evento = event if isinstance(event, dict) else {}
    solo = evento.get("solo") or None
    forzar_aviso = bool(evento.get("avisar"))
    s3, sns = clientes()

    def debe_parar():
        return context is not None and context.get_remaining_time_in_millis() < MARGEN_MS

    informe = vd.revisar(s3, BUCKET, PREFIJO, solo=solo, pausa=PAUSA_S, debe_parar=debe_parar)
    resumen = resumir(informe)
    incompleto = resumen.get("sin_revisar", 0) > 0
    emitir_metricas(resumen, len(informe), incompleto)

    actuales = firmas(informe)
    previo = None if solo else leer_json(s3, BUCKET, CLAVE_ESTADO)
    anteriores = set((previo or {}).get("hallazgos", []))
    nuevos = [f for f in actuales if f not in anteriores]
    hay_aviso = (forzar_aviso or (AVISAR_SIEMPRE and not solo) or bool(nuevos) or incompleto) and bool(TEMA_ARN)

    notificado = False
    if hay_aviso:
        n = len([f for f in actuales])
        asunto = (f"PoliCopiloto: {n} documento(s) con cambios por revisar" if n
                  else "PoliCopiloto: revision de documentos (sin cambios)")
        sns.publish(TopicArn=TEMA_ARN, Subject=asunto[:99],
                    Message=construir_mensaje(informe, resumen, BUCKET, incompleto))
        notificado = True

    ahora = int(time.time())
    if not solo:
        guardar_json(s3, BUCKET, CLAVE_REPORTE, {"revisado_en": ahora, "resumen": resumen, "documentos": informe})
        # Si la corrida quedo incompleta no se actualiza el estado: la siguiente vuelve a avisar lo pendiente.
        if not incompleto:
            guardar_json(s3, BUCKET, CLAVE_ESTADO, {"revisado_en": ahora, "hallazgos": actuales})
    return {"resumen": resumen, "nuevos": nuevos, "notificado": notificado, "incompleto": incompleto,
            "estado_actualizado": bool(not solo and not incompleto)}
