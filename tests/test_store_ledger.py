"""Category: deterministic unit tests for the action ledger and quota."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from src.agent.store import LedgerState, Store


def make_store(tmp_path):
    return Store(tmp_path / "agent.db")


def test_event_dedup_claims_once(tmp_path):
    s = make_store(tmp_path)
    first, prior = s.claim_event("acct", "evt-1", "m1")
    assert first is True and prior is None
    second, prior2 = s.claim_event("acct", "evt-1", "m1")
    assert second is False
    # Receipt is recorded, but the run has not completed yet.
    assert prior2["phase"] == "RECEIVED"
    s.close()


def test_event_phase_tracks_completion(tmp_path):
    s = make_store(tmp_path)
    s.claim_event("acct", "evt-1", "m1", thread_id="th")
    assert [e["event_id"] for e in s.unfinished_events("acct")] == ["evt-1"]
    s.complete_event("acct", "evt-1", "task-1", "COMPLETED")
    assert s.unfinished_events("acct") == []
    _, prior = s.claim_event("acct", "evt-1", "m1")
    assert prior["phase"] == "COMPLETED"
    assert prior["outcome_status"] == "COMPLETED"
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


def test_action_identity_is_stable_and_distinct_per_action(tmp_path):
    s = make_store(tmp_path)
    a1 = s.action_identity("acct", "task-1", "send_reply", "reply_to:m1")
    a2 = s.action_identity("acct", "task-1", "send_reply", "reply_to:m1")
    # Same logical action across restarts -> same slot (no hard-coded version).
    assert a1["action_slot"] == a2["action_slot"]
    assert a1["created"] is True and a2["created"] is False

    # A different action inside the SAME task gets its own slot and key.
    b = s.action_identity("acct", "task-1", "send_reply", "reply_to:m2")
    assert b["action_slot"] != a1["action_slot"]
    assert s.action_key(
        "acct", "task-1", "send_reply", 1, a1["action_slot"]
    ) != s.action_key("acct", "task-1", "send_reply", 1, b["action_slot"])
    s.close()


def test_two_different_actions_in_one_task_both_reserve(tmp_path):
    s = make_store(tmp_path)
    slots = [
        s.action_identity("acct", "task-1", "send_reply", f"reply_to:m{i}")
        for i in (1, 2)
    ]
    outcomes = []
    for i, ident in enumerate(slots):
        outcomes.append(
            s.reserve_action(
                account_id="acct",
                task_id="task-1",
                task_version=1,
                action_kind="send_reply",
                action_slot=ident["action_slot"],
                proposal_version=ident["proposal_version"],
                payload_digest=f"digest-{i}",
                run_id="r",
                quota_limit=10,
            )[2]
        )
    assert outcomes == ["reserved", "reserved"]
    assert s.sends_in_window("acct") == 2
    s.close()


def test_same_key_with_different_payload_is_flagged(tmp_path):
    s = make_store(tmp_path)
    ident = s.action_identity("acct", "task-1", "send_reply", "reply_to:m1")
    common = dict(
        account_id="acct",
        task_id="task-1",
        task_version=1,
        action_kind="send_reply",
        action_slot=ident["action_slot"],
        proposal_version=ident["proposal_version"],
        run_id="r",
        quota_limit=10,
    )
    assert s.reserve_action(payload_digest="first", **common)[2] == "reserved"
    # Identical content -> harmless duplicate.
    assert s.reserve_action(payload_digest="first", **common)[2] == "duplicate"
    # Diverging content under the same identity must be surfaced, never sent.
    assert s.reserve_action(payload_digest="CHANGED", **common)[2] == "payload_mismatch"
    s.close()


def test_explicit_revision_creates_a_new_attempt(tmp_path):
    s = make_store(tmp_path)
    s.action_identity("acct", "task-1", "send_reply", "reply_to:m1")
    v2 = s.bump_proposal_version("acct", "task-1", "send_reply", "reply_to:m1")
    assert v2 == 2
    assert s.action_identity("acct", "task-1", "send_reply", "reply_to:m1")[
        "proposal_version"
    ] == 2
    s.close()


def test_outcome_status_is_preserved_for_reprocessed_message(tmp_path):
    s = make_store(tmp_path)
    s.mark_message_processed("acct", "task-1", "m1", outcome_status="BLOCKED")
    prior = s.find_message_task("acct", "m1")
    assert prior["status"] == "BLOCKED"  # never upgraded to COMPLETED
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
