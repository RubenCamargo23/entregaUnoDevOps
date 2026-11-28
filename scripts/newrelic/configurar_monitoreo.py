"""Configura en New Relic las alertas, el dashboard y el monitor sintético del microservicio blacklist.

Usa la API NerdGraph (GraphQL) con una User key. Es idempotente: si un recurso con el mismo nombre ya
existe, no lo duplica.

Uso:
    NEW_RELIC_USER_KEY=<NRAK-...> NEW_RELIC_ACCOUNT_ID=<id> ALERT_EMAIL=<correo> \
      python scripts/newrelic/configurar_monitoreo.py

Crea:
  * Política de alertas "blacklist-microservice (Fargate)" con 4 condiciones NRQL:
      - Apdex bajo, T = 0,1 s (< 0,85 crítico, < 0,9 advertencia)
      - Tasa de errores alta (> 5 % crítico, > 2 % advertencia)
      - Tiempo de respuesta p95 alto (> 250 ms crítico, > 100 ms advertencia)
      - Tiempo de la base de datos alto (promedio > 50 ms crítico, > 30 ms advertencia)
    Los umbrales se calibraron con la línea base de la prueba de estrés (p95 14 ms, base de datos 4 ms).
  * Destino y canal de correo, y un workflow que envía los incidentes de la política al correo.
  * Monitor sintético "blacklist /health" (ping cada 5 minutos) y una condición que alerta si falla.
  * Dashboard "Blacklist - Monitoreo continuo" con tiempos de respuesta, base de datos, Apdex y errores.
"""
import json
import os
import sys
import urllib.request

API = "https://api.newrelic.com/graphql"
KEY = os.environ["NEW_RELIC_USER_KEY"]
ACCOUNT = int(os.environ["NEW_RELIC_ACCOUNT_ID"])
EMAIL = os.environ.get("ALERT_EMAIL", "")
APP = os.environ.get("NEW_RELIC_APP_NAME", "blacklist-microservice (Fargate)")
URL_HEALTH = os.environ.get("URL_HEALTH", "http://blacklist-ecs-alb-493993814.us-east-2.elb.amazonaws.com/health")
POLICY_NAME = APP
WHERE_APP = f"appName = '{APP}'"


def gql(query, variables=None):
    req = urllib.request.Request(API, data=json.dumps({"query": query, "variables": variables or {}}).encode(),
                                 headers={"Content-Type": "application/json", "API-Key": KEY})
    with urllib.request.urlopen(req, timeout=30) as res:
        body = json.loads(res.read())
    if body.get("errors"):
        raise RuntimeError(json.dumps(body["errors"], ensure_ascii=False))
    return body["data"]


def politica():
    data = gql("""query($a:Int!){actor{account(id:$a){alerts{policiesSearch{policies{id name}}}}}}""", {"a": ACCOUNT})
    for p in data["actor"]["account"]["alerts"]["policiesSearch"]["policies"]:
        if p["name"] == POLICY_NAME:
            return p["id"]
    data = gql("""mutation($a:Int!,$p:AlertsPolicyInput!){alertsPolicyCreate(accountId:$a,policy:$p){id}}""",
               {"a": ACCOUNT, "p": {"name": POLICY_NAME, "incidentPreference": "PER_CONDITION"}})
    return data["alertsPolicyCreate"]["id"]


def condiciones_existentes(policy_id):
    data = gql("""query($a:Int!,$p:ID!){actor{account(id:$a){alerts{nrqlConditionsSearch(searchCriteria:{policyId:$p})
               {nrqlConditions{name}}}}}}""", {"a": ACCOUNT, "p": policy_id})
    return {c["name"] for c in data["actor"]["account"]["alerts"]["nrqlConditionsSearch"]["nrqlConditions"]}


def condicion(policy_id, existentes, nombre, nrql, operador, critico, advertencia=None, descripcion="",
              duracion=120, agregacion="SUM", fill="NONE"):
    if nombre in existentes:
        print(f"  ya existe: {nombre}")
        return
    terms = [{"threshold": critico, "thresholdOccurrences": "ALL", "thresholdDuration": duracion,
              "operator": operador, "priority": "CRITICAL"}]
    if advertencia is not None:
        terms.append({"threshold": advertencia, "thresholdOccurrences": "ALL", "thresholdDuration": duracion,
                      "operator": operador, "priority": "WARNING"})
    cond = {
        "name": nombre, "enabled": True, "description": descripcion, "nrql": {"query": nrql},
        "terms": terms, "violationTimeLimitSeconds": 86400,
        "signal": {"aggregationWindow": 60, "aggregationMethod": "EVENT_FLOW", "aggregationDelay": 120,
                   "fillOption": fill},
        "expiration": {"closeViolationsOnExpiration": True, "expirationDuration": 600, "openViolationOnExpiration": False},
    }
    gql("""mutation($a:Int!,$p:ID!,$c:AlertsNrqlConditionStaticInput!){
           alertsNrqlConditionStaticCreate(accountId:$a,policyId:$p,condition:$c){id}}""",
        {"a": ACCOUNT, "p": policy_id, "c": cond})
    print(f"  creada: {nombre}")


