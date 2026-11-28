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

**3. Postman contra Fargate.** La colección debe pasar todas sus pruebas (13/13 en este despliegue; 15/15 desde que se agregó el caso de byte nulo):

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

### Calibración de umbrales con la línea base

La prueba escalonada (10 → 150 usuarios) dio la línea base y el punto de saturación de Fargate (2 tareas de 0,25 vCPU, 3 workers de gunicorn cada una):

| Usuarios | Peticiones/min | CPU (ECS) | p95 servidor | Base de datos |
|---|---|---|---|---|
| 10 | 150 | 13 % | 14 ms | 4 ms |
| 60 | 1.600 | 49 % | 16 ms | 5 ms |
| 100 | 2.900 | 87 % | 101 ms | 20 ms |
| 150 | 3.800 | 100 % | 112 ms | 49 ms |

Los umbrales quedaron por encima de la línea base y por debajo del valor de saturación: p95 de 100 ms (advertencia) y 250 ms (crítico), base de datos de 30 ms y 50 ms, y Apdex con T = 0,1 s (ver [sección 6](#6-análisis-del-apdex)). La ventana de 2 minutos evita incidentes por picos aislados. En el escenario pico (200 usuarios) se abrieron los incidentes *Tasa de errores alta*, *Tiempo de respuesta p95 alto* y *Tiempo de base de datos alto*.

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

El análisis del Apdex durante estas pruebas está en la [sección 6](#6-análisis-del-apdex).

## 6. Análisis del Apdex

### Qué mide

El Apdex (*Application Performance Index*) resume en un número de 0 a 1 qué tan satisfechos quedan los usuarios con el tiempo de respuesta. Depende de un umbral **T** y clasifica cada transacción en una de tres zonas:

| Zona | Condición | Peso |
|---|---|---|
| Satisfecha (S) | tiempo ≤ T | 1 |
| Tolerante (T) | T < tiempo ≤ 4T | 0,5 |
| Frustrada (F) | tiempo > 4T, o la transacción terminó en error | 0 |

**Apdex = (S + T/2) / total.** Un valor de 1 significa que todas las peticiones fueron satisfactorias. New Relic lo calcula con el tiempo que mide el agente dentro de la aplicación (`duration`). En la vista de APM las transacciones con error cuentan como frustradas; los errores esperados (400, 401 y 409, según `newrelic.ini`) no cuentan.

### Umbral elegido: T = 0,1 s

Sin carga la API responde en milisegundos: p95 de 14 ms en el servidor y 4 ms de base de datos. Con el valor por defecto de T = 0,5 s, una transacción solo sería tolerante por encima de 500 ms y frustrada por encima de 2 s. El servidor nunca llegó a esos tiempos, ni siquiera con la CPU al 100 %, así que el Apdex se quedaba en 1,00 y no servía para detectar la saturación.

Con **T = 0,1 s** la zona tolerante empieza en 100 ms (unas siete veces la línea base) y la frustrada en 400 ms. Es el rango al que llega el servidor cuando se satura. El umbral está en `apdex_t = 0.1` de [`newrelic.ini`](../newrelic.ini), en la configuración de la aplicación en New Relic y en la condición de alerta *Apdex bajo* (< 0,85 crítico, < 0,9 advertencia).

### Apdex de la aplicación durante la prueba de estrés

Fuente: eventos `Transaction` de `blacklist-microservice (Fargate)`. La CPU es la del servicio ECS (2 tareas de 0,25 vCPU) y el cliente es Locust, ejecutado fuera de AWS.

| Etapa | Peticiones/min | CPU | Apdex T = 0,1 s | S / T / F | Apdex T = 0,5 s | p95 servidor | BD promedio | p50 / p95 cliente |
|---|---|---|---|---|---|---|---|---|
| Escalonado · 10 usuarios | 452 | 15 % | **1,00** | 903 / 1 / 0 | 1,00 | 14 ms | 4 ms | 100 / 180 ms |
| Escalonado · 30 usuarios | 1.295 | 35 % | **1,00** | 2.590 / 0 / 0 | 1,00 | 15 ms | 5 ms | 110 / 180 ms |
| Escalonado · 60 usuarios | 2.525 | 66 % | **0,99** | 4.987 / 61 / 1 | 1,00 | 47 ms | 8 ms | 120 / 215 ms |
| Escalonado · 100 usuarios | 3.736 | 98 % | **0,92** | 6.292 / 1.180 / 0 | 1,00 | 106 ms | 41 ms | 340 / 625 ms |
| Escalonado · 150 usuarios | 3.808 | 100 % | **0,90** | 6.052 / 1.563 / 0 | 1,00 | 110 ms | 49 ms | 1.200 / 1.800 ms |
| Pico · 10 usuarios | 449 | 10 % | **1,00** | 449 / 0 / 0 | 1,00 | 13 ms | 4 ms | 110 / 190 ms |
| Pico · 200 usuarios | 3.604 | 100 % | **0,90** | 10.899 / 2.611 / 5 | 1,00 | 110 ms | 48 ms | 2.000 / 2.300 ms |

- **Con T = 0,1 s el Apdex sigue la carga.** Baja de 1,00 a 0,92 cuando la CPU llega al 98 % (100 usuarios) y se queda en 0,90 con 150 y 200 usuarios. El throughput se estanca en unas 3.800 peticiones por minuto: es la capacidad del servicio con 2 tareas.
- **Con T = 0,5 s el Apdex queda en 1,00 en todas las etapas**, aunque el servidor esté saturado. Por eso se cambió el umbral.
- **Lo que empeora es la base de datos.** El tiempo promedio de PostgreSQL pasa de 4 a 49 ms y explica la mayor parte del aumento del p95, de 14 a 110 ms. La condición *Tiempo de base de datos alto* abrió un incidente en el pico.

**El umbral cambió entre las dos pruebas.** New Relic guarda en cada transacción la zona Apdex con la T vigente en ese momento (`apdexPerfZone`). En la prueba escalonada todas quedaron como satisfechas (23,6 mil S, 0 T, 1 F), lo que corresponde a T = 0,5 s. En el pico ya aparecen tolerantes y frustradas (11,8 mil S, 2,45 mil T, 850 F), lo que corresponde a T = 0,1 s. Por eso el gráfico de Apdex de APM marca 1,00 durante la escalonada y baja a 0,86 en el pico. Las 850 frustradas del pico son, sobre todo, errores 500 por el byte nulo (sección 7), que APM cuenta como frustradas. La tabla anterior recalcula el Apdex de ambas pruebas con la misma T, a partir del tiempo de cada transacción.

### Apdex por transacción

| Transacción | Escalonado: Apdex · peticiones · p95 | Pico: Apdex · peticiones · p95 |
|---|---|---|
| `GET /health` (`healthresource`) | 1,00 · 1.383 · 7 ms | 1,00 · 814 · 87 ms |
| `GET /blacklists/<email>` (`blacklistcheckresource`) | 0,97 · 16.296 · 101 ms | 0,94 · 10.032 · 103 ms |
| `POST /blacklists` (`blacklistresource`) | **0,85** · 6.645 · 189 ms | **0,81** · 4.275 · 193 ms |

`POST /blacklists` es la transacción con peor Apdex. Cada alta hace un `INSERT` y un `commit` en PostgreSQL, y su p95 casi duplica el de la consulta. Si hay que optimizar, es la primera candidata. `/health` no toca la base de datos y se mantiene en 1,00.

### Hallazgo: el Apdex del servidor no incluye la cola de gunicorn

Con 150 y 200 usuarios, New Relic reporta un p95 de 110 ms y un Apdex de 0,90, mientras que el cliente mide una mediana de 1,2 s y 2 s respectivamente. La diferencia no es la red: la métrica `TargetResponseTime` del balanceador (desde que el ALB entrega la petición a la tarea hasta que recibe la respuesta) también marca una mediana de 1,8–1,9 s y un p95 de 2,3 s durante el pico.

| Medición (pico, 200 usuarios) | p50 | p95 | Qué incluye |
|---|---|---|---|
| New Relic (agente) | ≈ 70 ms (promedio) | 110 ms | Solo el procesamiento en Flask y PostgreSQL |
| ALB `TargetResponseTime` | 1,9 s | 2,3 s | Espera dentro de la tarea + procesamiento |
| Locust (cliente) | 2,0 s | 2,3 s | Lo anterior + la red hasta AWS (≈ 0,1 s) |

**Por qué.** Cada tarea corre gunicorn con 3 workers síncronos: el servicio atiende como máximo 6 peticiones a la vez, con la CPU al 100 %. Las demás esperan en la cola del socket de gunicorn hasta que un worker queda libre. El agente empieza a medir cuando el worker toma la petición y la entrega a Flask, así que esa espera no entra en `duration` ni, por tanto, en el Apdex.

**Se confirma con la ley de Little.** Con N usuarios, throughput X y tiempo de pensamiento Z (Locust espera entre 0,5 y 2 s, 1,25 s en promedio), el tiempo de respuesta es R = N / X − Z. Con 200 usuarios y 61 peticiones/s, R = 200 / 61 − 1,25 ≈ 2,0 s, igual a la mediana del cliente. De esos 2 s, unos 0,1 s son de procesamiento y 0,1 s de red; el resto (≈ 1,8 s) es cola, con unas 110 peticiones esperando en promedio.

**Consecuencias:**

- El Apdex del servidor (0,90) sobreestima la experiencia real. Medido en el cliente con T = 0,1 s, casi todas las peticiones del pico serían frustradas (más de 0,4 s).
- La condición *Tiempo de respuesta p95 alto* se basa en el mismo `duration`: detecta la saturación por el aumento del tiempo de base de datos, pero no ve la espera.
- Para ver el tiempo completo hay que medir desde fuera del proceso: el monitor sintético `/health`, la métrica `TargetResponseTime` del balanceador, o el *queue time* de New Relic. Este último requiere un proxy delante de gunicorn que agregue la cabecera `X-Request-Start`; el ALB no la envía.
- Para reducir la cola hay que aumentar la capacidad: más tareas (escalado automático del servicio ECS por CPU), más vCPU por tarea, o workers con hilos (`--threads`) para el tiempo de espera de PostgreSQL.

### Consultas NRQL

```sql
-- Apdex de la aplicación con los dos umbrales (serie de tiempo de las dos pruebas)
SELECT apdex(duration, t: 0.1), apdex(duration, t: 0.5) FROM Transaction
WHERE appName = 'blacklist-microservice (Fargate)'
SINCE '2026-11-28 02:10:00+00:00' UNTIL '2026-11-28 02:34:00+00:00' TIMESERIES 1 minute

-- Apdex y zonas por etapa (una consulta por ventana de tiempo, o FACET CASES por timestamp)
SELECT apdex(duration, t: 0.1), filter(count(*), WHERE duration <= 0.1), filter(count(*), WHERE duration > 0.1 AND duration <= 0.4),
       filter(count(*), WHERE duration > 0.4), percentile(duration, 95), average(databaseDuration)
FROM Transaction WHERE appName = 'blacklist-microservice (Fargate)'
SINCE '2026-11-28 02:20:40+00:00' UNTIL '2026-11-28 02:22:40+00:00'

-- Apdex por transacción
SELECT apdex(duration, t: 0.1), count(*), percentile(duration, 95) FROM Transaction
WHERE appName = 'blacklist-microservice (Fargate)' FACET name
SINCE '2026-11-28 02:26:15+00:00' UNTIL '2026-11-28 02:31:45+00:00'

-- Zona Apdex registrada al momento de cada transacción (T vigente en ese momento)
SELECT count(*) FROM Transaction WHERE appName = 'blacklist-microservice (Fargate)'
FACET apdexPerfZone SINCE '2026-11-28 02:12:40+00:00' UNTIL '2026-11-28 02:23:40+00:00'
```

### Evidencia

Las capturas están en [`evidencias/`](evidencias/). Las horas de New Relic están en UTC y las de Locust en hora de Colombia (UTC−5).

| Archivo | Contenido |
|---|---|
| `e4-apdex-apm-resumen.png` | APM → `blacklist-microservice (Fargate)` con el rango de las pruebas: tiempo de transacciones web (Python y PostgreSQL), Apdex (1,00 en la escalonada, baja en el pico) e incidentes abiertos |
| `e4-apdex-serie.png` | Apdex por minuto con T = 0,1 s y T = 0,5 s durante las dos pruebas |
| `e4-apdex-etapas.png` | Apdex, satisfechas, tolerantes, frustradas y p95 por etapa |
| `e4-apdex-transacciones-escalonado.png` | Apdex, peticiones, promedio y p95 por transacción en la prueba escalonada |
| `e4-apdex-transacciones-pico.png` | Lo mismo en la prueba pico |
| `e4-locust-escalonado.png`, `e4-locust-pico.png` | Reporte de Locust: peticiones por segundo, p50/p95 medidos en el cliente y usuarios |
| `e4-apdex-cloudwatch.txt` | `TargetResponseTime` del balanceador y CPU del servicio ECS por minuto durante las pruebas |

## 7. Error encontrado con New Relic

New Relic registró errores **500** en `POST /blacklists` con `ValueError: A string literal cannot contain NUL (0x00) characters`: un `blocked_reason` (o un email) con el carácter nulo llegaba hasta PostgreSQL, que lo rechaza. La traza del error señalaba `db.session.commit()` en `app/resources.py`.

La corrección valida el carácter nulo y responde 400:

- `sin_byte_nulo` en [`app/schemas.py`](../app/schemas.py), para el cuerpo de `POST /blacklists`.
- Una validación equivalente en `GET /blacklists/<email>` ([`app/resources.py`](../app/resources.py)).

Después del despliegue esas peticiones aparecen en New Relic como errores esperados (400) y no afectan la tasa de errores.

## 8. Listeners del balanceador durante el despliegue blue/green

En reposo los listeners 80 y 8080 apuntan al mismo grupo de destino. Durante cada despliegue CodeDeploy mueve primero el 8080 al grupo nuevo (prueba de humo) y, si pasa, el 80. Registro tomado cada 2 s durante el despliegue del 28/11/2026 ([`evidencias/e4-listeners-durante-despliegue.log`](evidencias/e4-listeners-durante-despliegue.log)):

| Hora (UTC) | Puerto 80 | Puerto 8080 | Momento |
|---|---|---|---|
| 02:32:37 | blacklist-tg-blue | blacklist-tg-blue | En reposo, antes del despliegue |
| 02:35:30 | blacklist-tg-blue | blacklist-tg-green | Tráfico de prueba hacia la versión nueva |
| 02:35:47 | blacklist-tg-green | blacklist-tg-green | Tráfico real en la versión nueva; de nuevo en reposo |

En el siguiente despliegue los papeles se invierten: el 8080 pasa primero a `blacklist-tg-blue`.
