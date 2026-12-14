#!/usr/bin/env python3
"""Crea la Knowledge Base propia de la pila: vector bucket + indice de S3 Vectors, rol de Bedrock, KB y origen de datos
que apunta al bucket de documentos de la pila. Es idempotente: lo que ya existe se reutiliza, solo se crea lo que falta.

Por defecto NO cambia nada: muestra el diseno y que existe o falta (solo lecturas). Con --apply lo crea.

  python3 scripts/crear_kb.py                                   # plan con valores por defecto (o --copiar-de ID_KB para replicar otra KB)
  python3 scripts/crear_kb.py --apply                           # crea
  python3 scripts/crear_kb.py --sin-copia --apply               # cuenta nueva: valores por defecto documentados
  python3 scripts/crear_kb.py --bucket OTRO_BUCKET --apply      # sin leer la pila de CloudFormation

Con --copiar-de ID_KB se lee la KB existente y se replica lo que afecta la recuperacion:
modelo y dimensiones de embeddings, metrica y claves no filtrables del indice, fragmentacion (chunking), analisis
(parsing), politica de borrado y prefijos incluidos. Asi la KB nueva se comporta igual que la actual.

Permisos del rol de Bedrock (minimos): invocar el modelo de embeddings, listar el bucket y leer solo el prefijo
indexado, y las cinco acciones de S3 Vectors sobre ESE indice. Al terminar, la confianza del rol queda limitada
a esta KB. Este script NO ingiere documentos: eso lo hace sincronizar_kb.py.
"""
import argparse
import json
import re
import sys
import time

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

ACCIONES_S3VECTORS = ["s3vectors:PutVectors", "s3vectors:GetVectors", "s3vectors:DeleteVectors",
                      "s3vectors:QueryVectors", "s3vectors:GetIndex"]
POR_DEFECTO = {
    "embedding": "amazon.titan-embed-text-v2:0",
    "dimension": 1024, "metrica": "cosine", "tipo": "float32",
    "no_filtrables": ["AMAZON_BEDROCK_TEXT", "AMAZON_BEDROCK_METADATA"],   # como en el tutorial de AWS para S3 Vectors
    "borrado": "DELETE", "prefijos": ["documents/"],
}
_CFG = Config(retries={"max_attempts": 8, "mode": "standard"})


def cliente(nombre, region):
    return boto3.client(nombre, region_name=region, config=_CFG)


def falta(e):
    """True si el error de AWS significa 'no existe'."""
    c = e.response.get("Error", {}).get("Code", "")
    return "NotFound" in c or c in ("NoSuchEntity", "404")


# ---------- lectura de la KB de origen ----------
def leer_origen(ba, s3v, kb_id, ds_id=None):
    """Lee la configuracion que hay que replicar. Solo lecturas."""
    kb = ba.get_knowledge_base(knowledgeBaseId=kb_id)["knowledgeBase"]
    cfg = kb["knowledgeBaseConfiguration"]
    alm = kb["storageConfiguration"]
    if cfg.get("type") != "VECTOR" or alm.get("type") != "S3_VECTORS":
        raise SystemExit(f"La KB {kb_id} no es VECTOR con S3 Vectors; usa --sin-copia o revisa el ID.")
    sv = alm["s3VectorsConfiguration"]
    if sv.get("indexArn"):
        indice = s3v.get_index(indexArn=sv["indexArn"])["index"]
    else:
        nombre_bucket = sv["vectorBucketArn"].split("/")[-1]
        indice = s3v.get_index(vectorBucketName=nombre_bucket, indexName=sv["indexName"])["index"]
    resumenes = []
    token = None
    while True:
        r = ba.list_data_sources(knowledgeBaseId=kb_id, **({"nextToken": token} if token else {}))
        resumenes += r["dataSourceSummaries"]
        token = r.get("nextToken")
        if not token:
            break
    if ds_id:
        resumenes = [d for d in resumenes if d["dataSourceId"] == ds_id]
    if not resumenes:
        raise SystemExit(f"No encontre el origen de datos en {kb_id}. Pasa --ds-origen.")
    ds = ba.get_data_source(knowledgeBaseId=kb_id, dataSourceId=resumenes[0]["dataSourceId"])["dataSource"]
    s3c = ds["dataSourceConfiguration"].get("s3Configuration", {})
    return {
        "kb_id": kb_id, "vector_cfg": cfg["vectorKnowledgeBaseConfiguration"],
        "dimension": indice["dimension"], "metrica": indice["distanceMetric"], "tipo": indice["dataType"],
        "metadata_cfg": indice.get("metadataConfiguration") or {},
        "ingesta": ds.get("vectorIngestionConfiguration") or {},
        "borrado": ds.get("dataDeletionPolicy") or POR_DEFECTO["borrado"],
        "prefijos": s3c.get("inclusionPrefixes") or POR_DEFECTO["prefijos"],
    }


