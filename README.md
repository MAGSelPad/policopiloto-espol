# PoliCopiloto ESPOL

Copiloto en Telegram que responde consultas sobre la normativa de ESPOL con texto, notas de voz e imágenes. Usa RAG sobre Amazon Bedrock: cada respuesta cita los documentos oficiales que la respaldan. Proyecto G9 (PROYECTO CIAP).

Esta guía te lleva paso a paso a levantar **tu propio bot** en tu cuenta de AWS.

## Cómo funciona

```
Telegram → API HTTP → Lambda receptor (responde 200 al instante)
                         └→ Lambda procesador (alias "live") → Knowledge Base de Bedrock → respuesta
```

| Pieza | Tecnología |
|---|---|
| Embeddings y búsqueda | Titan Text Embeddings V2 (1024 dim) + S3 Vectors |
| Respuesta | Amazon Nova 2 Lite (`us.amazon.nova-2-lite-v1:0`) |
| Voz a texto | Voxtral Small vía Bedrock + FFmpeg en una capa de Lambda |
| Estado | DynamoDB (memoria de chat, updates procesados, límite de uso) |
| Secretos | Secrets Manager (token del bot y secreto del webhook) |
| Operación | Panel y alarmas de CloudWatch, presupuesto, tema SNS |
| Vigilante | EventBridge + Lambda semanal que detecta cambios en los PDF oficiales y avisa por correo; nunca indexa por sí solo |

Seguridad incluida: límite de mensajes por persona (8/min y 150/día por defecto), validación del secreto del webhook, filtros contra inyección de prompt, permisos mínimos por Lambda, buckets privados con TLS y datos temporales con expiración.

## Requisitos

- Una cuenta de AWS y **AWS CloudShell** (ya trae `aws`, `sam`, `python3` y `git`). Todo se hace en **us-east-2**; con otra región cambia el comando `--region` y revisa que Bedrock ofrezca los modelos.
- Acceso a los modelos de Bedrock: Titan Text Embeddings V2, Amazon Nova 2 Lite y Voxtral Small (en la consola de Bedrock, sección de modelos).
- Un bot de Telegram creado con **@BotFather** (`/newbot`). Guarda el token, pero **no lo pegues en archivos, chats ni commits**.
- Los PDF que quieras consultar, con sus metadatos (paso 5).

## Paso a paso

### 1. Clona el repositorio

```bash
git clone https://github.com/MAGSelPad/policopiloto-espol
cd policopiloto-espol
ls src          # debe incluir procesador.py, receptor.py, secretos.py, rag_policopiloto.py y audio_stt.py
```

### 2. Crea la capa de FFmpeg (solo si quieres notas de voz)

Telegram envía las notas de voz en OGG. FFmpeg las convierte antes de transcribirlas. Sin la capa, texto e imágenes funcionan igual y la voz falla.

```bash
mkdir -p capa/bin && cd capa
curl -L https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz | tar xJ --wildcards --strip-components=1 -C bin '*/ffmpeg'
zip -r ../ffmpeg-capa.zip bin && cd ..
aws lambda publish-layer-version --layer-name mi-ffmpeg --zip-file fileb://ffmpeg-capa.zip \
  --compatible-architectures x86_64 --region us-east-2 --query LayerVersionArn --output text
```

Copia el ARN que imprime (termina en `:mi-ffmpeg:1`). El binario debe quedar en `/opt/bin/ffmpeg` dentro de la Lambda, por eso el zip lleva la carpeta `bin/`.

### 3. Despliega la pila

La Knowledge Base se crea después, así que por ahora `KbId` queda en su valor por defecto.

```bash
sam validate --lint && sam build
sam deploy --stack-name policopiloto-sam --region us-east-2 --resolve-s3 \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides CapaFfmpegArn=<ARN_DE_LA_CAPA> EmailAlertas=<tu_correo>
```

`EmailAlertas` es opcional: si lo dejas vacío no se crean presupuesto ni suscripción. Si lo pones, AWS envía un correo de confirmación que debes aceptar para recibir alertas.

Al terminar, anota los *Outputs*:

```bash
aws cloudformation describe-stacks --stack-name policopiloto-sam --region us-east-2 \
  --query "Stacks[0].Outputs[].[OutputKey,OutputValue]" --output table
```

Necesitarás `ApiUrl` y `BucketDocs`.

### 4. Crea la Knowledge Base

