#!/usr/bin/env python3
"""Sincroniza los PDF del bucket de documentos con la Knowledge Base, documento por documento.

Por que asi y no con un Sync en bloque: un Sync masivo puede topar con el limite de Titan Text Embeddings V2
(60 solicitudes por minuto) y dejar paginas sin vectores aunque el trabajo figure COMPLETE. Aqui se ingiere
un documento a la vez, con pausa y reintentos, y se espera su estado antes de pasar al siguiente.

Es idempotente: un manifiesto en S3 (_sync/manifest.json) recuerda el ETag de cada PDF y de su .metadata.json ya
indexados; solo se reingiere lo nuevo, lo modificado o lo que la KB no reporta como INDEXED.

Uso (CloudShell, us-east-2). Por defecto NO cambia nada (muestra el plan):
  python3 scripts/sincronizar_kb.py --kb ID_KB_REF --ds ID_DS --bucket BUCKET_DOCS
  python3 scripts/sincronizar_kb.py ... --apply                 # ejecuta
  python3 scripts/sincronizar_kb.py ... --apply --solo reglamento   # solo claves que contengan el texto
  python3 scripts/sincronizar_kb.py ... --apply --forzar        # reingiere todo
  python3 scripts/sincronizar_kb.py ... --adoptar --apply       # PRIMERA VEZ: registra como al dia lo que la KB ya
                                                                # reporta INDEXED, sin reingerir nada
Despues de una ingesta grande conviene correr la auditoria de cobertura de paginas (auditar_reindexar_policopiloto.py).
"""
import argparse, hashlib, json, sys, time

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

MANIFIESTO = "_sync/manifest.json"
REINTENTABLES = {"ThrottlingException", "ServiceQuotaExceededException", "InternalServerException", "ConflictException"}
FINALES_OK = {"INDEXED"}
FINALES_MAL = {"FAILED", "METADATA_UPDATE_FAILED", "IGNORED", "PARTIALLY_INDEXED", "METADATA_PARTIALLY_INDEXED"}


def listar_pdfs(s3, bucket, prefijo):
    """Devuelve {clave_pdf: {etag, tam, meta_clave, meta_etag}} para los PDF bajo el prefijo."""
    objetos = {}
    pag = s3.get_paginator("list_objects_v2")
    for p in pag.paginate(Bucket=bucket, Prefix=prefijo):
        for o in p.get("Contents", []):
            objetos[o["Key"]] = o
    docs = {}
    for k, o in objetos.items():
        if k.lower().endswith(".pdf"):
            m = objetos.get(k + ".metadata.json")
            docs[k] = {"etag": o["ETag"].strip('"'), "tam": o["Size"],
                       "meta_clave": k + ".metadata.json" if m else None,
                       "meta_etag": m["ETag"].strip('"') if m else None}
    return docs


def leer_manifiesto(s3, bucket):
    try:
        return json.loads(s3.get_object(Bucket=bucket, Key=MANIFIESTO)["Body"].read())
    except ClientError as e:
        if e.response["Error"]["Code"] in ("NoSuchKey", "404"):
            return {}
        raise


def guardar_manifiesto(s3, bucket, manifiesto):
    s3.put_object(Bucket=bucket, Key=MANIFIESTO, Body=json.dumps(manifiesto, indent=1, sort_keys=True).encode(),
                  ContentType="application/json", ServerSideEncryption="AES256")


def estados_en_kb(agent, kb, ds, bucket, claves):
    """Estado de cada documento en la KB (lotes de 10). Lo que la KB no conoce queda como NOT_FOUND."""
    out = {}
    for i in range(0, len(claves), 10):
        lote = claves[i:i + 10]
        r = agent.get_knowledge_base_documents(
            knowledgeBaseId=kb, dataSourceId=ds,
            documentIdentifiers=[{"dataSourceType": "S3", "s3": {"uri": f"s3://{bucket}/{k}"}} for k in lote])
        for d in r.get("documentDetails", []):
            uri = d["identifier"].get("s3", {}).get("uri", "")
            out[uri.removeprefix(f"s3://{bucket}/")] = (d["status"], d.get("statusReason", ""))
    return out


def planificar(docs, manifiesto, estados, forzar=False, solo=None):
    """Lista de (clave, motivo) a ingerir. Puro, sin llamadas a AWS."""
    plan = []
    for k in sorted(docs):
        if solo and solo.lower() not in k.lower():
            continue
        d, previo = docs[k], manifiesto.get(k)
        estado = estados.get(k, ("NOT_FOUND", ""))[0]
        if forzar:
            motivo = "forzado"
        elif previo is None:
            motivo = "nuevo" if estado == "NOT_FOUND" else f"sin manifiesto (KB: {estado})"
        elif previo.get("etag") != d["etag"] or previo.get("meta_etag") != d["meta_etag"]:
            motivo = "modificado"
        elif estado not in FINALES_OK:
            motivo = f"la KB reporta {estado}"
        else:
            continue
        plan.append((k, motivo))
    return plan


def adoptables(docs, plan, estados):
    """Documentos que la KB ya reporta INDEXED y no tienen manifiesto: se registran sin reingerir. Puro."""
    return [k for k, motivo in plan
            if motivo.startswith("sin manifiesto") and estados.get(k, ("NOT_FOUND", ""))[0] in FINALES_OK]


