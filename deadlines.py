"""Find an application deadline and prove it, without guessing.

Measured on 13 Nov - 25 Dec 2026: 80 of 143 published grants had no deadline.
The causes handled here: official pages put the date before the label or
on the next line, announcements omit the year, and a correct AI date was thrown
away unless its quote repeated the word "deadline". On 1 Jan 2027 three posts
still had no date: the announcement was cut to 1800 characters before it was
read. `listing_deadline` therefore takes the whole article.
"""

import re
from collections import Counter
from datetime import datetime, timedelta, timezone

from filters import _DATE_PATTERNS, _MONTHS, _try_build, dates_in

LABEL = re.compile(
    r"deadline|apply\s+by|closing\s+date|clos(?:es?|ing)\s+on|last\s+date|due\s+(?:by|date|on)"
    r"|applications?\s+(?:are\s+|is\s+)?(?:due|close[sd]?)\b|on\s+or\s+before|no\s+later\s+than"
    r"|(?:submitted|submit(?:\s+\w+){0,4}|received|completed)\s+(?:by|before)\b"
    r"|applications?\s+(?:are\s+|will\s+be\s+)?(?:open|accepted|welcome)\s+(?:until|till|through)|open\s+until"
    r"|application\s+(?:period|window)"
    r"|oxirgi\s+(?:muddat|sana|kun)|so.nggi\s+(?:muddat|sana)|muddati?\b"
    r"|срок\s+подачи|крайний\s+срок|при[её]м\s+заявок\s+до|дедлайн", re.I)
# "15-yanvargacha", "2027-yil 15-yanvarga qadar": a deadline only on a line about
# applying. "30-iyungacha tamomlaydigan nomzodlar" is a graduation date.
UZ_UNTIL = re.compile(r"(?:(20\d{2})[\s-]*yil(?:ning)?\s+)?(\d{1,2})[\s-]*([a-z]{3,9}?)(?:gacha|ga\s+qadar)\b", re.I)
UZ_APPLY = re.compile(r"ariza|hujjat|topshir|yubor|ro.yxatdan|qabul|muddat|ulgur|deadline", re.I)
UZ_YEAR_FIRST = re.compile(r"\b(20\d{2})[\s-]*yil(?:ning)?,?\s+(\d{1,2})[\s-]*([a-z]{3,8})", re.I)
NOT_APPLICATION = re.compile(
    r"\b(?:event\s+(?:starts?|dates?)|programme?\s+(?:starts?|begins?|dates?)|course\s+starts?"
    r"|(?:results?|winners?|decisions?)\s+(?:will|are|announce)|arrival|start\s+date"
    r"|(?:referees?|references?|recommendation|enrol(?:l)?ment|payment|visa|deposit)\b)", re.I)
RANGE = re.compile(r"application\s+(?:period|window)|(?:open|accepted|welcome)\s+(?:until|till|through)", re.I)
DAY_MONTH = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?(?:\s+(?:of\s+)?|\s*[-–]\s*)([a-zа-яё]{3,9})\b(?!,?\s*\d{4})", re.I)
MONTH_DAY = re.compile(r"\b([a-z]{3,9})\s+(\d{1,2})(?:st|nd|rd|th)?\b(?!\s*[,\d]\s*\d{3,4}|\s+\d{4}|\s*:)", re.I)
LISTING_HORIZON = timedelta(days=270)
OFFICIAL_HORIZON = timedelta(days=200)


def _now():
    return datetime.now(timezone.utc)


def _month(name):
    name = name.lower()
    return _MONTHS.get(name) or next((v for k, v in _MONTHS.items() if len(k) >= 4 and name.startswith(k)), None)


def _full_dates(chunk):
    found = list(dates_in(chunk))
    for year, day, month in UZ_YEAR_FIRST.findall(chunk):
        date = _month(month) and _try_build(int(year), _month(month), int(day))
        if date and date >= _now():
            found.append(date)
    return found


def _yearless(chunk, horizon):
    """The next occurrence of a day and month, when it is near enough to trust."""
    now, found = _now(), []
    pairs = [(d, m) for d, m in DAY_MONTH.findall(chunk)] + [(d, m) for m, d in MONTH_DAY.findall(chunk)]
    for day, name in pairs:
        month = _MONTHS.get(name.lower())
        if not month:
            continue
        for year in (now.year, now.year + 1):
            date = _try_build(year, month, int(day))
            if date and now <= date <= now + horizon:
                found.append(date)
                break
    return found