```bash
python3 scripts/crear_kb.py            # muestra el plan, no cambia nada
python3 scripts/crear_kb.py --apply    # crea índice, rol, KB y origen de datos
cat kb_sam.json                        # IDs de la KB y del origen de datos
```

El script es idempotente y crea solo lo que falta: vector bucket e índice de S3 Vectors, un rol de Bedrock con permisos mínimos, la KB y el origen de datos que apunta a `BucketDocs`. Con `--copiar-de ID_KB` puede replicar la configuración de otra KB existente.

### 5. Sube tus documentos

Cada PDF va en `documents/<categoria>/` del bucket `BucketDocs`, junto a un archivo `<nombre>.pdf.metadata.json`. **Los metadatos son obligatorios**: el asistente solo usa fragmentos con `status` aprobado y un `official_url` HTTPS de `espol.edu.ec` o un subdominio. Sin eso, el documento se indexa pero nunca se cita.

```
documents/undergraduate/reglamento-de-grado.pdf
documents/undergraduate/reglamento-de-grado.pdf.metadata.json
```

```json
{
  "metadataAttributes": {
    "document_id": "reglamento-de-grado",
    "title": "Reglamento de Grado",
    "official_url": "https://www.espol.edu.ec/.../reglamento-de-grado.pdf",
    "category": "undergraduate",
    "audiences": ["undergraduate_student"],
    "status": "active"
  }
}
```

- `category`: `admission`, `leveling`, `undergraduate`, `postgraduate`, `student-services`, `institutional` o `cross-cutting`.
- `audiences` (opcional): `applicant`, `leveling_student`, `undergraduate_student`, `postgraduate_applicant`, `postgraduate_student`, `academic_staff`.
- `status`: `active` o `latest_process_reference`.
- Otros campos opcionales que el bot muestra o usa: `document_type`, `document_code`, `document_date`, `version`, `academic_periods`, `topics`, `updates_url`, `source_page_url`.

```bash
aws s3 sync ./mis_pdfs/ s3://<BucketDocs>/documents/
```

### 6. Indexa los documentos

```bash
python3 scripts/sincronizar_kb.py --kb <ID_KB> --ds <ID_DS> --bucket <BucketDocs>            # plan
python3 scripts/sincronizar_kb.py --kb <ID_KB> --ds <ID_DS> --bucket <BucketDocs> --apply    # indexa
```

Solo procesa lo nuevo o modificado y se puede repetir sin riesgo. Cada documento se indexa por separado y el script espera a que termine.

> **Si falta contenido:** con documentos grandes, Titan puede limitar las solicitudes (60 por minuto) y dejar un documento como `INDEXED` con fragmentos sin guardar. Reingiérelo con `--apply --forzar --solo <fragmento-del-nombre>` y repite hasta que las respuestas lo citen completo.

### 7. Apunta el bot a tu KB

Repite el despliegue del paso 3 añadiendo la KB y el bucket de documentos. `sam deploy` **no recuerda** los parámetros anteriores: vuelve a pasar todos.

```bash
sam build && sam deploy --stack-name policopiloto-sam --region us-east-2 --resolve-s3 \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides KbId=<ID_KB> BucketDocumentos=<BucketDocs> \
    CapaFfmpegArn=<ARN_DE_LA_CAPA> EmailAlertas=<tu_correo>
```

### 8. Conecta Telegram

```bash
bash scripts/configurar_secreto.sh policopiloto-sam              # pega el token (no se muestra ni se guarda en el historial)
bash scripts/set_webhook.sh policopiloto-sam <ApiUrl>            # registra el webhook; pide escribir SI
```

El segundo script guarda el secreto del webhook generado por la pila y muestra solo la URL registrada, nunca el token.

### 9. Pruébalo

Escríbele al bot en Telegram: una pregunta de texto sobre uno de tus documentos, una nota de voz y una foto. Si algo falla:

```bash
aws logs tail /aws/lambda/policopiloto-sam-procesador --region us-east-2 --since 15m
```

También tienes el panel `policopiloto-sam-copiloto` en CloudWatch (consola de AWS) con mensajes, latencias, errores y costos estimados.

## Mantener los documentos al día

El vigilante corre cada lunes a las 12:00 UTC y compara cada PDF con su `official_url`. Si algo cambia, deja la versión nueva en `incoming/` (fuera del índice) y te avisa por correo. **La aprobación es siempre humana**. Revisa el PDF nuevo de `incoming/` y decide:

