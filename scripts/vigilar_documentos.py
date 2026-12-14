#!/usr/bin/env python3
"""Detecta si los documentos oficiales cambiaron en su fuente, sin indexar nada.

Para cada PDF del bucket con .metadata.json que traiga `official_url`, descarga la fuente y compara su SHA-256 con
el del PDF guardado en S3. Si difiere, deja la version nueva en `incoming/` (zona de espera que NO se indexa) y la
anota en un reporte. Una persona revisa y aprueba; solo entonces pasa a `documents/` (la version anterior se archiva
en `archive/<fecha>/`) y se corre sincronizar_kb.py.

  python3 scripts/vigilar_documentos.py --bucket BUCKET_DOCS                 # revisa y deja cambios en incoming/
  python3 scripts/vigilar_documentos.py --bucket BUCKET_DOCS --aprobar documents/cat/x.pdf   # promueve a documents/
  python3 scripts/vigilar_documentos.py --bucket BUCKET_DOCS --descartar documents/cat/x.pdf # borra la copia en espera

Si la descarga llega cortada, se usa un HEAD como alerta secundaria: tamano declarado por el servidor frente al guardado
(estados probable_al_dia o posible_cambio). Nunca se guarda en incoming/ un PDF incompleto.

Limites a tener en cuenta:
- Solo ve cambios en URLs que entregan un PDF directo. Si la URL es una pagina web, queda como "revisar a mano".
- No descubre documentos totalmente nuevos: eso requiere una lista de fuentes que alguien mantenga.
- Un cambio de bytes no siempre es un cambio de contenido (metadatos del PDF); por eso hay aprobacion humana.
"""
import argparse, hashlib, json, sys, time, urllib.request, urllib.error
from urllib.parse import urlparse

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

MAX_BYTES = 60 * 1024 * 1024


class IncompleteDownload(Exception):
    pass
AGENTE = "Mozilla/5.0 (compatible; PoliCopilotoVigilante/1.0)"


def sha256_s3(s3, bucket, clave):
    h = hashlib.sha256()
    cuerpo = s3.get_object(Bucket=bucket, Key=clave)["Body"]
    for bloque in iter(lambda: cuerpo.read(1 << 20), b""):
        h.update(bloque)
    return h.hexdigest()


def descargar_una_vez(url, tiempo=45):
    req = urllib.request.Request(url, headers={"User-Agent": AGENTE, "Accept": "application/pdf,*/*"})
    with urllib.request.urlopen(req, timeout=tiempo) as r:
        datos = r.read(MAX_BYTES + 1)
        tipo = r.headers.get("Content-Type", "")
        esperado = r.headers.get("Content-Length")
    if len(datos) > MAX_BYTES:
        raise ValueError("el archivo supera el limite de 60 MB")
    if esperado and esperado.isdigit() and int(esperado) != len(datos):
        raise IncompleteDownload(f"llegaron {len(datos)} de {esperado} bytes")
    return datos, tipo


def descargar(url, tiempo=45, esperas=(4, 15, 30)):
    """Devuelve (bytes, content_type). Solo http(s). Reintenta con esperas crecientes ante 429, 5xx y cortes de red
    (fallos transitorios). Siempre se identifica como el vigilante; no intenta eludir bloqueos del servidor."""
    if urlparse(url).scheme not in ("http", "https"):
        raise ValueError("la URL no es http(s)")
    ultimo = None
    for intento in range(len(esperas) + 1):
        try:
            return descargar_una_vez(url, tiempo)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504):
                raise
            ultimo = e
        except IncompleteDownload as e:
            ultimo = e
            if intento >= 1:      # un truncado suele repetirse: un solo reintento
                break
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            ultimo = e
        if intento < len(esperas):
            time.sleep(esperas[intento])
    raise ultimo


def es_pdf(datos):
    return datos[:5] == b"%PDF-"


def cabeceras(url, tiempo=30):
    """Solo cabeceras (HEAD): tamano y fecha que declara el servidor. Sin descargar el cuerpo."""
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": AGENTE})
    with urllib.request.urlopen(req, timeout=tiempo) as r:
        cl = r.headers.get("Content-Length", "")
        return {"tam": int(cl) if cl.isdigit() else -1, "modificado": r.headers.get("Last-Modified", "")}


