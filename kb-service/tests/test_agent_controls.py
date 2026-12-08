"""Limits on a compromised agent: request rate, per-agent keys, sealed-context binding, alerts, the off-switch."""
import json
import secrets
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph" / "src"))  # the map imports it
from kb import agent_controls, audit_alerts, generation
from kb.service import Config, create_app, sign
from test_service import KEY, fetch

FTA, REQ = "sp-fta@example", "sp-req@example"
PRINC = json.dumps({FTA: "functional-test-case", REQ: "requirement-agent"})
ADMIN = {"X-Forwarded-Email": "admin@x", "X-KB-Console": "1"}
Q = {"user": "u1", "question": "ledger reconciliation"}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("KB_ADMINS", "admin@x")


def make(tmp_path, **extra):
    cfg = Config({"KB_SIGNING_KEY": KEY, "KB_AGENT_PRINCIPALS": PRINC, "KB_DATA_DIR": str(tmp_path), **extra})
    return TestClient(create_app(cfg, fetch=fetch)), cfg


def call(c, path, payload, who=FTA, key=KEY):
    body, ts, nonce = json.dumps(payload).encode(), str(int(time.time())), secrets.token_urlsafe(12)
    return c.post(path, content=body, headers={"X-Forwarded-Email": who, "X-KB-Timestamp": ts, "X-KB-Nonce": nonce,
                                                "X-KB-Signature": sign(key.encode(), ts, body, nonce)})


def audit(tmp_path):
    return [json.loads(x)["event"].get("event") for f in tmp_path.glob("audit-*.jsonl") for x in f.read_text().splitlines()]


@pytest.fixture
def clock(monkeypatch):
    t = [time.time()]
    monkeypatch.setattr(agent_controls, "now", lambda: t[0])
    return t


# -- 1. request limits
def test_agent_limit_gives_429_with_retry_after_and_recovers(tmp_path, clock):
    c, _ = make(tmp_path, KB_RATE_AGENT_PER_MIN="3", KB_RATE_USER_PER_MIN="0")
    assert [call(c, "/api/read", Q).status_code for _ in range(3)] == [200, 200, 200]
    r = call(c, "/api/read", Q)
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1 and "detail" in r.json()
    assert call(c, "/api/read", Q, who=REQ, key=KEY).status_code == 200  # another agent is not affected
    clock[0] += 61
    assert call(c, "/api/read", Q).status_code == 200
    assert "kb_service_rate_limit" in audit(tmp_path)


def test_user_limit_is_per_agent_and_user_and_read_only(tmp_path, clock):
    c, _ = make(tmp_path, KB_RATE_USER_PER_MIN="2", KB_RATE_AGENT_PER_MIN="0")
    assert [call(c, "/api/read", Q).status_code for _ in range(3)] == [200, 200, 429]
    assert call(c, "/api/read", {**Q, "user": "u2"}).status_code == 200  # another user
    assert call(c, "/api/read", Q, who=REQ).status_code == 200  # same user through another agent
    ctx = call(c, "/api/read", {**Q, "user": "u2"}).json()
    assert call(c, "/api/guard", {**ctx, "answer": "x"}).status_code != 429  # guard has no user limit


def test_unauthenticated_calls_stay_403_and_off_means_off(tmp_path):
    c, _ = make(tmp_path, KB_RATE_AGENT_PER_MIN="1")
    assert all(call(c, "/api/read", Q, who="sp-stranger").status_code == 403 for _ in range(3))
    c, _ = make(tmp_path / "off", KB_RATE_AGENT_PER_MIN="0", KB_RATE_USER_PER_MIN="0")
    assert all(call(c, "/api/read", Q).status_code == 200 for _ in range(5))


# -- 2. per-agent keys and the seal
def test_agent_with_its_own_key_cannot_use_the_shared_key(tmp_path):
    c, _ = make(tmp_path, KB_AGENT_KEYS=json.dumps({"requirement-agent": "req-own-key"}))
    assert call(c, "/api/read", Q, who=REQ, key=KEY).status_code == 403  # shared key refused
    assert call(c, "/api/read", Q, who=REQ, key="req-own-key").status_code == 200
    assert call(c, "/api/read", Q, who=FTA, key="req-own-key").status_code == 403  # one agent's key is not another's
    assert call(c, "/api/read", Q, who=FTA, key=KEY).status_code == 200  # unlisted agents keep the shared key