```bash
python3 scripts/vigilar_documentos.py --bucket <BucketDocs> --aprobar documents/<categoria>/<archivo>.pdf
python3 scripts/vigilar_documentos.py --bucket <BucketDocs> --descartar documents/<categoria>/<archivo>.pdf
python3 scripts/sincronizar_kb.py --kb <ID_KB> --ds <ID_DS> --bucket <BucketDocs> --apply
```

Los parámetros `ProgramaVigilante`, `VigilanteEstado` (`DISABLED` lo pausa) y `VigilanteAvisarSiempre` ajustan la revisión. Los portales que respondan 502 o corten descargas aparecen como `error_fuente` o `descarga_incompleta` y se revisan a mano: el vigilante no intenta evadir bloqueos.

## Costos y buenas prácticas

- Cobran Bedrock (por token), Secrets Manager (tarifa mensual pequeña), S3, DynamoDB bajo demanda y métricas personalizadas de CloudWatch sobre las 10 gratuitas. El presupuesto por defecto avisa a 5 USD al mes (`PresupuestoMensualUsd`).
- Ajusta `PrecioEntrada` y `PrecioSalida` a la página de precios de Bedrock para que el panel estime bien el costo.
- Después de desplegar, todo cambio de código, variable o permiso se hace en la plantilla (ver «Editar la infraestructura») y se despliega con `sam build && sam deploy`. No edites las Lambdas en la consola.
- **Rollback de código:** `aws lambda update-alias --function-name policopiloto-sam-procesador --name live --function-version <N-1>`.
- **Limpieza:** borra la pila con `aws cloudformation delete-stack --stack-name policopiloto-sam --region us-east-2`, vacía antes los buckets que no estén vacíos, y luego elimina lo que crea `crear_kb.py`: origen de datos, KB, índice, vector bucket y rol `policopiloto-sam-kb-bedrock`. Elimina también la capa de FFmpeg si ya no la usas.

## Editar la infraestructura

`template.yaml` se **genera**; no lo edites a mano. La fuente son dos archivos:

| Quieres cambiar | Edita |
|---|---|
| Recursos, parámetros, permisos, alarmas, variables de entorno | `tools/template_base.yaml` |
| El panel de CloudWatch (widgets, métricas, consultas) | `tools/dashboard.json` |

```bash
# 1. edita tools/template_base.yaml y/o tools/dashboard.json
python3 tools/generar_template.py      # regenera template.yaml
sam validate --lint                    # valida
sam build && sam deploy ...            # despliega (con todos tus parámetros, ver paso 7)
```

Notas:
- En `template_base.yaml`, la línea `@@DASHBOARD_BODY@@` es el marcador donde el generador inserta el JSON del panel. Déjala una sola vez y sin tocar.
- Dentro de `dashboard.json` puedes usar `${Procesador}`, `${Receptor}`, `${Api}`, `${PrecioEntrada}` y `${PrecioSalida}` (se resuelven con `!Sub` al desplegar) y `${AWS::Region}`. Si agregas otra referencia, debe existir como recurso o parámetro en `template_base.yaml`.
- Las métricas personalizadas son del espacio `CopilotoG9`. Puedes agregar métricas nuevas, pero no renombrar las existentes: se perderían las series históricas.
- Un parámetro nuevo se declara en `Parameters` de `template_base.yaml` y se pasa en `--parameter-overrides`. Recuerda que `sam deploy` no recuerda los parámetros anteriores.
- Antes de desplegar, mira el *changeset* que muestra SAM: un cambio solo de código debe aparecer como `Modify` en el procesador y su alias; si ves `Remove` sobre tablas o buckets que no pensabas tocar, cancela.

## Seguridad

El token de Telegram y el secreto del webhook viven solo en Secrets Manager. No los pongas en variables de entorno, código, chats ni commits; `.gitignore` excluye `.env`, `samconfig.toml`, zips y archivos de salida.

## Estructura del repositorio

| Ruta | Contenido |
|---|---|
| `template.yaml` | Pila SAM completa (generada; es lo que se despliega) |
| `tools/` | Fuente de la plantilla: `template_base.yaml`, `dashboard.json` y `generar_template.py` |
| `src/` | Lambdas receptor y procesador, RAG, secretos y transcripción de voz |
| `src_vigilante/` | Lambda del vigilante (`vigilar_documentos.py` es copia exacta del de `scripts/`) |
| `scripts/` | Creación de la KB, sincronización, vigilancia y aprobación de documentos, secreto y webhook |

Si editas `scripts/vigilar_documentos.py`, copia el archivo también a `src_vigilante/`.