def respaldo_cabeceras(url, tam_local):
    """Cuando el cuerpo no se pudo bajar completo: compara el tamano declarado con el guardado.
    Devuelve (estado, detalle) o None si el servidor no da el dato. Es una alerta, no una prueba de contenido."""
    try:
        c = cabeceras(url)
    except Exception:
        return None
    if c["tam"] <= 0:
        return None
    if c["tam"] == tam_local:
        return "probable_al_dia", f"el servidor declara {c['tam']} bytes, igual al guardado (no verificado por contenido)"
    return "posible_cambio", (f"el servidor declara {c['tam']} bytes y lo guardado pesa {tam_local}; "
                              f"fecha del servidor: {c['modificado'] or 'sin dato'}. Revisar a mano")


def pdf_completo(datos):
    """Un PDF valido termina con %%EOF (puede haber unos bytes de relleno despues)."""
    return b"%%EOF" in datos[-2048:]


def comparar(sha_local, datos, tipo):
    """Clasifica el resultado de comparar la fuente con lo guardado. Puro."""
    if not es_pdf(datos):
        return "revisar_a_mano", "la URL no entrega un PDF directo (" + (tipo.split(";")[0] or "tipo desconocido") + ")"
    sha_nuevo = hashlib.sha256(datos).hexdigest()
    if sha_nuevo == sha_local:
        return "al_dia", ""
    if not pdf_completo(datos):
        return "descarga_incompleta", f"el PDF recibido ({len(datos)} bytes) no termina bien; no se guardo"
    return "cambiado", sha_nuevo


def revisar(s3, bucket, prefijo, solo=None, pausa=1.0, debe_parar=None):
    """Revisa cada PDF. `debe_parar` (opcional) es una funcion sin argumentos: si devuelve True, los PDF que faltan
    se anotan como `sin_revisar` y se termina (la Lambda lo usa para no pasarse de su tiempo maximo)."""
    informe = []
    pag = s3.get_paginator("list_objects_v2")
    claves = [o["Key"] for p in pag.paginate(Bucket=bucket, Prefix=prefijo) for o in p.get("Contents", [])]
    for k in sorted(c for c in claves if c.lower().endswith(".pdf") and (not solo or solo.lower() in c.lower())):
        if debe_parar and debe_parar():
            informe.append({"clave": k, "estado": "sin_revisar", "detalle": "se acabo el tiempo de la corrida"})
            continue
        meta_k = k + ".metadata.json"
        item = {"clave": k, "estado": "", "detalle": ""}
        if meta_k not in claves:
            item.update(estado="sin_metadatos"); informe.append(item); continue
        try:
            meta = json.loads(s3.get_object(Bucket=bucket, Key=meta_k)["Body"].read())
            attrs = meta.get("metadataAttributes", meta)
            url = attrs.get("official_url")
            if isinstance(url, list):
                url = url[0] if url else None
            item["url"] = url
            if not url:
                item.update(estado="sin_url"); informe.append(item); continue
            sha_local = sha256_s3(s3, bucket, k)
            datos, tipo = descargar(url)
            estado, extra = comparar(sha_local, datos, tipo)
            item["estado"] = estado
            if estado == "descarga_incompleta":
                item["detalle"] = extra
                r2 = respaldo_cabeceras(url, s3.head_object(Bucket=bucket, Key=k)["ContentLength"])
                if r2:
                    item["estado"], item["detalle"] = r2
            elif estado == "cambiado":
                destino = "incoming/" + k.removeprefix("documents/")
                s3.put_object(Bucket=bucket, Key=destino, Body=datos, ContentType="application/pdf", ServerSideEncryption="AES256")
                s3.put_object(Bucket=bucket, Key=destino + ".metadata.json",
                              Body=s3.get_object(Bucket=bucket, Key=meta_k)["Body"].read(),
                              ContentType="application/json", ServerSideEncryption="AES256")
                item["detalle"] = f"version nueva guardada en {destino}"
            else:
                item["detalle"] = extra
        except urllib.error.HTTPError as e:
            item.update(estado="error_fuente", detalle=f"HTTP {e.code}")
        except IncompleteDownload as e:
            item.update(estado="descarga_incompleta", detalle=str(e))
            r2 = respaldo_cabeceras(item.get("url"), s3.head_object(Bucket=bucket, Key=k)["ContentLength"])
            if r2:
                item["estado"], item["detalle"] = r2
        except Exception as e:
            item.update(estado="error_fuente", detalle=type(e).__name__)
        informe.append(item)
        print(f"{item['estado']:15s} {k}  {item['detalle']}")
        time.sleep(pausa)  # cortesia con los servidores de origen
    return informe


