import json
import time

from kb.zerotrust.policy import PolicyDecision, PolicyStore
from kb.zerotrust.spiffe_id import parse_spiffe_id


def test_materializes_default_file_on_first_use(tmp_path):
    path = tmp_path / "policy.json"
    assert not path.exists()
    PolicyStore(path)
    assert path.exists()
    assert json.loads(path.read_text())  # non-empty, valid JSON


def test_evaluates_against_materialized_defaults(tmp_path):
    store = PolicyStore(tmp_path / "policy.json")
    agent_id = parse_spiffe_id("spiffe://kb.vkatos.internal/agent/requirement-agent")
    assert store.evaluate(agent_id, "kb.retrieval", "retrieve") == PolicyDecision.ALLOW


def test_unlisted_identity_is_denied_by_default(tmp_path):
    store = PolicyStore(tmp_path / "policy.json")
    stranger = parse_spiffe_id("spiffe://kb.vkatos.internal/agent/stranger")
    assert store.evaluate(stranger, "kb.retrieval", "retrieve") == PolicyDecision.DENY


def test_editing_the_file_changes_the_decision_without_a_reload_call(tmp_path):
    """Hot-reload: no explicit reload() needed, an mtime change picks
    itself up on the next evaluate() call — this is what makes it an
    operator-editable file instead of just JSON-instead-of-Python."""
    path = tmp_path / "policy.json"
    store = PolicyStore(path)
    stranger = parse_spiffe_id("spiffe://kb.vkatos.internal/agent/stranger")
    assert store.evaluate(stranger, "kb.retrieval", "retrieve") == PolicyDecision.DENY

    time.sleep(0.01)  # ensure a distinct mtime tick on filesystems with coarse resolution
    path.write_text(json.dumps([{"spiffe_id": stranger.as_uri(), "resource": "kb.retrieval", "action": "retrieve"}]))

    assert store.evaluate(stranger, "kb.retrieval", "retrieve") == PolicyDecision.ALLOW


def test_explicit_reload_also_works(tmp_path):
    path = tmp_path / "policy.json"
    store = PolicyStore(path)
    agent_id = parse_spiffe_id("spiffe://kb.vkatos.internal/agent/requirement-agent")

    time.sleep(0.01)
    path.write_text(json.dumps([]))  # revoke everything
    store.reload()
    assert store.evaluate(agent_id, "kb.retrieval", "retrieve") == PolicyDecision.DENY