# ---------- diseno (funcion pura) ----------
def construir_diseno(origen, prefijo, cuenta, region, bucket_docs, prefijos=None):
    nombre_vec = f"{prefijo}-vectores-{cuenta}-{region}"
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", nombre_vec):
        raise SystemExit(f"Nombre de vector bucket invalido: {nombre_vec} (3-63, minusculas, numeros y guiones)")
    if origen:
        vector_cfg = json.loads(json.dumps(origen["vector_cfg"]))
        meta_cfg = json.loads(json.dumps(origen["metadata_cfg"]))
        d = dict(dimension=origen["dimension"], metrica=origen["metrica"], tipo=origen["tipo"], ingesta=origen["ingesta"],
                 borrado=origen["borrado"], prefijos=prefijos or origen["prefijos"], copiado_de=origen["kb_id"])
    else:
        vector_cfg = {"embeddingModelArn": f"arn:aws:bedrock:{region}::foundation-model/{POR_DEFECTO['embedding']}"}
        meta_cfg = {"nonFilterableMetadataKeys": list(POR_DEFECTO["no_filtrables"])}
        d = dict(dimension=POR_DEFECTO["dimension"], metrica=POR_DEFECTO["metrica"], tipo=POR_DEFECTO["tipo"], ingesta={},
                 borrado=POR_DEFECTO["borrado"], prefijos=prefijos or list(POR_DEFECTO["prefijos"]), copiado_de=None)
    d.update(vector_bucket=nombre_vec, indice="kb-index", rol=f"{prefijo}-kb-bedrock", kb_nombre=f"{prefijo}-kb",
             ds_nombre=f"{prefijo}-docs-ds", bucket_docs=bucket_docs, vector_cfg=vector_cfg, metadata_cfg=meta_cfg,
             embedding_arn=vector_cfg["embeddingModelArn"], cuenta=cuenta, region=region)
    return d


def politicas_rol(d, kb_id=None):
    """(confianza, permisos) del rol de Bedrock. La confianza se limita a la KB cuando ya existe."""
    origen_kb = f"arn:aws:bedrock:{d['region']}:{d['cuenta']}:knowledge-base/{kb_id or '*'}"
    confianza = {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Principal": {"Service": "bedrock.amazonaws.com"}, "Action": "sts:AssumeRole",
        "Condition": {"StringEquals": {"aws:SourceAccount": d["cuenta"]}, "ArnLike": {"aws:SourceArn": origen_kb}}}]}
    indice_arn = f"arn:aws:s3vectors:{d['region']}:{d['cuenta']}:bucket/{d['vector_bucket']}/index/{d['indice']}"
    permisos = {"Version": "2012-10-17", "Statement": [
        {"Sid": "Embeddings", "Effect": "Allow", "Action": "bedrock:InvokeModel", "Resource": d["embedding_arn"]},
        {"Sid": "ListarDocumentos", "Effect": "Allow", "Action": "s3:ListBucket",
         "Resource": f"arn:aws:s3:::{d['bucket_docs']}",
         "Condition": {"StringEquals": {"aws:ResourceAccount": d["cuenta"]}}},
        {"Sid": "LeerDocumentos", "Effect": "Allow", "Action": "s3:GetObject",
         "Resource": [f"arn:aws:s3:::{d['bucket_docs']}/{p}*" for p in d["prefijos"]],
         "Condition": {"StringEquals": {"aws:ResourceAccount": d["cuenta"]}}},
        {"Sid": "Vectores", "Effect": "Allow", "Action": ACCIONES_S3VECTORS, "Resource": indice_arn}]}
    return confianza, permisos


