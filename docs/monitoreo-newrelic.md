# Monitoreo continuo con New Relic (Entrega 4)

El microservicio está instrumentado con el **agente APM de New Relic para Python**. Reporta desde dos ambientes, que en New Relic aparecen como aplicaciones separadas:

| Ambiente | Aplicación en New Relic | Cómo se ejecuta |
|---|---|---|
| Desarrollo | `blacklist-microservice (desarrollo)` | `docker compose` en el equipo del desarrollador (API + PostgreSQL local) |
| Cloud | `blacklist-microservice (Fargate)` | AWS Fargate, desplegado por el pipeline de CI/CD (`blacklist-cicd-pipeline`) |

## 1. Configuración en el repositorio

| Archivo | Cambio |
|---|---|
| [`requirements.txt`](../requirements.txt) | Dependencia `newrelic==13.5.0` (agente APM). |
| [`newrelic.ini`](../newrelic.ini) | Configuración del agente, sin secretos: trazas distribuidas, trazas de transacciones lentas con SQL ofuscado y *explain plans*, `apdex_t = 0.1`, errores esperados (400, 401, 409) e ignorados (404), y reenvío de logs (*logs in context*). |
| [`Dockerfile`](../Dockerfile) | Copia `newrelic.ini`, define `NEW_RELIC_CONFIG_FILE` y arranca gunicorn con `newrelic-admin run-program`. |
| [`app/__init__.py`](../app/__init__.py), [`app/resources.py`](../app/resources.py) | Logs de negocio en nivel INFO/WARNING. El agente los envía a New Relic enlazados a la transacción. |
| [`docker-compose.yml`](../docker-compose.yml) | Ambiente de desarrollo: la misma imagen que Fargate más PostgreSQL 16. |
| [`taskdef.json`](../taskdef.json) | Variables `NEW_RELIC_APP_NAME` y `NEW_RELIC_LABELS`, y el secreto `NEW_RELIC_LICENSE_KEY` desde SSM Parameter Store. |
| [`scripts/estres/locustfile.py`](../scripts/estres/locustfile.py) | Prueba de estrés con Locust, escenarios escalonado y pico. |
| [`scripts/newrelic/configurar_monitoreo.py`](../scripts/newrelic/configurar_monitoreo.py) | Crea por API (NerdGraph) la política de alertas, el monitor sintético y el dashboard. |

La llave de licencia **no está en el repositorio**:

- En AWS está en `/blacklist/NEW_RELIC_LICENSE_KEY` (SSM Parameter Store, `SecureString`). La definición de tarea la inyecta como variable de entorno.
- En desarrollo se pasa al levantar el ambiente.

## 2. Ambiente de desarrollo

```bash
NEW_RELIC_LICENSE_KEY=$(aws ssm get-parameter --name /blacklist/NEW_RELIC_LICENSE_KEY \
  --with-decryption --query Parameter.Value --output text) docker compose up --build
curl http://localhost:8000/health
```

En los logs del contenedor debe aparecer `New Relic Python Agent (13.5.0)` y `Reporting to: https://one.newrelic.com/...`. En New Relic: **APM & Services → blacklist-microservice (desarrollo)**.

El token de Postman está firmado con la clave de producción. En desarrollo se genera uno con la clave local:

```bash
docker compose exec api python -c "from app import create_app; from flask_jwt_extended import create_access_token; \
a=create_app(); a.app_context().push(); print(create_access_token(identity='dev', expires_delta=False))"
```

## 3. Ambiente cloud (AWS Fargate)

### Definición de tarea

[`taskdef.json`](../taskdef.json) agrega al contenedor `blacklist-app`:

| Tipo | Nombre | Valor |
|---|---|---|
| Variable | `NEW_RELIC_APP_NAME` | `blacklist-microservice (Fargate)` |
| Variable | `NEW_RELIC_LABELS` | `ambiente:produccion;equipo:devops` |
| Secreto | `NEW_RELIC_LICENSE_KEY` | `arn:aws:ssm:us-east-2:002493919126:parameter/blacklist/NEW_RELIC_LICENSE_KEY` |

El agente toma la llave de la variable de entorno y el resto de la configuración de `newrelic.ini`, que ya viene dentro de la imagen.