def test_changing_one_agents_key_leaves_the_others(tmp_path):
    keys = {"requirement-agent": "k1", "functional-test-case": "k2"}
    c, _ = make(tmp_path, KB_AGENT_KEYS=json.dumps(keys), KB_CONTEXT_KEY="ctx")
    keys["requirement-agent"] = "k1-rotated"
    c2, _ = make(tmp_path / "b", KB_AGENT_KEYS=json.dumps(keys), KB_CONTEXT_KEY="ctx")
    assert call(c2, "/api/read", Q, who=REQ, key="k1").status_code == 403
    assert call(c2, "/api/read", Q, who=REQ, key="k1-rotated").status_code == 200
    assert call(c2, "/api/read", Q, who=FTA, key="k2").status_code == 200


def test_startup_fails_closed_without_a_usable_key():
    base = {"KB_AGENT_PRINCIPALS": PRINC}
    for env in ({**base, "KB_AGENT_KEYS": json.dumps({"requirement-agent": "a"})},  # the other agent has no key at all
                {**base, "KB_AGENT_KEYS": json.dumps({"requirement-agent": "a", "functional-test-case": "b"})},  # no context key
                {**base, "KB_SIGNING_KEY": "s", "KB_AGENT_KEYS": json.dumps({"nobody": "a"})},
                {**base, "KB_SIGNING_KEY": "s", "KB_AGENT_KEYS": json.dumps({"requirement-agent": ""})},
                {**base, "KB_SIGNING_KEY": "s", "KB_AGENT_KEYS": "[]"},
                {**base, "KB_SIGNING_KEY": "s", "KB_AGENT_KEYS": json.dumps({"requirement-agent": "a"}), "KB_CONTEXT_KEY": "a"}):
        with pytest.raises(RuntimeError):
            Config(env)
    Config({**base, "KB_AGENT_KEYS": json.dumps({"requirement-agent": "a", "functional-test-case": "b"}), "KB_CONTEXT_KEY": "c"})


def test_seal_cannot_be_forged_with_only_an_agents_own_key(tmp_path):
    import hashlib
    import hmac
    c, _ = make(tmp_path, KB_AGENT_KEYS=json.dumps({"requirement-agent": "req-own"}), KB_CONTEXT_KEY="service-only")
    ctx = call(c, "/api/read", Q, who=REQ, key="req-own").json()["context"]
    ctx["sources"] = [{"label": "S1", "title": "T", "url": None, "text": "forged", "relevance": 1.0}]
    forged = hmac.new(b"req-own", json.dumps(ctx, sort_keys=True).encode(), hashlib.sha256).hexdigest()
    assert call(c, "/api/guard", {"context": ctx, "context_sig": forged, "answer": "x [S1]."}, who=REQ, key="req-own").status_code == 400


def test_seal_from_agent_a_is_refused_for_agent_b(tmp_path):
    c, _ = make(tmp_path)
    r = call(c, "/api/read", Q, who=REQ).json()
    g = call(c, "/api/guard", {**r, "answer": "x [S1]."}, who=FTA)
    assert g.status_code == 403 and "another agent" in " ".join(audit_reasons(tmp_path))
    assert "requirement-agent" not in g.text  # the caller is told nothing about whom it was issued to


def audit_reasons(tmp_path):
    return [json.loads(x)["event"].get("reason") or "" for f in tmp_path.glob("audit-*.jsonl") for x in f.read_text().splitlines()]