# ---------- pasos ----------
def paso_vector_bucket(s3v, d, aplicar):
    try:
        arn = s3v.get_vector_bucket(vectorBucketName=d["vector_bucket"])["vectorBucket"]["vectorBucketArn"]
        return arn, "existe"
    except ClientError as e:
        if not falta(e):
            raise
    if not aplicar:
        return f"arn:aws:s3vectors:{d['region']}:{d['cuenta']}:bucket/{d['vector_bucket']}", "se creara"
    arn = s3v.create_vector_bucket(vectorBucketName=d["vector_bucket"],
                                   encryptionConfiguration={"sseType": "AES256"})["vectorBucketArn"]
    return arn, "creado"


def paso_indice(s3v, d, aplicar, existe_bucket):
    arn_previsto = f"arn:aws:s3vectors:{d['region']}:{d['cuenta']}:bucket/{d['vector_bucket']}/index/{d['indice']}"
    if existe_bucket:
        try:
            idx = s3v.get_index(vectorBucketName=d["vector_bucket"], indexName=d["indice"])["index"]
            if idx["dimension"] != d["dimension"] or idx["distanceMetric"] != d["metrica"]:
                raise SystemExit(f"El indice {d['indice']} ya existe con dimension {idx['dimension']} y metrica "
                                 f"{idx['distanceMetric']}; no coincide con lo esperado. No se toca.")
            return idx["indexArn"], "existe"
        except ClientError as e:
            if not falta(e):
                raise
    if not aplicar:
        return arn_previsto, "se creara"
    args = dict(vectorBucketName=d["vector_bucket"], indexName=d["indice"], dataType=d["tipo"],
                dimension=d["dimension"], distanceMetric=d["metrica"])
    if d["metadata_cfg"]:
        args["metadataConfiguration"] = d["metadata_cfg"]
    return s3v.create_index(**args)["indexArn"], "creado"


def paso_rol(iam, d, aplicar, kb_id=None):
    confianza, permisos = politicas_rol(d, kb_id)
    try:
        arn = iam.get_role(RoleName=d["rol"])["Role"]["Arn"]
        estado = "existe"
    except ClientError as e:
        if not falta(e):
            raise
        arn = f"arn:aws:iam::{d['cuenta']}:role/{d['rol']}"
        estado = "se creara"
    if not aplicar:
        return arn, estado, False
    nuevo = estado != "existe"
    if nuevo:
        arn = iam.create_role(RoleName=d["rol"], AssumeRolePolicyDocument=json.dumps(confianza),
                              Description="Rol de Bedrock para la Knowledge Base de PoliCopiloto (creado por crear_kb.py)")["Role"]["Arn"]
        estado = "creado"
    else:
        iam.update_assume_role_policy(RoleName=d["rol"], PolicyDocument=json.dumps(confianza))
    iam.put_role_policy(RoleName=d["rol"], PolicyName="acceso-kb", PolicyDocument=json.dumps(permisos))
    return arn, estado, nuevo


def buscar_kb(ba, nombre):
    token = None
    while True:
        r = ba.list_knowledge_bases(**({"nextToken": token} if token else {}))
        for k in r["knowledgeBaseSummaries"]:
            if k["name"] == nombre:
                return k["knowledgeBaseId"]
        token = r.get("nextToken")
        if not token:
            return None


def esperar_kb(ba, kb_id, tope_s=300):
    t0 = time.time()
    while True:
        kb = ba.get_knowledge_base(knowledgeBaseId=kb_id)["knowledgeBase"]
        if kb["status"] == "ACTIVE":
            return
        if kb["status"] in ("FAILED", "DELETING", "DELETE_UNSUCCESSFUL"):
            raise SystemExit(f"La KB quedo en {kb['status']}: {kb.get('failureReasons')}")
        if time.time() - t0 > tope_s:
            raise SystemExit("La KB tarda demasiado en quedar ACTIVE; revisala en la consola.")
        time.sleep(5)


