"""Fetch the ORBIT test pages live through the KB's own read-only connector and save an intelgraph page export."""
import asyncio, json, sys
from pathlib import Path
from kb.confluence_connector import fetch_by_ids
IDS = {"41484482": "Orbit Notify Service Overview", "41549825": "Delivery Retry Policy", "41582593": "Tenant Rate Limiting",
       "41615361": "Message Template Rendering", "41124197": "Quiet Hours", "41549841": "Provider Webhook Signature Verification",
       "41615377": "Runbook: Dead-Letter Queue Alerts", "41549857": "Release Notes 1.4",
       "41615393": "Data Retention for Delivery Records", "41484498": "ADR-003: Token Bucket for Rate Limiting",
       "41648130": "messy 1", "41615409": "messy 2", "41680897": "messy 3", "41549873": "generated from code"}
pages = asyncio.run(fetch_by_ids(list(IDS)))
out = [{"id": p["id"], "title": p["title"], "spaceKey": "ORBIT", "body": {"storage": {"value": p["body"]}},
        "_links": {"webui": f"/spaces/ORBIT/pages/{p['id']}"}} for p in pages]
Path(sys.argv[1]).write_text(json.dumps(out, indent=1))
print(len(out), "pages;", sum(len(p["body"]) for p in pages), "chars;", sorted(set(IDS) - {p["id"] for p in pages}) or "none missing")
print("sample:", pages[0]["title"], "|", pages[0]["body"][:160].replace("\n", " "))
