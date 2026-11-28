"""Prueba de estrés del microservicio blacklist (Entrega 4 - monitoreo continuo con New Relic).

Simula aplicaciones cliente que consultan y agregan emails a la lista negra. La carga sube por etapas
para observar en New Relic cómo cambian el tiempo de respuesta, el tiempo de la base de datos, el Apdex
y la tasa de errores a medida que el servicio se satura.

Uso (desde la raíz del repositorio, con Docker):
    docker run --rm -v "$PWD/scripts/estres:/mnt/locust" -e TOKEN="<token>" \
      locustio/locust:2.32.4 -f /mnt/locust/locustfile.py --headless \
      --host http://blacklist-ecs-alb-493993814.us-east-2.elb.amazonaws.com \
      --csv /mnt/locust/resultados/estres --html /mnt/locust/resultados/estres.html

Variables de entorno:
    TOKEN            token Bearer estático del microservicio (obligatorio)
    ESCENARIO        "escalonado" (por defecto) o "pico"
    PORCENTAJE_NUL   probabilidad (0-100) de que un POST lleve un byte nulo en blocked_reason; reproduce el
                     error 500 encontrado con New Relic (por defecto 1)
"""
import os
import random
import uuid

from locust import HttpUser, LoadTestShape, between, task

TOKEN = os.environ.get("TOKEN", "")
PORCENTAJE_NUL = float(os.environ.get("PORCENTAJE_NUL", "1"))
APP_UUIDS = [str(uuid.uuid4()) for _ in range(5)]


class AplicacionCliente(HttpUser):
    wait_time = between(0.5, 2)

    def on_start(self):
        self.headers = {"Authorization": f"Bearer {TOKEN}"}
        self.bloqueados = []

    @staticmethod
    def _email_nuevo():
        return f"estres.{uuid.uuid4().hex[:12]}@example.com"

    @task(10)
    def consultar_bloqueado(self):
        if not self.bloqueados:
            return self.agregar_email()
        email = random.choice(self.bloqueados)
        self.client.get(f"/blacklists/{email}", headers=self.headers, name="GET /blacklists/<email> (bloqueado)")

    @task(5)
    def consultar_no_bloqueado(self):
        self.client.get(f"/blacklists/{self._email_nuevo()}", headers=self.headers,
                        name="GET /blacklists/<email> (no bloqueado)")

    @task(4)
    def agregar_email(self):
        email = self._email_nuevo()
        body = {"email": email, "app_uuid": random.choice(APP_UUIDS), "blocked_reason": "Prueba de estrés"}
        nombre, esperado = "POST /blacklists", 201
        if random.uniform(0, 100) < PORCENTAJE_NUL:
            # Entrada maliciosa: byte nulo en el motivo. PostgreSQL la rechaza; sin validación la API responde 500.
            body["blocked_reason"] = "motivo\u0000oculto"
            nombre, esperado = "POST /blacklists (byte nulo)", None
        with self.client.post("/blacklists", json=body, headers=self.headers, name=nombre, catch_response=True) as r:
            if esperado is None:
                r.success()  # 500 (antes de la corrección) o 400 (después): ambos se analizan en New Relic
            elif r.status_code == 201:
                self.bloqueados.append(email)
                r.success()
            else:
                r.failure(f"esperado 201, recibido {r.status_code}")

    @task(1)
    def agregar_duplicado(self):
        if not self.bloqueados:
            return
        body = {"email": random.choice(self.bloqueados), "app_uuid": random.choice(APP_UUIDS)}
        with self.client.post("/blacklists", json=body, headers=self.headers, name="POST /blacklists (duplicado)",
                              catch_response=True) as r:
            if r.status_code == 409:
                r.success()
            else:
                r.failure(f"esperado 409, recibido {r.status_code}")

    @task(1)
    def agregar_invalido(self):
        with self.client.post("/blacklists", json={"email": "no-es-un-email"}, headers=self.headers,
                              name="POST /blacklists (inválido)", catch_response=True) as r:
            if r.status_code == 400:
                r.success()
            else:
                r.failure(f"esperado 400, recibido {r.status_code}")

    @task(1)
    def health(self):
        self.client.get("/health", name="GET /health")


class Escalonado(LoadTestShape):
    """Etapas de carga: (segundos acumulados, usuarios, usuarios nuevos por segundo)."""

    ETAPAS = {
        "escalonado": [(120, 10, 2), (240, 30, 2), (360, 60, 3), (480, 100, 5), (600, 150, 5), (660, 0, 10)],
        "pico": [(60, 10, 5), (180, 200, 20), (300, 200, 20), (330, 0, 20)],
    }

    def tick(self):
        t = self.get_run_time()
        for limite, usuarios, tasa in self.ETAPAS[os.environ.get("ESCENARIO", "escalonado")]:
            if t < limite:
                return (usuarios, tasa)
        return None
