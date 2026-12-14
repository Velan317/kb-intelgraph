"""Real read + guard against the DEPLOYED KB service, using YOUR Atlassian sign-in (run it yourself).

    cd ~/Projects/kb-intelgraph && .venv/kb/bin/python ~/Projects/kb-intelgraph/eval/orbit/app_test.py

Sends your cached Atlassian token (~/.kb-rag-demo/oauth.json) to your own Databricks app, which deletes
it when the request ends. Prints answers only; never prints a token or the signing key.
"""
import base64, hashlib, hmac, json, os, secrets, sys, time
from pathlib import Path
sys.path.insert(0, str(Path.home() / "Projects/kb-intelgraph/kb-service/src"))
os.environ.setdefault("DATABRICKS_CONFIG_PROFILE", "company")
os.environ.setdefault("KB_LLM", "databricks:databricks-qwen3-next-80b-a3b-instruct")
import httpx
from databricks.sdk import WorkspaceClient
from kb import generation

URL = "https://<your-app>.databricksapps.com"
w = WorkspaceClient(); auth = w.config.authenticate()
key = base64.b64decode(w.secrets.get_secret("kb-service", "signing-key").value)
token = json.loads((Path.home() / ".kb-rag-demo/oauth.json").read_text())["tokens"]


def call(path, payload):
    b = json.dumps(payload).encode(); ts, nonce = str(int(time.time())), secrets.token_hex(8)
    sig = hmac.new(key, f"{ts}.{nonce}.".encode() + b, hashlib.sha256).hexdigest()
    r = httpx.post(URL + path, content=b, timeout=180, headers={**auth, "X-KB-Timestamp": ts, "X-KB-Nonce": nonce, "X-KB-Signature": sig})
    return r.status_code, (r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text[:200])


items = json.loads((Path.home() / "Projects/kb-intelgraph/eval/orbit/questions.json").read_text())["items"]
right = refused = 0
for q in items:
    t = time.time()
    code, r = call("/api/read", {"user": os.environ["KB_TEST_USER"],  # your own Atlassian email: the service refuses a token that is not this user's
                              "question": q["question"], "atlassian_token": token, "agentic": True})
    if code != 200:
        print(q["id"], "READ FAILED", code, str(r)[:160]); continue
    ctx = r["context"]; answer = ""
    if ctx["status"] == "ok":
        answer = generation.generate_answer(q["question"], [(s["label"], s["title"], s["text"]) for s in ctx["sources"]])
    code, g = call("/api/guard", {"context": ctx, "context_sig": r["context_sig"], "answer": answer}) if answer else (200, {"status": "refused", "answer": ""})
    final = (g.get("answer") or "") if code == 200 else f"GUARD FAILED {code}"
    ok = bool(q["facts"]) and all(f.lower() in final.lower() for f in q["facts"])
    right += ok; refused += (q["kind"] == "trap" and not final)
    print(f"{q['id']} {q['kind']:10} {'RIGHT' if ok else ('refused' if not final else 'check ')} {time.time()-t:4.0f}s passes={len(r.get('passes', [1]))} | {final[:110]}")
print(f"\ncorrect {right}/16   traps refused {refused}/4")
