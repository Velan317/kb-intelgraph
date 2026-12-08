"""Locust load test for a local kb-service instance. Two kinds of simulated caller:

  AgentUser  signed POST /api/read, the fixed questions of eval/regression/questions.json. A response
             counts as a failure unless it is HTTP 200 and an answerable question comes back "ok" with the
             expected page among its sources. Unanswerable questions are tallied as "unanswerable: refused|ok".
  MapUser    the graph map's read API: /map/api/graph, search, node, repos.

    KB_SIGNING_KEY=<the server's key> locust -f eval/load/locustfile.py AgentUser \
        --host http://127.0.0.1:8796 --headless -u 25 -r 25 -t 30s --csv out/read-25

The server must map the caller "load-sp" to an agent (KB_AGENT_PRINCIPALS) and, for a capacity run, have the
request limits off (KB_RATE_AGENT_PER_MIN=0 KB_RATE_USER_PER_MIN=0). See eval/load/README.md for the recorded runs.
"""
import hashlib
import hmac
import json
import os
import random
import secrets
import time
from pathlib import Path

from locust import HttpUser, between, task

Q = json.loads((Path(__file__).parents[1] / "regression" / "questions.json").read_text())
QUESTIONS = [(q["question"], q["title"]) for q in Q["answerable"]] + [(q["question"], None) for q in Q["unanswerable"]]
KEY = os.environ.get("KB_SIGNING_KEY", "").encode()
WHO = os.environ.get("KB_LOAD_PRINCIPAL", "load-sp")
WORDS = ["retry", "delivery", "template", "escalation", "token", "receipt", "rate", "queue", "policy", "notify"]


class AgentUser(HttpUser):
    wait_time = between(0, 0.05)  # agents do not think between calls: this measures the service, not the caller

    def on_start(self):
        self.user_name = f"user-{secrets.token_hex(4)}@load.test"

    @task
    def read(self):
        question, title = random.choice(QUESTIONS)
        body = json.dumps({"user": self.user_name, "question": question}).encode()
        ts, nonce = str(int(time.time())), secrets.token_urlsafe(16)
        sig = hmac.new(KEY, f"{ts}.{nonce}.".encode() + body, hashlib.sha256).hexdigest()
        headers = {"X-Forwarded-Email": WHO, "X-KB-Timestamp": ts, "X-KB-Nonce": nonce, "X-KB-Signature": sig,
                   "content-type": "application/json"}
        with self.client.post("/api/read", data=body, headers=headers, name="/api/read", catch_response=True) as r:
            if r.status_code != 200:
                return r.failure(f"HTTP {r.status_code}")
            ctx = r.json()["context"]
            if title is None:
                # Not a failure either way: with the real re-ranking model /api/read returns related passages for
                # some of these (the refusal then comes from the answer step). Counted apart, as its own name.
                self.environment.events.request.fire(request_type="CHECK", name=f"unanswerable: {ctx['status']}",
                                                     response_time=0, response_length=0, exception=None, context={})
                return r.success()
            if ctx["status"] != "ok" or title not in [s["title"] for s in ctx["sources"]]:
                return r.failure("answerable question refused, or the expected page missing")
            r.success()


class MapUser(HttpUser):
    wait_time = between(0.2, 1.0)  # a person clicking around the map
    ids: list[str] = []

    def on_start(self):
        self.headers = {"X-Forwarded-Email": "viewer@load.test"}
        if not MapUser.ids:  # once per run: the ids to click on
            nodes = self.client.get("/map/api/graph", headers=self.headers, name="/map/api/graph").json().get("nodes", [])
            MapUser.ids = [n["id"] for n in nodes][:2000] or ["none"]

    @task(1)
    def graph(self):
        self.client.get("/map/api/graph", headers=self.headers, name="/map/api/graph")

    @task(4)
    def search(self):
        self.client.get("/map/api/search", params={"q": random.choice(WORDS)}, headers=self.headers, name="/map/api/search")

    @task(4)
    def node(self):
        self.client.get("/map/api/node", params={"id": random.choice(MapUser.ids)}, headers=self.headers, name="/map/api/node")

    @task(1)
    def repos(self):
        self.client.get("/map/api/repos", headers=self.headers, name="/map/api/repos")
