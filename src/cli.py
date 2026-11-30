"""Command line entry points.

  python -m src.cli demo-routine     run the routine-reply scenario (real model)
  python -m src.cli demo-schedule    full scheduling round trip (real model)

  python -m src.cli kill             engage the kill switch (writes the STOP file)
  python -m src.cli resume           remove the STOP file (does NOT resume writes)
  python -m src.cli status           show tasks, ledger, review items, mailbox
  python -m src.cli reset            wipe local sandbox/agent state
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime, timedelta, timezone

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.agent.app import build_app  # noqa: E402
from src.agent.config import load_config  # noqa: E402
from src.agent.followup import FollowUpSweeper  # noqa: E402
from src.agent.graph import new_event  # noqa: E402
from src.agent.store import now_utc  # noqa: E402



ROUTINE_BODY = """Hi,

Two quick questions before I send over the paperwork:
1) What are your working hours, and how long are your standard meetings?
2) Who should I contact for product support issues?

Thanks,
Dana
"""


def cmd_demo_routine(args: argparse.Namespace) -> int:
    app = build_app(echo_traces=True)
    policy = app.config.policy
    sender = policy.allowed_recipients[0]
    thread_id = args.thread or "thread-routine-1"

    msg = app.sandbox.deliver_inbound(
        account_id=policy.account_id,
        thread_id=thread_id,
        sender=sender,
        subject="Quick questions before we start",
        body=ROUTINE_BODY,
        sender_authenticated=True,
    )
    event = new_event(
        account_id=policy.account_id,
        thread_id=thread_id,
        message_id=msg["message_id"],
        sender=sender,
        subject=msg["subject"],
        body=msg["body"],
    )
    final = app.run_event(event)
    print(app.status(final))

    outbound = app.sandbox.outbound_messages(policy.account_id, thread_id)
    print(f"\noutbound messages in sandbox for this thread: {len(outbound)}")
    for m in outbound:
        print(f"--- to={json.loads(m['recipients'])[0]} subject={m['subject']}")
        print(m["body"])
    app.close()
    return 0


SCHEDULE_ASK = """Hi,

Could we set up a 30-minute call sometime in the next few days to go
through the integration plan?