def aprobar(s3, bucket, clave):
    """Promueve incoming/<ruta> a documents/<ruta> (PDF y su .metadata.json).
    Antes archiva lo que reemplaza en archive/<fecha>/<ruta>, con o sin versionado en el bucket."""
    if not clave.startswith("documents/"):
        sys.exit("Pasa la clave como aparece en documents/, por ejemplo documents/becas/x.pdf")
    origen = "incoming/" + clave.removeprefix("documents/")
    for sufijo in ("", ".metadata.json"):
        try:
            s3.head_object(Bucket=bucket, Key=origen + sufijo)
        except ClientError:
            sys.exit(f"No existe {origen + sufijo} en la zona de espera. Corre primero el vigilante.")
    sello = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    archivo = f"archive/{sello}/" + clave.removeprefix("documents/")
    for sufijo in ("", ".metadata.json"):
        try:
            s3.copy_object(Bucket=bucket, Key=archivo + sufijo, CopySource={"Bucket": bucket, "Key": clave + sufijo},
                           ServerSideEncryption="AES256")
        except ClientError:
            if sufijo == "":
                sys.exit(f"No pude archivar la version actual de {clave}; no se cambio nada.")
    for sufijo in ("", ".metadata.json"):
        s3.copy_object(Bucket=bucket, Key=clave + sufijo, CopySource={"Bucket": bucket, "Key": origen + sufijo},
                       ServerSideEncryption="AES256")
    for sufijo in ("", ".metadata.json"):
        s3.delete_object(Bucket=bucket, Key=origen + sufijo)  # solo la copia en espera
    print(f"Aprobado: {clave} actualizado. La version anterior quedo en {archivo}")
    print("Siguiente: python3 scripts/sincronizar_kb.py --kb ... --ds ... --bucket", bucket, "--apply --solo", clave.split('/')[-1])


def descartar(s3, bucket, clave):
    """Borra la copia en espera (incoming/) sin tocar documents/. Para versiones que solo cambiaron en bytes."""
    origen = "incoming/" + clave.removeprefix("documents/")
    for sufijo in ("", ".metadata.json"):
        s3.delete_object(Bucket=bucket, Key=origen + sufijo)
    print(f"Descartado: {origen} (documents/ no se toco).")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bucket", required=True)
    ap.add_argument("--prefijo", default="documents/")
    ap.add_argument("--region", default="us-east-2")
    ap.add_argument("--solo", default=None)
    ap.add_argument("--aprobar", default=None, help="clave documents/... a promover desde incoming/")
    ap.add_argument("--descartar", default=None, help="clave documents/... cuya copia en incoming/ se borra")
    ap.add_argument("--salida", default="reporte_vigilante.json")
    a = ap.parse_args()
    s3 = boto3.client("s3", region_name=a.region, config=Config(retries={"max_attempts": 5, "mode": "standard"}))
    if a.aprobar:
        return aprobar(s3, a.bucket, a.aprobar)
    if a.descartar:
        return descartar(s3, a.bucket, a.descartar)
    informe = revisar(s3, a.bucket, a.prefijo, a.solo)
    resumen = {}
    for i in informe:
        resumen[i["estado"]] = resumen.get(i["estado"], 0) + 1
    json.dump({"revisado_en": int(time.time()), "resumen": resumen, "documentos": informe},
              open(a.salida, "w", encoding="utf8"), ensure_ascii=False, indent=1)
    print("\nResumen:", resumen, "| detalle en", a.salida)
    if resumen.get("cambiado"):
        print("Hay versiones nuevas en incoming/. Revisalas y aprueba una por una con --aprobar.")


if __name__ == "__main__":
    main()