def crear_kb(ba, d, rol_arn, indice_arn, vector_bucket_arn, rol_nuevo):
    args = dict(name=d["kb_nombre"], roleArn=rol_arn,
                description="Knowledge Base de la pila PoliCopiloto (crear_kb.py)",
                knowledgeBaseConfiguration={"type": "VECTOR", "vectorKnowledgeBaseConfiguration": d["vector_cfg"]},
                storageConfiguration={"type": "S3_VECTORS", "s3VectorsConfiguration": {"indexArn": indice_arn}})
    # un rol recien creado tarda en propagarse; Bedrock lo reporta como un error de validacion
    for intento in range(8):
        try:
            return ba.create_knowledge_base(**args)["knowledgeBase"]["knowledgeBaseId"]
        except ClientError as e:
            msg = e.response["Error"].get("Message", "").lower()
            if e.response["Error"]["Code"] == "ValidationException" and rol_nuevo and intento < 7 and \
                    any(x in msg for x in ("role", "assume", "permission", "not authorized")):
                time.sleep(10)
                continue
            raise


def buscar_ds(ba, kb_id, nombre):
    token = None
    while True:
        r = ba.list_data_sources(knowledgeBaseId=kb_id, **({"nextToken": token} if token else {}))
        for x in r["dataSourceSummaries"]:
            if x["name"] == nombre:
                return x["dataSourceId"]
        token = r.get("nextToken")
        if not token:
            return None


def crear_ds(ba, d, kb_id):
    args = dict(knowledgeBaseId=kb_id, name=d["ds_nombre"], dataDeletionPolicy=d["borrado"],
                dataSourceConfiguration={"type": "S3", "s3Configuration": {
                    "bucketArn": f"arn:aws:s3:::{d['bucket_docs']}", "inclusionPrefixes": d["prefijos"]}})
    if d["ingesta"]:
        args["vectorIngestionConfiguration"] = d["ingesta"]
    return ba.create_data_source(**args)["dataSource"]["dataSourceId"]


def bucket_de_pila(cfn, pila):
    try:
        salidas = cfn.describe_stacks(StackName=pila)["Stacks"][0].get("Outputs", [])
    except ClientError as e:
        raise SystemExit(f"No pude leer la pila {pila}: {e.response['Error']['Message']}. Usa --bucket.")
    for o in salidas:
        if o["OutputKey"] == "BucketDocs":
            return o["OutputValue"]
    raise SystemExit(f"La pila {pila} no tiene la salida BucketDocs. Usa --bucket.")