def notificaciones(policy_id):
    if not EMAIL:
        print("  ALERT_EMAIL vacío: no se crea el canal de correo")
        return
    data = gql("""query($a:Int!){actor{account(id:$a){aiWorkflows{workflows(filters:{name:"blacklist - incidentes"})
               {entities{id}}}}}}""", {"a": ACCOUNT})
    if data["actor"]["account"]["aiWorkflows"]["workflows"]["entities"]:
        print("  ya existe: workflow blacklist - incidentes")
        return
    data = gql("""query($a:Int!){actor{account(id:$a){aiNotifications{
               destinations(filters:{name:"Correo del equipo blacklist"}){entities{id}}
               channels(filters:{name:"Correo blacklist"}){entities{id}}}}}}""", {"a": ACCOUNT})
    existentes = data["actor"]["account"]["aiNotifications"]
    if existentes["destinations"]["entities"]:
        dest = existentes["destinations"]["entities"][0]["id"]
    else:
        dest = gql("""mutation($a:Int!,$e:String!){aiNotificationsCreateDestination(accountId:$a,destination:{
                    type:EMAIL,name:"Correo del equipo blacklist",properties:[{key:"email",value:$e}]}){destination{id}}}""",
                   {"a": ACCOUNT, "e": EMAIL})["aiNotificationsCreateDestination"]["destination"]["id"]
    if existentes["channels"]["entities"]:
        canal = existentes["channels"]["entities"][0]["id"]
    else:
        canal = gql("""mutation($a:Int!,$d:ID!){aiNotificationsCreateChannel(accountId:$a,channel:{
                     type:EMAIL,name:"Correo blacklist",destinationId:$d,product:IINT,
                     properties:[{key:"subject",value:"[New Relic] {{issueTitle}}"}]}){channel{id}}}""",
                    {"a": ACCOUNT, "d": dest})["aiNotificationsCreateChannel"]["channel"]["id"]
    gql("""mutation($a:Int!,$c:ID!,$p:String!){aiWorkflowsCreateWorkflow(accountId:$a,createWorkflowData:{
           name:"blacklist - incidentes",workflowEnabled:true,destinationsEnabled:true,mutingRulesHandling:NOTIFY_ALL_ISSUES,
           destinationConfigurations:[{channelId:$c}],
           issuesFilter:{name:"politica",type:FILTER,predicates:[{attribute:"labels.policyIds",operator:EXACTLY_MATCHES,values:[$p]}]}
         }){workflow{id} errors{description}}}""", {"a": ACCOUNT, "c": canal, "p": str(policy_id)})
    print(f"  creado: workflow de correo a {EMAIL}")


def monitor_sintetico(policy_id, existentes):
    data = gql("""query{actor{entitySearch(queryBuilder:{domain:SYNTH,type:MONITOR,name:"blacklist /health"})
               {results{entities{guid name}}}}}""")
    entidades = data["actor"]["entitySearch"]["results"]["entities"]
    if entidades:
        print("  ya existe: monitor blacklist /health")
    else:
        gql("""mutation($a:Int!,$u:String!){syntheticsCreateSimpleMonitor(accountId:$a,monitor:{
               name:"blacklist /health",uri:$u,period:EVERY_5_MINUTES,status:ENABLED,
               locations:{public:["US_EAST_1","US_EAST_2"]},
               advancedOptions:{responseValidationText:"ok",useTlsValidation:false}}){monitor{guid} errors{description}}}""",
            {"a": ACCOUNT, "u": URL_HEALTH})
        print("  creado: monitor sintético blacklist /health")
    condicion(policy_id, existentes, "Disponibilidad: /health no responde",
              "SELECT filter(count(*), WHERE result = 'FAILED') FROM SyntheticCheck WHERE monitorName = 'blacklist /health'",
              "ABOVE", 0, descripcion="El monitor sintético no pudo consultar /health desde Internet.", duracion=300)