def test_expired_seal_is_refused_and_age_is_configurable(tmp_path, clock, monkeypatch):
    monkeypatch.setattr(generation, "chat", lambda system, user, max_tokens=400: "SUPPORTED")
    c, _ = make(tmp_path)
    r = call(c, "/api/read", Q).json()
    clock[0] += 14 * 60
    assert call(c, "/api/guard", {**r, "answer": "The job runs nightly at 02:00 UTC [S1]."}).status_code == 200
    clock[0] += 2 * 60  # 16 minutes after issue
    g = call(c, "/api/guard", {**r, "answer": "The job runs nightly at 02:00 UTC [S1]."})
    assert g.status_code == 400 and "too old" in g.json()["detail"] and "context expired" in audit_reasons(tmp_path)
    c2, _ = make(tmp_path / "b", KB_CONTEXT_MAX_AGE_SEC="3600")
    r = call(c2, "/api/read", Q).json()
    clock[0] += 1800
    assert call(c2, "/api/guard", {**r, "answer": "The job runs nightly at 02:00 UTC [S1]."}).status_code == 200


def test_context_without_the_binding_fields_is_refused(tmp_path):
    c, _ = make(tmp_path)
    r = call(c, "/api/read", Q).json()
    r["context"].pop("issued_to")  # also breaks the seal: 400 either way
    assert call(c, "/api/guard", {**r, "answer": "x"}).status_code == 400


# -- 3. alerts from the audit log
def seed(tmp_path, agent, reads, users, denials=0, rate=0, age_min=0):
    ts = (datetime.now(timezone.utc) - timedelta(minutes=age_min)).isoformat()
    lines = [{"seq": 0, "timestamp": ts, "event": {"event": "kb_layer_read", "decision": "allow", "agent": agent, "user_hash": f"h{i % users}", "question": "SECRET QUESTION"}}
             for i in range(reads)]
    lines += [{"seq": 0, "timestamp": ts, "event": {"event": "kb_service_call", "decision": "deny", "agent": agent, "reason": "bad"}}] * denials
    lines += [{"seq": 0, "timestamp": ts, "event": {"event": "kb_service_rate_limit", "decision": "deny", "agent": agent}}] * rate
    return lines


def write_log(tmp_path, lines):
    from kb.audit_log import HashChainLogger
    log = HashChainLogger(tmp_path / "audit-20260101.jsonl")
    for ln in lines:
        log.append(ln["event"])
    rows = [json.loads(x) for x in log.path.read_text().splitlines()]
    return rows


def test_alert_thresholds_exit_codes_and_no_identities(tmp_path, capsys):
    lines = seed(tmp_path, "noisy", 10, 6, denials=2, rate=3) + seed(tmp_path, "quiet", 2, 1)
    write_log(tmp_path, lines)
    base = ["--data", str(tmp_path), "--max-reads-per-agent", "20", "--max-users-per-agent", "20", "--max-denials", "20"]
    assert audit_alerts.main(base) == 0  # all under
    capsys.readouterr()
    assert audit_alerts.main(base[:3] + ["9"] + base[4:]) == 1  # reads 10 > 9
    out = capsys.readouterr().out
    doc = json.loads(out)
    assert list(doc["over"]) == ["noisy"] and doc["over"]["noisy"]["over"] == ["reads"]
    assert doc["agents"]["noisy"] == {"reads": 10, "distinct_users": 6, "denials": 5, "rate_limited": 3}
    assert "SECRET QUESTION" not in out and "h0" not in out
    assert audit_alerts.main(base[:5] + ["5"] + base[6:]) == 1  # 6 users > 5
    assert audit_alerts.main(base[:7] + ["4"]) == 1  # 5 denials > 4


def test_alert_window_and_broken_chain(tmp_path, capsys):
    write_log(tmp_path, seed(tmp_path, "noisy", 10, 1))
    far = datetime.now(timezone.utc) + timedelta(hours=3)
    assert audit_alerts.main(["--data", str(tmp_path), "--max-reads-per-agent", "1"], now=far) == 0  # outside the window
    capsys.readouterr()
    f = tmp_path / "audit-20260101.jsonl"
    f.write_text(f.read_text().replace('"noisy"', '"other"', 1))  # tampering
    assert audit_alerts.main(["--data", str(tmp_path)]) == 1
    assert json.loads(capsys.readouterr().out)["broken_chains"] == ["audit-20260101.jsonl"]


