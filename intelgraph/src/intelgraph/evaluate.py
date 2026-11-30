"""Accuracy check against a gold set of hand-verified facts. Run on every build; fail on regressions.

Gold file: {"checks": [ ... ]}, each check one of
  {"id", "edge": {"src", "dst", "rel"?}, "expect": true|false}      file-level link as drawn in the map
  {"id", "feature_link": {"feature", "file"}, "expect": true|false}  does the feature include this file
  {"id", "impact": "<node id>", "includes_repos": [...], "excludes_repos": [...]}
Feature links give precision and recall; every check must pass.
"""
import json
from pathlib import Path

from .store import Store
from .ui import View


def run(store: Store, gold_path: Path) -> dict:
    checks = json.loads(Path(gold_path).read_text())["checks"]
    v = View(store)
    results, tp, fp, fn, tn = [], 0, 0, 0, 0
    for c in checks:
        if "edge" in c:
            e = c["edge"]
            link = v.adj.get(e["src"], {}).get(e["dst"])
            got = bool(link) and (not e.get("rel") or e["rel"] in link["detail"])
            ok, detail = got == c["expect"], f"link {'present' if got else 'absent'}"
        elif "feature_link" in c:
            fl = c["feature_link"]
            got = fl["file"] in v.adj.get(fl["feature"], {})
            exp = c["expect"]
            tp, fp, fn, tn = tp + (got and exp), fp + (got and not exp), fn + (not got and exp), tn + (not got and not exp)
            ok, detail = got == exp, f"feature link {'present' if got else 'absent'}"
        elif "impact" in c:
            r = v.impact(c["impact"])
            missing = [x for x in c.get("includes_repos", []) if x not in r["repos"]]
            extra = [x for x in c.get("excludes_repos", []) if x in r["repos"]]
            ok, detail = not missing and not extra, f"repos {r['repos']}" + (f"; missing {missing}" if missing else "") + (
                f"; should not reach {extra}" if extra else "")
        else:
            ok, detail = False, "unknown check type"
        results.append({"id": c.get("id", "?"), "ok": ok, "detail": detail})
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    return {"passed": sum(r["ok"] for r in results), "total": len(results), "precision": precision,
            "recall": recall, "failures": [r for r in results if not r["ok"]], "results": results}