def dashboard():
    data = gql("""query{actor{entitySearch(queryBuilder:{type:DASHBOARD,name:"Blacklist - Monitoreo continuo"})
               {results{entities{guid}}}}}""")
    if data["actor"]["entitySearch"]["results"]["entities"]:
        print("  ya existe: dashboard")
        return

    def w(titulo, nrql, viz, col, row, width=4, height=3):
        return {"title": titulo, "layout": {"column": col, "row": row, "width": width, "height": height},
                "visualization": {"id": viz},
                "rawConfiguration": {"nrqlQueries": [{"accountIds": [ACCOUNT], "query": nrql}]}}

    t = f"FROM Transaction WHERE {WHERE_APP}"
    widgets = [
        w("Apdex", f"SELECT apdex(duration, t: 0.1) {t} SINCE 30 minutes ago TIMESERIES", "viz.line", 1, 1),
        w("Throughput (rpm)", f"SELECT rate(count(*), 1 minute) {t} SINCE 30 minutes ago TIMESERIES", "viz.line", 5, 1),
        w("Tasa de errores (%)", f"SELECT percentage(count(*), WHERE error IS true) {t} SINCE 30 minutes ago TIMESERIES", "viz.line", 9, 1),
        w("Tiempo de respuesta p50 / p95 / p99 (s)", f"SELECT percentile(duration, 50, 95, 99) {t} SINCE 30 minutes ago TIMESERIES", "viz.line", 1, 4, 6),
        w("Tiempo web vs. base de datos (s)", f"SELECT average(duration) AS 'Total', average(databaseDuration) AS 'PostgreSQL' {t} SINCE 30 minutes ago TIMESERIES", "viz.area", 7, 4, 6),
        w("Tiempo promedio por endpoint (s)", f"SELECT average(duration), percentile(duration, 95), count(*) {t} FACET name SINCE 30 minutes ago", "viz.table", 1, 7, 6),
        w("Respuestas por código HTTP", f"SELECT count(*) {t} FACET http.statusCode SINCE 30 minutes ago TIMESERIES", "viz.bar", 7, 7, 6),
        w("Errores por clase y mensaje", f"SELECT count(*) FROM TransactionError WHERE {WHERE_APP} FACET error.class, error.message SINCE 1 day ago", "viz.table", 1, 10, 6),
        w("Logs de advertencia y error", f"SELECT count(*) FROM Log WHERE entity.name = '{APP}' FACET level SINCE 30 minutes ago TIMESERIES", "viz.bar", 7, 10, 6),
    ]
    gql("""mutation($a:Int!,$d:DashboardInput!){dashboardCreate(accountId:$a,dashboard:$d){entityResult{guid} errors{description}}}""",
        {"a": ACCOUNT, "d": {"name": "Blacklist - Monitoreo continuo", "permissions": "PUBLIC_READ_WRITE",
                             "pages": [{"name": "Fargate", "widgets": widgets}]}})
    print("  creado: dashboard Blacklist - Monitoreo continuo")


def main():
    print(f"Cuenta {ACCOUNT} · aplicación {APP}")
    policy_id = politica()
    print(f"Política de alertas: {POLICY_NAME} (id {policy_id})")
    existentes = condiciones_existentes(policy_id)
    t = f"FROM Transaction WHERE {WHERE_APP}"
    condicion(policy_id, existentes, "Apdex bajo", f"SELECT apdex(duration, t: 0.1) {t}", "BELOW", 0.85, 0.9,
              "Menos del 85 % de las peticiones satisfactorias (umbral T = 0,1 s).", fill="NONE")
    condicion(policy_id, existentes, "Tasa de errores alta", f"SELECT percentage(count(*), WHERE error IS true) {t}",
              "ABOVE", 5, 2, "Más del 5 % de las peticiones terminan en error (5xx o excepción no controlada).")
    condicion(policy_id, existentes, "Tiempo de respuesta p95 alto", f"SELECT percentile(duration, 95) {t}",
              "ABOVE", 0.25, 0.1, "El 5 % más lento de las peticiones tarda más de 250 ms (línea base: 14 ms).")
    condicion(policy_id, existentes, "Tiempo de base de datos alto", f"SELECT average(databaseDuration) {t}",
              "ABOVE", 0.05, 0.03, "Las consultas a PostgreSQL tardan en promedio más de 50 ms por petición (línea base: 4 ms).")
    monitor_sintetico(policy_id, existentes)
    notificaciones(policy_id)
    dashboard()


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        sys.exit(f"Error de NerdGraph: {exc}")