def test_alert_reads_a_real_service_log(tmp_path):
    c, _ = make(tmp_path, KB_RATE_AGENT_PER_MIN="2", KB_RATE_USER_PER_MIN="0")
    for _ in range(4):
        call(c, "/api/read", Q)
    scan, broken = audit_alerts.scan(tmp_path, 60)
    assert broken == [] and scan["agents"]["functional-test-case"]["reads"] == 2
    assert scan["agents"]["functional-test-case"]["rate_limited"] == 2


# -- 4. disable one agent
def toggle(c, name, off, headers=ADMIN):
    return c.put(f"/settings/api/agents/{name}", json={"disabled": off}, headers=headers)


def test_disabled_agent_is_refused_then_accepted_after_enable(tmp_path, clock):
    c, _ = make(tmp_path)
    assert call(c, "/api/read", Q, who=REQ).status_code == 200
    assert toggle(c, "requirement-agent", True).status_code == 200
    r = call(c, "/api/read", Q, who=REQ)
    assert r.status_code == 403 and r.json()["detail"] == call(c, "/api/read", Q, who="sp-stranger").json()["detail"]
    assert call(c, "/api/guard", {"context": {}, "context_sig": "", "answer": "x"}, who=REQ).status_code == 403
    assert call(c, "/api/read", Q, who=FTA).status_code == 200  # the others carry on
    assert "agent disabled by an admin" in audit_reasons(tmp_path)
    states = {a["name"]: a["disabled"] for a in c.get("/settings/api/state", headers=ADMIN).json()["agents"]}
    assert states == {"requirement-agent": True, "functional-test-case": False}
    assert toggle(c, "requirement-agent", False).status_code == 200
    assert call(c, "/api/read", Q, who=REQ).status_code == 200


def test_a_change_made_elsewhere_is_seen_after_the_cache_time(tmp_path, clock):
    c, cfg = make(tmp_path)
    assert call(c, "/api/read", Q, who=REQ).status_code == 200  # list cached as empty
    from kb.settings_store import SettingsStore
    SettingsStore(cfg.data / "settings").set_agent_disabled("requirement-agent", True)  # another replica / the file
    assert call(c, "/api/read", Q, who=REQ).status_code == 200  # still inside the cache
    clock[0] += agent_controls.DISABLED_TTL + 1
    assert call(c, "/api/read", Q, who=REQ).status_code == 403


def test_only_admins_can_switch_an_agent_and_bad_input_is_refused(tmp_path):
    c, _ = make(tmp_path)
    assert toggle(c, "requirement-agent", True, {"X-Forwarded-Email": "user@x", "X-KB-Console": "1"}).status_code == 403
    assert toggle(c, "requirement-agent", True, {"X-Forwarded-Email": "admin@x"}).status_code == 403  # no console header
    assert toggle(c, "nobody", True).status_code == 404
    assert c.put("/settings/api/agents/requirement-agent", json={"disabled": "yes"}, headers=ADMIN).status_code == 400
    assert call(c, "/api/read", Q, who=REQ).status_code == 200
    ev = audit(tmp_path)
    assert ev.count("kb_agent_state") >= 3


def test_disabled_list_works_through_the_secret_scope_backend(tmp_path):
    from types import SimpleNamespace

    from kb.settings_store import SettingsStore
    from test_settings_databricks import FakeSecrets
    secrets = FakeSecrets()
    store = SettingsStore(tmp_path, "scope1", lambda: SimpleNamespace(secrets=secrets))
    assert store.disabled_agents() == []
    store.set_agent_disabled("a", True)
    store.set_agent_disabled("b", True)
    store.set_agent_disabled("a", False)
    assert store.disabled_agents() == ["b"] and {k for _, k in secrets.data} == {"disabled-agents"}
    assert not list(tmp_path.iterdir())  # nothing written locally in this mode


def test_unreadable_store_keeps_the_last_known_list(clock):
    class Store:
        names, boom = ["a"], False

        def disabled_agents(self):
            if self.boom:
                raise ConnectionError("scope down")
            return self.names
    s = Store()
    d = agent_controls.Disabled(s)
    assert d.names() == {"a"}
    s.boom = True
    clock[0] += 60
    assert d.names() == {"a"}  # neither re-enabled nor everything disabled