def _has_date(chunk):
    """Any complete date, past ones included: the label already has its answer."""
    return any(p.search(chunk) for p in _DATE_PATTERNS) or bool(UZ_YEAR_FIRST.search(chunk))


def _windows(text):
    """The text that belongs to each label: after it, before it, then next line."""
    for match in LABEL.finditer(text):
        start = text.rfind("\n", 0, match.start()) + 1
        end = text.find("\n", match.end())
        end = len(text) if end < 0 else end
        after = NOT_APPLICATION.split(text[match.start():min(end, match.end() + 140)], maxsplit=1)[0]
        before = text[max(start, match.start() - 60):match.start()]
        following = text[end + 1:end + 81].split("\n", 1)[0] if end < len(text) else ""
        yield match, (after, before, "" if NOT_APPLICATION.search(following) else following)


def _open_dates(text, yearless):
    """Every open labelled (datetime, snippet), in text order; full dates win."""
    text = str(text or "")
    exact, inferred = [], []
    for match, windows in _windows(text):
        for chunk in windows:
            dates = _full_dates(chunk)
            if dates:
                # "1 October - 15 January" is a period: its end is the deadline.
                date = max(dates) if RANGE.search(match.group(0)) else min(dates)
                exact.append((date, chunk.strip()))
                break
            if _has_date(chunk):
                break                        # this label's own date has passed
            if yearless:
                dates = _yearless(chunk, yearless)
                if dates:
                    inferred.append((max(dates) if RANGE.search(match.group(0)) else min(dates), chunk.strip()))
                    break
    apply_lines = "\n".join(line for line in text.splitlines() if UZ_APPLY.search(line))
    for year, day, name in UZ_UNTIL.findall(apply_lines):
        month = _MONTHS.get(name.lower())
        if month and year:
            date = _try_build(int(year), month, int(day))
            if date and date >= _now():
                exact.append((date, f"{year}-yil {day}-{name}gacha"))
        elif month and yearless:
            inferred += [(d, f"{day}-{name}gacha") for d in _yearless(f"{day}-{name}", yearless)]
    return exact or inferred


def find_deadline(text, *, yearless=None):
    """(datetime, snippet) of the nearest open deadline, or (None, "").

    `yearless` is the horizon for dates without a year: None refuses them.
    """
    date, snippet = min(_open_dates(text, yearless), key=lambda item: item[0], default=(None, ""))
    return date, snippet[:200]


def listing_deadline(text):
    """The deadline of the programme a whole announcement is about.

    Articles also name referee dates and other programmes' deadlines, so the
    nearest date is often wrong there. The programme's own date is repeated
    most; on a tie it is the one mentioned first.
    """
    dates = [date for date, _ in _open_dates(text, LISTING_HORIZON)]
    return Counter(dates).most_common(1)[0][0] if dates else None


def official_deadline(text):
    """A year-less official date counts only when the page names that year."""
    date, snippet = find_deadline(text)
    if date:
        return date, snippet
    date, snippet = find_deadline(text, yearless=OFFICIAL_HORIZON)
    if date and str(date.year) in text and not re.search(r"applications?\s+(?:are\s+)?(?:now\s+)?closed", text, re.I):
        return date, snippet
    return None, ""


def iso(date):
    return date.isoformat().replace("+00:00", "Z") if date else None


def _norm(text):
    return re.sub(r"\s+", " ", str(text or "").replace("–", "-").replace("—", "-")).strip().casefold()


def quote_confirms(date_iso, quote, source_text):
    """An AI date needs a verbatim quote containing it, next to a deadline label."""
    wanted, near, page = str(date_iso or "")[:10], _norm(quote), _norm(source_text)
    if not wanted or len(near) < 5 or near not in page:
        return False
    dates = _full_dates(near) or (_yearless(near, OFFICIAL_HORIZON) if wanted[:4] in page else [])
    if wanted not in {d.date().isoformat() for d in dates}:
        return False
    if LABEL.search(near):
        return True
    start = page.find(near)
    around = page[max(0, start - 120):start + len(near) + 60]
    return bool(LABEL.search(around)) and not NOT_APPLICATION.search(page[max(0, start - 40):start])