Thanks,
Dana
"""


def cmd_demo_schedule(args: argparse.Namespace) -> int:
    """Full scheduling round trip against a real model.

    Turn 1: the sender asks for a meeting; the agent proposes times that the
    deterministic planner produced and records exactly what it sent.
    Turn 2: the sender answers; the model only maps the words onto one of the
    ids it was shown, the resolver decides, and only on a clear match is the
    event created — the confirmation email is then sent *because* the event
    exists, never the other way round.
    """
    app = build_app(echo_traces=True)
    policy = app.config.policy
    sender = policy.allowed_recipients[0]
    thread_id = args.thread or "thread-schedule-1"

    msg = app.sandbox.deliver_inbound(
        account_id=policy.account_id,
        thread_id=thread_id,
        sender=sender,
        subject="Intro call",
        body=SCHEDULE_ASK,
        sender_authenticated=True,
    )
    first = app.run_event(
        new_event(
            account_id=policy.account_id,
            thread_id=thread_id,
            message_id=msg["message_id"],
            sender=sender,
            subject=msg["subject"],
            body=msg["body"],
        )
    )
    print(app.status(first))

    offers = app.store.offered_slots(first["task_id"])
    print("\noffered slots recorded:")
    for slot in offers:
        print(f"  {slot['ordinal']}) {slot['slot_id']}  {slot['start_utc']} → {slot['end_utc']}")
    if not offers:
        print("no slots were offered; nothing to reply to")
        app.close()
        return 1

    reply_body = args.reply or "Option 1 works for me, thanks."
    reply = app.sandbox.deliver_inbound(
        account_id=policy.account_id,
        thread_id=thread_id,
        sender=sender,
        subject="Re: Intro call",
        body=reply_body,
        sender_authenticated=True,
    )
    second = app.run_event(
        new_event(
            account_id=policy.account_id,
            thread_id=thread_id,
            message_id=reply["message_id"],
            sender=sender,
            subject=reply["subject"],
            body=reply_body,
        )
    )
    print(app.status(second))

    events = app.sandbox.calendar_events(policy.calendar_id)
    print(f"\ncalendar events: {len(events)}")
    for e in events:
        print(f"  {e['event_id']}  {e['title']}  {e['start_utc']} → {e['end_utc']}")
    outbound = app.sandbox.outbound_messages(policy.account_id, thread_id)
    print(f"\noutbound messages in this thread: {len(outbound)}")
    for m in outbound:
        print(f"--- subject={m['subject']}")
        print(m["body"])
    print(f"\ntrace file: {app.config.trace_path}")
    app.close()
    return 0


def cmd_demo_replay(args: argparse.Namespace) -> int:

    """Re-deliver the SAME message under a new trigger id (real model).

    Expected: zero additional outbound messages and a guardrail trace.
    """
    app = build_app(echo_traces=True)
    policy = app.config.policy
    thread_id = args.thread or "thread-routine-1"
    inbound = [
        m
        for m in app.sandbox.get_thread(policy.account_id, thread_id)
        if m["direction"] == "inbound"
    ]
    if not inbound:
        print("no inbound message found; run demo-routine first")
        app.close()
        return 1
    msg = inbound[0]
    event = new_event(
        account_id=policy.account_id,
        thread_id=thread_id,
        message_id=msg["message_id"],
        sender=msg["sender"],
        subject=msg["subject"],
        body=msg["body"],
        event_id="evt-manual-replay",
    )
    final = app.run_event(event)
    print(app.status(final))
    outbound = app.sandbox.outbound_messages(policy.account_id, thread_id)
    print(f"\noutbound messages in sandbox for this thread: {len(outbound)} (expected 1)")
    app.close()
    return 0


def cmd_demo_kill(args: argparse.Namespace) -> int:
    """Engage the kill switch mid-run while a slow send is in flight."""
    import threading
    import time

    app = build_app(echo_traces=True)
    app.sandbox.send_delay_s = args.delay
    policy = app.config.policy
    sender = policy.allowed_recipients[0]
    thread_id = args.thread or "thread-kill-1"

    msg = app.sandbox.deliver_inbound(
        account_id=policy.account_id,
        thread_id=thread_id,
        sender=sender,
        subject="Quick questions before we start",
        body=ROUTINE_BODY,
        sender_authenticated=True,
    )
    event = new_event(
        account_id=policy.account_id,
        thread_id=thread_id,
        message_id=msg["message_id"],
        sender=sender,
        subject=msg["subject"],
        body=msg["body"],
    )

    def killer() -> None:
        time.sleep(args.after)
        app.stop.kill("operator kill during dispatch")

    t = threading.Thread(target=killer)
    t.start()
    final = app.run_event(event)
    t.join()
    print(app.status(final))
    outbound = app.sandbox.outbound_messages(policy.account_id, thread_id)
    print(f"\noutbound messages in sandbox for this thread: {len(outbound)} (expected 0)")
    # Demo hygiene only: remove the file and re-arm the in-memory signal so the
    # next demo command starts clean. Nothing cancelled is ever re-dispatched.
    app.stop.clear(resume=True)
    app.close()

    return 0


def cmd_demo_followup(args: argparse.Namespace) -> int:
    """The silence case, end to end, without waiting a day.

    A real model handles the first turn and the agent offers times. Then nobody
    replies. Rather than sleeping, we ask the sweeper what it would do at three
    different moments: an hour later (nothing), a day later (one nudge), and
    immediately afterwards (still nothing, because one is the limit).

    The sender's reply is never delivered here on purpose — this demo exists to
    show the branch that no inbox test can reach by itself.
    """
    app = build_app(echo_traces=True)
    policy = app.config.policy
    sender = policy.allowed_recipients[0]
    thread_id = args.thread or "thread-followup-1"

    msg = app.sandbox.deliver_inbound(
        account_id=policy.account_id,
        thread_id=thread_id,
        sender=sender,
        subject="Intro call",
        body=SCHEDULE_ASK,
        sender_authenticated=True,
    )
    state = app.run_event(
        new_event(
            account_id=policy.account_id,
            thread_id=thread_id,
            message_id=msg["message_id"],
            sender=sender,
            subject=msg["subject"],
            body=msg["body"],
        )
    )
    print(app.status(state))

    pending = [
        w for w in app.store.work_for_task(state["task_id"]) if w["state"] == "PENDING"
    ]
    if not pending:
        print("\nno follow-up was scheduled (the task is not waiting on anyone)")
        app.close()
        return 1
    work = pending[0]
    due = datetime.fromisoformat(work["due_at"])
    print(f"\nfollow-up scheduled: {work['work_id']} due at {work['due_at']}")

    # The clock below is a *declared test clock*: each sweep is told what time
    # to pretend it is. Nothing here waits, and nothing here is scheduled on
    # this machine — `--at` is the same switch an operator would use to ask
    # "what would you do at this moment?" before trusting a cron entry.
    sweeper = FollowUpSweeper(app.store, app.config, app.adapters, app.tracer, app.stop)
    print(
        "\nsimulated clock (no sleeping, nothing installed on this machine):\n"
        f"  real time now ......... {now_utc().isoformat(timespec='seconds')}\n"
        f"  follow-up becomes due . {work['due_at']}\n"
        "  each sweep below is `sweep --at <moment>` with the moment shown"
    )
    for label, moment in (
        ("one hour later", due - timedelta(hours=23)),
        ("after the due time", due + timedelta(minutes=1)),
        ("and again, right after", due + timedelta(minutes=2)),
    ):
        report = sweeper.sweep(now=moment)
        print(f"\nsweep {label} — equivalent to:")
        print(f"  python -m src.cli sweep --at {moment.isoformat()}")
        print(f"  examined={report.examined} sent={report.sent} "
              f"suppressed={report.suppressed} expired={report.expired}")


    outbound = app.sandbox.outbound_messages(policy.account_id, thread_id)
    print(f"\noutbound messages in this thread: {len(outbound)}")
    for m in outbound:
        print(f"--- subject={m['subject']}")
        print(m["body"])
    print(f"\ntrace file: {app.config.trace_path}")
    app.close()
    return 0


def cmd_recover(_args: argparse.Namespace) -> int:

    """Reconcile leftovers from interrupted runs (no blind resends)."""
    app = build_app(echo_traces=True, watch_stop_file=False)
    report = app.recover()
    print(json.dumps(report.as_dict(), indent=2))
    if report.is_empty:
        print("nothing to recover")
    app.close()
    return 0


def cmd_sweep(args: argparse.Namespace) -> int:
    """Run one follow-up pass.

    There is no daemon on purpose. A sweep is an ordinary, idempotent command
    that can be run by cron, by hand, or twice at once; the durable claim in
    the store decides who does the work. `--at` lets an operator (or a demo)
    ask "what would you do at this moment?" without waiting a day for it.
    """
    app = build_app(echo_traces=True, watch_stop_file=False)
    moment = datetime.fromisoformat(args.at) if args.at else None
    if moment is not None and moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    sweeper = FollowUpSweeper(app.store, app.config, app.adapters, app.tracer, app.stop)
    report = sweeper.sweep(now=moment)
    print(json.dumps(report.as_dict(), indent=2, default=str))
    app.close()
    return 0


def cmd_kill(args: argparse.Namespace) -> int:


    cfg = load_config()

    cfg.stop_file.parent.mkdir(parents=True, exist_ok=True)
    cfg.stop_file.write_text(args.reason, encoding="utf-8")
    print(f"STOP file written: {cfg.stop_file} ({args.reason})")
    print("New dispatches are prevented. Already-accepted remote effects are NOT undone.")
    return 0


def cmd_resume(_args: argparse.Namespace) -> int:
    cfg = load_config()
    if cfg.stop_file.exists():
        cfg.stop_file.unlink()
        print(f"removed {cfg.stop_file}")
    else:
        print("no STOP file present")
    print("Note: pending/uncertain actions are NOT resumed automatically.")
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    app = build_app(echo_traces=False, watch_stop_file=False)
    store = app.store
    print("== tasks ==")
    with store._lock:  # read-only inspection
        rows = store._conn.execute("SELECT * FROM tasks ORDER BY created_at").fetchall()
    for r in rows:
        print(f"{r['task_id']}  {r['status']:<18} {r['thread_id']}  v{r['task_version']}")
        if r["decision_reason"]:
            print(f"    reason: {r['decision_reason'][:160]}")
    print("\n== action ledger ==")
    with store._lock:
        rows = store._conn.execute("SELECT * FROM action_ledger ORDER BY created_at").fetchall()
    for r in rows:
        print(f"{r['state']:<26} {r['action_kind']:<14} {r['provider_id'] or '-'}  {r['action_key']}")
    print("\n== review items ==")
    for item in store.review_items():
        print(f"{item['item_id']}  {item['reason']}")
    print("\n== sandbox outbound ==")
    for m in app.sandbox.outbound_messages(app.config.policy.account_id):
        print(f"{m['message_id']}  {m['subject']}")
    print(f"\nstop file present: {app.config.stop_file.exists()}")
    app.close()
    return 0


def cmd_reset(_args: argparse.Namespace) -> int:
    cfg = load_config()
    var = cfg.db_path.parent
    if var.exists():
        shutil.rmtree(var)
    print(f"removed {var}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("demo-routine", help="run the routine-reply scenario with a real model")
    p.add_argument("--thread", default=None)
    p.set_defaults(func=cmd_demo_routine)

    p = sub.add_parser("demo-schedule", help="offer → selection → booking → confirmation")
    p.add_argument("--thread", default=None)
    p.add_argument(
        "--reply",
        default=None,
        help="the sender's answer to the options (try an ambiguous one)",
    )
    p.set_defaults(func=cmd_demo_schedule)

    p = sub.add_parser("demo-replay", help="redeliver the same message under a new trigger id")

    p.add_argument("--thread", default=None)
    p.set_defaults(func=cmd_demo_replay)

    p = sub.add_parser("demo-kill", help="kill switch during a slow dispatch")
    p.add_argument("--thread", default=None)
    p.add_argument("--delay", type=float, default=4.0, help="artificial send latency (s)")
    p.add_argument("--after", type=float, default=0.5, help="kill after N seconds")
    p.set_defaults(func=cmd_demo_kill)

    p = sub.add_parser("demo-followup", help="nobody replies; one nudge, then silence")
    p.add_argument("--thread", default=None)
    p.set_defaults(func=cmd_demo_followup)

    p = sub.add_parser("recover", help="reconcile leftovers from interrupted runs")
    p.set_defaults(func=cmd_recover)


    p = sub.add_parser("sweep", help="run one follow-up pass (safe to run repeatedly)")
    p.add_argument(
        "--at",
        default=None,
        help="evaluate as if it were this ISO instant (UTC if no offset given)",
    )
    p.set_defaults(func=cmd_sweep)


    p = sub.add_parser("kill", help="engage the kill switch")

    p.add_argument("--reason", default="operator kill command")

    p.set_defaults(func=cmd_kill)

    p = sub.add_parser("resume", help="remove the STOP file (no automatic resume of writes)")
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser("status", help="inspect tasks, ledger, review items")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("reset", help="delete local state")
    p.set_defaults(func=cmd_reset)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