def ingerir(agent, kb, ds, bucket, clave, doc, espera=900):
    """Ingiere un documento y espera su estado final. Devuelve (estado, motivo)."""
    documento = {"content": {"dataSourceType": "S3", "s3": {"s3Location": {"uri": f"s3://{bucket}/{clave}"}}}}
    if doc["meta_clave"]:
        documento["metadata"] = {"type": "S3_LOCATION", "s3Location": {"uri": f"s3://{bucket}/{doc['meta_clave']}"}}
    token = hashlib.sha256(f"{clave}{doc['etag']}{doc['meta_etag']}{time.time()}".encode()).hexdigest()[:48]
    for intento in range(8):
        try:
            agent.ingest_knowledge_base_documents(knowledgeBaseId=kb, dataSourceId=ds, clientToken=token, documents=[documento])
            break
        except ClientError as e:
            if e.response["Error"]["Code"] not in REINTENTABLES or intento == 7:
                raise
            time.sleep(min(60, 5 * 2 ** intento))
    limite = time.time() + espera
    ultimo = ("PENDING", "")
    while time.time() < limite:
        time.sleep(5)
        r = agent.get_knowledge_base_documents(knowledgeBaseId=kb, dataSourceId=ds,
                                               documentIdentifiers=[{"dataSourceType": "S3", "s3": {"uri": f"s3://{bucket}/{clave}"}}])
        det = r.get("documentDetails", [])
        if det:
            ultimo = (det[0]["status"], det[0].get("statusReason", ""))
            if ultimo[0] in FINALES_OK or ultimo[0] in FINALES_MAL:
                return ultimo
    return ("TIEMPO_AGOTADO", f"ultimo estado {ultimo[0]}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--kb", required=True)
    ap.add_argument("--ds", required=True)
    ap.add_argument("--bucket", required=True)
    ap.add_argument("--prefijo", default="documents/")
    ap.add_argument("--region", default="us-east-2")
    ap.add_argument("--apply", action="store_true", help="ejecuta; sin esto solo muestra el plan")
    ap.add_argument("--forzar", action="store_true")
    ap.add_argument("--adoptar", action="store_true", help="registra en el manifiesto lo ya INDEXED sin reingerir (con --apply)")
    ap.add_argument("--solo", default=None)
    ap.add_argument("--pausa", type=float, default=10, help="segundos entre documentos (respeta 60 req/min de Titan)")
    ap.add_argument("--salida", default="sincronizacion_kb.json")
    a = ap.parse_args()

    cfg = Config(retries={"max_attempts": 10, "mode": "standard"})
    s3 = boto3.client("s3", region_name=a.region, config=cfg)
    agent = boto3.client("bedrock-agent", region_name=a.region, config=cfg)

    docs = listar_pdfs(s3, a.bucket, a.prefijo)
    if not docs:
        sys.exit(f"No hay PDF en s3://{a.bucket}/{a.prefijo}")
    manifiesto = leer_manifiesto(s3, a.bucket)
    estados = estados_en_kb(agent, a.kb, a.ds, a.bucket, sorted(docs))
    plan = planificar(docs, manifiesto, estados, a.forzar, a.solo)

    print(f"{len(docs)} PDF en el bucket; {len(plan)} por ingerir")
    for k, motivo in plan:
        print(f"  - {k}  [{motivo}]")
    sin_meta = [k for k, d in docs.items() if not d["meta_clave"]]
    if sin_meta:
        print(f"Aviso: {len(sin_meta)} PDF sin .metadata.json (se indexan sin metadatos): {sin_meta[:3]}...")
    if a.adoptar:
        lista = adoptables(docs, plan, estados)
        print(f"\n--adoptar: {len(lista)} documentos ya INDEXED se registrarian sin reingerir.")
        if not a.apply:
            print("Solo vista previa. Agrega --apply para escribir el manifiesto.")
            return
        for k in lista:
            manifiesto[k] = {"etag": docs[k]["etag"], "meta_etag": docs[k]["meta_etag"],
                             "indexado_en": int(time.time()), "adoptado": True}
        guardar_manifiesto(s3, a.bucket, manifiesto)
        print(f"Manifiesto guardado en s3://{a.bucket}/{MANIFIESTO}. No se reingirio nada.")
        print("Nota: INDEXED no garantiza que todas las paginas tengan vectores; eso lo verifica la auditoria de cobertura.")
        return
    if not a.apply:
        print("\nSolo plan. Agrega --apply para ejecutar.")
        print("Primera vez con todo ya indexado: usa --adoptar (y --apply) en vez de reingerir todo.")
        return
    if not plan:
        print("Nada que hacer: todo esta al dia.")
        return

    resultados, mal = [], 0
    for n, (k, motivo) in enumerate(plan, 1):
        t0 = time.time()
        try:
            estado, razon = ingerir(agent, a.kb, a.ds, a.bucket, k, docs[k])
        except Exception as e:
            estado, razon = "ERROR", type(e).__name__
        ok = estado in FINALES_OK
        if ok:
            manifiesto[k] = {"etag": docs[k]["etag"], "meta_etag": docs[k]["meta_etag"], "indexado_en": int(time.time())}
            guardar_manifiesto(s3, a.bucket, manifiesto)  # punto de control tras cada documento
        mal += (not ok)
        resultados.append({"clave": k, "motivo": motivo, "estado": estado, "razon": razon, "segundos": round(time.time() - t0)})
        print(f"[{n}/{len(plan)}] {'OK ' if ok else 'MAL'} {estado:12s} {k} {razon}")
        if n < len(plan):
            time.sleep(a.pausa)
    json.dump({"resultados": resultados}, open(a.salida, "w", encoding="utf8"), ensure_ascii=False, indent=1)
    print(f"\n{len(plan) - mal} correctos, {mal} con problemas. Detalle en {a.salida}")
    if mal:
        print("Reintenta solo los fallidos con --solo, y revisa statusReason en el detalle.")
    sys.exit(1 if mal else 0)


if __name__ == "__main__":
    main()