**Permisos.** No hace falta cambiar IAM: la política inline `blacklist-ecs-secrets` del rol `blacklist-ecs-task-execution-role` ya permite `ssm:GetParameters` sobre `arn:aws:ssm:us-east-2:002493919126:parameter/blacklist/*`, y `kms:Decrypt` a través de SSM. Si el parámetro no existiera o el rol no pudiera leerlo, la tarea no arrancaría y CodeDeploy revertiría el despliegue.

```bash
aws ssm describe-parameters --region us-east-2 --parameter-filters Key=Name,Values=/blacklist/NEW_RELIC_LICENSE_KEY
aws iam get-role-policy --role-name blacklist-ecs-task-execution-role --policy-name blacklist-ecs-secrets
```

### Despliegue

El cambio llega a Fargate por el pipeline, sin pasos manuales:

1. Pull request de la rama a `develop` y, luego, de `develop` a `main`.
2. El merge a `main` dispara `blacklist-cicd-pipeline`. CodeBuild ejecuta las pruebas unitarias y construye la imagen con el agente.
3. CodeDeploy registra una revisión nueva de `blacklist-task` a partir de `taskdef.json` y la despliega con blue/green: prueba de humo por el puerto 8080 y, si pasa, cambio del tráfico del puerto 80.

### Verificación

**1. Logs del agente en CloudWatch** (grupo `/ecs/blacklist`). Cada worker de gunicorn inicia el agente y se registra en New Relic:

```
newrelic.core.agent INFO - New Relic Python Agent (13.5.0)
(NR-Activate-Session/blacklist-microservice (Fargate)) newrelic.core.agent_protocol INFO - Reporting to: https://one.newrelic.com/redirect/entity/...
```

```bash
aws logs filter-log-events --region us-east-2 --log-group-name /ecs/blacklist \
  --start-time $(( ($(date +%s) - 3600) * 1000 )) --filter-pattern '"Reporting to"' \
  --query 'events[].[logStreamName,message]' --output text
```

**2. Aplicación en New Relic.** En **APM & Services** aparece `blacklist-microservice (Fargate)`, con las etiquetas `ambiente:produccion` y `equipo:devops`. Para confirmarlo por NRQL (**Query your data**):

```sql
SELECT count(*), average(duration), average(databaseDuration) FROM Transaction FACET appName SINCE 1 hour ago
```

**3. Postman contra Fargate.** La colección debe seguir en 13/13:

```bash
npx newman run postman/blacklist.postman_collection.json -e postman/blacklist-fargate.postman_environment.json
```

### Resultado (2026-11-28)

| Verificación | Resultado |
|---|---|
| Revisión en ejecución | `blacklist-task:19`, imagen `blacklist-app:3.0.24`, registrada por el rol del pipeline (`blacklist-cicd-pipeline-role`). Incluye `NEW_RELIC_APP_NAME`, `NEW_RELIC_LABELS` y el secreto `NEW_RELIC_LICENSE_KEY` |
| Servicio | `blacklist-service`, 2/2 tareas en ejecución, último despliegue de CodeDeploy *Succeeded* |
| CloudWatch | Las dos tareas registran `New Relic Python Agent (13.5.0)` y `Reporting to: https://one.newrelic.com/...` con la aplicación `blacklist-microservice (Fargate)`, una vez por worker. Ningún evento `ERROR`, `CRITICAL` ni `Traceback` |
| New Relic | `blacklist-microservice (Fargate)` en **APM & Services**, reportando: Apdex 0,99 (T = 0,1 s), ~17 rpm, 1,35 ms de tiempo de servidor. Etiquetas `ambiente: produccion` y `equipo: devops`, `agentVersion: 13.5.0`, `language: python`, `isEcsFargateApp: true`. También aparecen `blacklist-microservice (desarrollo)` y el monitor sintético `blacklist /health` (100 % de éxito) |
| `GET /health` | HTTP 200, `{"status": "ok", "version": "3.0.24"}` |
| Postman (Newman) | 8 requests, 0 fallidos, **13/13 tests** |

Evidencia en [`evidencias/`](evidencias/):

| Archivo | Contenido |
|---|---|
| `e4-newrelic-apm.png` | New Relic → All Entities: las dos aplicaciones APM, el monitor sintético y el incidente abierto |
| `e4-newrelic-fargate-summary.png` | Resumen de `blacklist-microservice (Fargate)`: tiempo de transacciones web (Python y PostgreSQL) |
| `e4-newrelic-fargate-tags.png` | Etiquetas de la aplicación: `ambiente: produccion`, `equipo: devops`, `isEcsFargateApp: true`, agente 13.5.0 |
| `e4-newrelic-cloudwatch.txt` | Líneas de arranque del agente (`Reporting to: ...`) en cada tarea, desde CloudWatch Logs |
| `e4-postman-newman.txt` | Salida de Newman contra Fargate: 13/13 tests |

