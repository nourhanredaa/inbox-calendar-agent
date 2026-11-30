"""Actual outbound messages preserve task language and grounded promises."""
import json
import pytest
from src.agent import message_text
from src.agent.state import SlotSelection, SchedulingDraft
from src.agent.followup import FollowUpSweeper
from tests.conftest import SchedulingFakeModel
from tests.test_scheduling_acceptance import deliver, outbound, events

AR_ASK = 'عايزة اجتماع نص ساعة بكرة بعد الضهر بتوقيت القاهرة. اقترح عليّا وقتين.'

@pytest.mark.parametrize('reply', ['التاني مناسب', 'Option 2 works for me.'])
def test_arabic_language_survives_new_app_and_short_reply(app_factory, reply):
    model = SchedulingFakeModel(body='Dear [Recipient], I will send a calendar invitation.')
    app = app_factory(model=model)
    first = app.run_event(deliver(app, AR_ASK))
    assert first['status'] == 'WAITING_FOR_REPLY'
    slots = app.store.offered_slots(first['task_id'])
    task = app.store.get_task(first['task_id'])
    assert json.loads(task['state_json'])['conversation_language'] == 'ar'
    model.selection = SlotSelection(slot_id=slots[1]['slot_id'], ordinal=2, ambiguous=False, reason='second')
    restarted = app_factory(model=model)
    final = restarted.run_event(deliver(restarted, reply))
    assert final['status'] == 'COMPLETED'
    assert len(events(restarted)) == 1
    assert events(restarted)[0]['start_utc'] == slots[1]['start_utc']
    sent = outbound(restarted)
    assert len(sent) == 2
    assert 'دي المواعيد المتاحة' in sent[0]['body']
    assert 'تم حجز الموعد في تقويم صاحب الحساب' in sent[1]['body']
    for m in sent:
        assert message_text.AR_DISCLOSURE in m['body']
        assert not message_text.unsafe_prose(m['body'])


def test_arabic_ambiguity_asks_in_arabic(app_factory):
    model = SchedulingFakeModel()
    app = app_factory(model=model)
    app.run_event(deliver(app, AR_ASK))
    result = app.run_event(deliver(app, 'الأول أو التاني مش متأكدة'))
    assert result['status'] == 'NEEDS_CLARIFICATION'
    assert not events(app)
    assert 'ممكن تحددي اختيار واحد' in outbound(app)[-1]['body']


class DraftUnavailable(SchedulingFakeModel):
    def call(self, schema, *args, **kwargs):
        if schema is SchedulingDraft:
            raise RuntimeError('draft unavailable')
        return super().call(schema, *args, **kwargs)


def test_arabic_fallback_and_followup(app_factory):
    app = app_factory(model=DraftUnavailable())
    first = app.run_event(deliver(app, AR_ASK))
    assert first['status'] == 'WAITING_FOR_REPLY'
    assert 'أهلًا' in outbound(app)[0]['body']
    # Exercise the actual fixed-wording follow-up renderer with persisted state.
    sweeper = object.__new__(FollowUpSweeper)
    sweeper.cfg = app.config
    body = sweeper._compose(app.store.get_task(first['task_id']))
    assert 'بفكّرك' in body and message_text.AR_DISCLOSURE in body


@pytest.mark.parametrize('bad', ['Dear [Recipient]', 'I sent you a calendar invite.', 'I added it to your calendar.', 'Hello {name}'])
def test_english_bad_prose_rebuilt(app_factory, bad):
    app = app_factory(model=SchedulingFakeModel(body=bad))
    result = app.run_event(deliver(app, 'Could we have a meeting next week?'))
    assert result['status'] == 'WAITING_FOR_REPLY'
    body = outbound(app)[0]['body']
    assert 'Hello' in body
    assert not message_text.unsafe_prose(body)
    assert 'confirm here by email' in body


def test_localized_disclosure_is_required_not_removed(app_factory):
    from src.agent.policy import check_send_reply
    app = app_factory()
    p = app.config.policy
    args = dict(policy=p, recipient=p.allowed_recipients[0], original_sender=p.allowed_recipients[0], subject='Meeting', evidence=[{'source_kind':'message','source_id':'m'}], approved_fact_ids=set(),message_ids={'m'},task_version_at_proposal=1,current_task_version=1,already_replied_to_message=False)
    assert check_send_reply(body='أهلًا\n'+message_text.AR_DISCLOSURE, **args).allowed
    assert not check_send_reply(body='أهلًا', **args).allowed
