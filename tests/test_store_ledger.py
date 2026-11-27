"""Category: deterministic unit tests for the action ledger and quota."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from src.agent.store import LedgerState, Store


def make_store(tmp_path):
    return Store(tmp_path / "agent.db")


def test_event_dedup_claims_once(tmp_path):
    s = make_store(tmp_path)
    assert s.claim_event("acct", "evt-1", "m1") is True
    assert s.claim_event("acct", "evt-1", "m1") is False
    s.close()


def test_action_key_is_deterministic(tmp_path):
    s = make_store(tmp_path)
    k1 = s.action_key("a", "t", "send_reply", 1)
    k2 = s.action_key("a", "t", "send_reply", 1)
    assert k1 == k2
    assert s.action_key("a", "t", "send_reply", 2) != k1
    s.close()


def test_reserve_action_is_idempotent(tmp_path):
    s = make_store(tmp_path)
    args = dict(
        account_id="a",
        task_id="t",
        task_version=1,
        action_kind="send_reply",
        proposal_version=1,
        payload_digest="d",
        run_id="r",
        quota_limit=10,
    )
    key1, existing1, out1 = s.reserve_action(**args)
    key2, existing2, out2 = s.reserve_action(**args)
    assert out1 == "reserved" and existing1 is None
    assert out2 == "duplicate" and existing2 is not None and key1 == key2
    assert s.sends_in_window("a") == 1  # quota reserved only once
    s.close()


def test_quota_cannot_be_exceeded_under_concurrency(tmp_path):
    s = make_store(tmp_path)
    limit = 5

    def attempt(i: int):
        return s.reserve_action(
            account_id="a",
            task_id=f"task-{i}",
            task_version=1,
            action_kind="send_reply",
            proposal_version=1,
            payload_digest="d",
            run_id="r",
            quota_limit=limit,
        )[2]

    with ThreadPoolExecutor(max_workers=12) as pool:
        outcomes = list(pool.map(attempt, range(12)))

    assert outcomes.count("reserved") == limit
    assert outcomes.count("quota_exceeded") == 12 - limit
    assert s.sends_in_window("a") == limit
    s.close()


def test_failed_action_releases_quota(tmp_path):
    s = make_store(tmp_path)
    key, _, _ = s.reserve_action(
        account_id="a",
        task_id="t",
        task_version=1,
        action_kind="send_reply",
        proposal_version=1,
        payload_digest="d",
        run_id="r",
        quota_limit=1,
    )
    assert s.sends_in_window("a") == 1
    s.set_action_state(key, LedgerState.FAILED, error_category="provider_rejected")
    assert s.sends_in_window("a") == 0
    s.close()


def test_pending_actions_reports_unresolved_entries(tmp_path):
    s = make_store(tmp_path)
    key, _, _ = s.reserve_action(
        account_id="a",
        task_id="t",
        task_version=1,
        action_kind="send_reply",
        proposal_version=1,
        payload_digest="d",
        run_id="r",
    )
    s.set_action_state(key, LedgerState.IN_FLIGHT)
    assert [e.action_key for e in s.pending_actions()] == [key]
    s.set_action_state(key, LedgerState.SUCCEEDED, provider_id="out-1")
    assert s.pending_actions() == []
    s.close()