## 4. Alertas, monitor sintético y dashboard

```bash
NEW_RELIC_USER_KEY=$(aws ssm get-parameter --name /blacklist/NEW_RELIC_USER_KEY --with-decryption \
  --query Parameter.Value --output text) NEW_RELIC_ACCOUNT_ID=8786957 ALERT_EMAIL=<correo> \
  python scripts/newrelic/configurar_monitoreo.py
```

| Recurso | Detalle |
|---|---|
| Política `blacklist-microservice (Fargate)` | Agrupa los incidentes por condición. |
| Apdex bajo | `apdex(duration, t: 0.1)` < 0,85 crítico, < 0,9 advertencia. |
| Tasa de errores alta | % de transacciones con error > 5 % crítico, > 2 % advertencia. |
| Tiempo de respuesta p95 alto | p95 > 250 ms crítico, > 100 ms advertencia. |
| Tiempo de base de datos alto | `average(databaseDuration)` > 50 ms crítico, > 30 ms advertencia. |
| Disponibilidad | Monitor sintético `blacklist /health` cada 5 minutos; alerta si falla. |
| Notificación | Workflow `blacklist - incidentes`, que envía los incidentes de la política por correo. |
| Dashboard | `Blacklist - Monitoreo continuo`: Apdex, throughput, errores, percentiles de tiempo de respuesta, tiempo web frente a PostgreSQL, tiempos por endpoint, códigos HTTP y logs por nivel. |

El script es idempotente: si la política, una condición, el monitor o el dashboard ya existen, no los duplica.

## 5. Prueba de estrés

```bash
docker run --rm -v "$PWD/scripts/estres:/mnt/locust" -e TOKEN="<token>" -e ESCENARIO=escalonado \
  locustio/locust:2.32.4 -f /mnt/locust/locustfile.py --headless \
  --host http://blacklist-ecs-alb-493993814.us-east-2.elb.amazonaws.com \
  --csv /mnt/locust/resultados/escalonado --html /mnt/locust/resultados/escalonado.html
```

| Escenario | Etapas |
|---|---|
| `escalonado` (11 min) | 10 → 30 → 60 → 100 → 150 usuarios, 2 minutos por etapa |
| `pico` (5,5 min) | 10 usuarios y salto a 200 durante 4 minutos |

Mezcla de peticiones por usuario: consultas de emails bloqueados (10), no bloqueados (5), altas (4), duplicados (1), datos inválidos (1) y `/health` (1). `PORCENTAJE_NUL` define qué porcentaje de las altas lleva un byte nulo en `blocked_reason` (1 % por defecto). Los resultados están en [`scripts/estres/resultados/`](../scripts/estres/resultados/).

Con la línea base de la prueba (p95 de 14 ms y 4 ms de base de datos sin carga) se fijó el umbral de Apdex en T = 0,1 s, tanto en `newrelic.ini` como en la condición de alerta. Con T = 0,5 s el Apdex no reflejaba la saturación, porque la API responde en milisegundos.

El tiempo que mide el agente empieza cuando la petición entra a Flask: no incluye la espera en la cola de gunicorn. Por eso, bajo carga, Locust mide tiempos de respuesta mucho mayores que los que reporta New Relic para el servidor.

## 6. Error encontrado con New Relic

New Relic registró errores **500** en `POST /blacklists` con `ValueError: A string literal cannot contain NUL (0x00) characters`: un `blocked_reason` (o un email) con el carácter nulo llegaba hasta PostgreSQL, que lo rechaza. La traza del error señalaba `db.session.commit()` en `app/resources.py`.

La corrección valida el carácter nulo y responde 400:

- `sin_byte_nulo` en [`app/schemas.py`](../app/schemas.py), para el cuerpo de `POST /blacklists`.
- Una validación equivalente en `GET /blacklists/<email>` ([`app/resources.py`](../app/resources.py)).

Después del despliegue esas peticiones aparecen en New Relic como errores esperados (400) y no afectan la tasa de errores.