def ejecutar(clientes, a):
    ba, s3v, iam, sts, cfn = (clientes[k] for k in ("ba", "s3v", "iam", "sts", "cfn"))
    cuenta = sts.get_caller_identity()["Account"]
    bucket = a.bucket or bucket_de_pila(cfn, a.pila)
    origen = None if (a.sin_copia or not a.copiar_de) else leer_origen(ba, s3v, a.copiar_de, a.ds_origen)
    d = construir_diseno(origen, a.prefijo, cuenta, a.region, bucket, a.prefijos)
    print(f"Modo: {'APLICAR' if a.apply else 'solo plan (no se cambia nada)'}")
    print(f"Configuracion {'copiada de ' + d['copiado_de'] if d['copiado_de'] else 'por defecto (sin copia)'}: "
          f"embeddings {d['embedding_arn'].split('/')[-1]}, {d['dimension']} dim, {d['metrica']}, {d['tipo']}")
    print(f"  claves no filtrables: {d['metadata_cfg'].get('nonFilterableMetadataKeys', [])}")
    print(f"  fragmentacion y analisis: {json.dumps(d['ingesta']) if d['ingesta'] else 'por defecto de Bedrock'}")
    print(f"  origen de datos: s3://{d['bucket_docs']}/ prefijos {d['prefijos']}, borrado {d['borrado']}\n")

    vb_arn, e1 = paso_vector_bucket(s3v, d, a.apply)
    idx_arn, e2 = paso_indice(s3v, d, a.apply, e1 == "existe")
    kb_id = buscar_kb(ba, d["kb_nombre"])
    ds_id = buscar_ds(ba, kb_id, d["ds_nombre"]) if kb_id else None
    rol_arn, e3, rol_nuevo = paso_rol(iam, d, a.apply, kb_id)
    e4 = "existe" if kb_id else "se creara"
    e5 = "existe" if ds_id else "se creara"
    if a.apply:
        if rol_nuevo:
            time.sleep(a.espera_rol)
        if not kb_id:
            kb_id = crear_kb(ba, d, rol_arn, idx_arn, vb_arn, rol_nuevo)
            e4 = "creado"
            esperar_kb(ba, kb_id)
            paso_rol(iam, d, True, kb_id)   # limita la confianza del rol a esta KB
        else:
            esperar_kb(ba, kb_id)
        if not ds_id:
            ds_id = crear_ds(ba, d, kb_id)
            e5 = "creado"
    filas = [("Vector bucket", d["vector_bucket"], e1), ("Indice", d["indice"], e2), ("Rol de Bedrock", d["rol"], e3),
             ("Knowledge Base", kb_id or d["kb_nombre"], e4), ("Origen de datos", ds_id or d["ds_nombre"], e5)]
    for n, v, e in filas:
        print(f"  {n:16s} {v:55s} {e}")
    if not a.apply:
        print("\nSolo plan. Agrega --apply para crear lo que falta.")
        return None
    resultado = {"kb_id": kb_id, "ds_id": ds_id, "bucket_docs": d["bucket_docs"], "indice_arn": idx_arn,
                 "rol_arn": rol_arn, "region": d["region"]}
    json.dump(resultado, open(a.salida, "w", encoding="utf8"), indent=1)
    print(f"\nListo. IDs guardados en {a.salida}.")
    print("Siguiente:")
    print(f"  1. Copiar los PDF:  aws s3 sync s3://ORIGEN/documents/ s3://{d['bucket_docs']}/documents/")
    print(f"  2. Indexar:         python3 scripts/sincronizar_kb.py --kb {kb_id} --ds {ds_id} --bucket {d['bucket_docs']} --apply")
    return resultado


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="crea lo que falte; sin esto solo muestra el plan")
    ap.add_argument("--pila", default="policopiloto-sam", help="pila de CloudFormation de la que se lee BucketDocs")
    ap.add_argument("--bucket", default=None, help="bucket de documentos (omite leer la pila)")
    ap.add_argument("--prefijo", default="policopiloto-sam", help="prefijo de los nombres de los recursos nuevos")
    ap.add_argument("--copiar-de", default=None, help="ID de una KB existente cuya configuracion se replica (opcional; sin esto se usan los valores por defecto)")
    ap.add_argument("--ds-origen", default=None, help="ID del origen de datos a replicar (por defecto el primero)")
    ap.add_argument("--sin-copia", action="store_true", help="no leer ninguna KB; usar valores por defecto")
    ap.add_argument("--prefijos", nargs="+", default=None, help="prefijos S3 a indexar (por defecto los de la KB de origen)")
    ap.add_argument("--region", default="us-east-2")
    ap.add_argument("--espera-rol", type=int, default=15, help="segundos de espera tras crear el rol")
    ap.add_argument("--salida", default="kb_sam.json")
    a = ap.parse_args()
    clientes = {"ba": cliente("bedrock-agent", a.region), "s3v": cliente("s3vectors", a.region),
                "iam": cliente("iam", a.region), "sts": cliente("sts", a.region), "cfn": cliente("cloudformation", a.region)}
    try:
        ejecutar(clientes, a)
    except ClientError as e:
        c = e.response["Error"]
        print(f"\nAWS rechazo la operacion ({c.get('Code')}): {c.get('Message')}", file=sys.stderr)
        if c.get("Code") in ("AccessDenied", "AccessDeniedException", "UnauthorizedOperation"):
            print("Es un tema de permisos de tu usuario (IAM, S3 Vectors o Bedrock). Revisa tambien si hay un limite de gasto "
                  "o de plan (AWS Settings > Billing).", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
