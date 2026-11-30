"""Grounded bilingual scheduling messages; model prose cannot add promises."""
import json
import re

AR_DISCLOSURE = '— أُرسلت هذه الرسالة تلقائيًا بواسطة مساعد المواعيد لصاحب الحساب. يمكن التواصل مع شخص بالرد على هذه المحادثة.'


def task_language(task, body=''):
    try:
        saved = json.loads(task.get('state_json') or '{}').get('conversation_language')
    except (TypeError, ValueError):
        saved = None
    if saved in ('ar', 'en'):
        return saved
    return 'ar' if re.search(r'[\u0621-\u064a]', body) else 'en'


def disclosure(language, english):
    return AR_DISCLOSURE if language == 'ar' else english


def offer(options, language, english_disclosure):
    if language == 'ar':
        return f'أهلًا،\n\nدي المواعيد المتاحة:\n\n{options}\n\nاختاري الموعد المناسب، وبعد الحجز هبعتلك تأكيد هنا.\n\n{AR_DISCLOSURE}'
    return f'Hello,\n\nHere are the available times:\n\n{options}\n\nReply with your preferred option. After booking it in the owner’s calendar, I will confirm here by email.\n\n{english_disclosure}'


def confirmation(label, language, english_disclosure):
    if language == 'ar':
        return f'تم حجز الموعد في تقويم صاحب الحساب:\n\n{label}\n\n{AR_DISCLOSURE}'
    return f'Your meeting is booked in the owner’s calendar:\n\n{label}\n\n{english_disclosure}'


def clarification(questions, language, english_disclosure, facts=None):
    if language != 'ar':
        return 'Hello,\n\n' + '\n'.join(questions) + '\n\n' + english_disclosure
    translated = []
    for q in questions:
        low = q.lower()
        if 'timezone' in low or 'time zone' in low:
            zones = re.findall(r'[A-Za-z_]+/[A-Za-z_]+', q)
            translated.append('محتاجة تحديد المنطقة الزمنية المقصودة' + (' (' + '، '.join(dict.fromkeys(zones)) + ')' if zones else '') + '. ممكن توضحيها؟')
        elif 'length' in low or 'duration' in low or 'minute' in low:
            translated.append('ممكن تحددي مدة الاجتماع بالدقائق، بحيث تكون موجبة ومن مضاعفات 5 وضمن الحدود المسموحة؟')
        elif 'more than one calendar invitation' in low:
            translated.append('فيه أكتر من دعوة تقويم مرفقة. أي دعوة تقصدي أشتغل عليها؟')
        elif 'before it starts' in low:
            translated.append('نهاية الدعوة قبل بدايتها. ممكن تصححي وقت البداية والنهاية؟')
        elif 'not a date' in low or 'not a date that exists' in low or 'date that exists' in low:
            stamps = re.findall(r'\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2})?', q)
            translated.append('التاريخ المكتوب غير صالح: ' + '، '.join(stamps) + '. ممكن تبعتي التاريخ الصحيح؟')
        elif 'invitation' in low:
            translated.append('بيانات دعوة التقويم غير واضحة. ممكن تحددي التاريخ ووقت البداية والنهاية والمنطقة الزمنية؟')
        elif any(w in low for w in ('option', 'proposal', 'prefer', 'which single', 'which of the times', 'proposed times', 'offered times')):
            translated.append('مش واضح أي موعد تقصدي. ممكن تحددي اختيار واحد بتاريخ ووقت واضحين؟')
        elif 'free time' in low or 'available' in low:
            translated.append('مفيش موعد متاح يطابق الطلب داخل ساعات العمل. ممكن تقترحي يوم أو فترة تانية؟')
        elif any(w in low for w in ('daylight', 'twice', 'does not exist', 'clock change')):
            translated.append('الوقت المحلي قد يكون متكررًا أو غير موجود بسبب تغيير الساعة. ممكن تحددي وقتًا آخر أو فرق التوقيت المقصود؟')
        else:
            translated.append('ممكن تحددي اليوم ووقت البداية المطلوبين بوضوح؟')
    return 'أهلًا،\n\n' + '\n'.join(dict.fromkeys(translated)) + '\n\n' + AR_DISCLOSURE


def followup(language, english_disclosure):
    if language == 'ar':
        return 'بفكّرك بالمواعيد المقترحة في المحادثة. هل أي منها لسه مناسب، ولا تفضّلي يوم أو وقت تاني؟\n\n' + AR_DISCLOSURE
    return 'Just checking in on the times I proposed earlier in this thread — let me know if any still work, or suggest a different time.\n\n' + english_disclosure


def unsafe_prose(body):
    """Reject unresolved template fields and claims of attendee invitations."""
    return bool(re.search(r"\[[^]\n]+\]|\{[^}\n]+\}|<[^>\n]+>|invitation|\binvite[ds]?\b|your calendar|دعوة|دعوات|تقويمك", body, re.I))
