"""Lectura de secretos sin dejarlos en variables de entorno.

Orden: 1) variable de entorno directa (pruebas locales y despliegue anterior);
       2) AWS Secrets Manager, usando SECRETO_ARN (JSON con las claves "token" y "webhook_secret").
El valor se guarda en memoria durante la vida del contenedor y nunca se imprime.
"""
import json
import os

_cache = None


def leer_secreto(var_directa, clave):
    valor = os.environ.get(var_directa)
    if valor:
        return valor
    arn = os.environ.get("SECRETO_ARN")
    if not arn:
        raise KeyError(f"falta {var_directa} o SECRETO_ARN")
    global _cache
    for intento in (0, 1):
        if _cache is None:
            import boto3
            r = boto3.client("secretsmanager").get_secret_value(SecretId=arn)
            _cache = json.loads(r["SecretString"])
        valor = _cache.get(clave)
        if valor and not str(valor).startswith("REEMPLAZAR"):
            return valor
        _cache = None  # puede haberse actualizado el secreto; se relee una sola vez
    raise KeyError(f"el secreto no tiene un valor valido para '{clave}'")
