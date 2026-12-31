"""Remember candidates that keep failing, so they stop taking today's places.

About half of the 80 daily link lookups failed, and the same dead links came
back every day. One JSON row in the existing table holds a small backoff list:
retry after 1, 3, 7, then 14 days. Losing this row only costs extra retries, so
no failure here may ever stop a run.
"""

import json
from datetime import date, datetime, timedelta, timezone

import database
from resilience import execute as execute_query

KEY = "urn:novagrants:retry-memory"
STATUS = "retry_memory"
DELAYS = (1, 3, 7, 14)
FORGET_AFTER = timedelta(days=45)


def _today():
    return datetime.now(timezone.utc).date()


def load():
    """{source_key: [failures, last_date]}; empty when unreadable."""
    if database.supabase is None:
        return {}
    try:
        rows = execute_query(database.supabase.table(database.TABLE).select("*").eq("url_key", KEY).limit(1)).data
        data = json.loads(rows[0]["source_url"])["failures"] if rows else {}
        return {k: [int(v[0]), str(v[1])] for k, v in data.items()}
    except Exception as exc:
        print(f"  Qayta urinishlar xotirasi o'qilmadi ({type(exc).__name__}); hamma nomzod tekshiriladi.")
        return {}


def is_due(memory, key, today=None):
    if key not in memory:
        return True
    count, last = memory[key]
    try:
        waited = (today or _today()) - date.fromisoformat(last)
    except ValueError:
        return True
    return waited >= timedelta(days=DELAYS[min(count, len(DELAYS)) - 1])


def note_failure(memory, key, today=None):
    """Repeated runs on one day count once.

    A link that opens later keeps its count: the same candidate may still fail
    on evidence. A judged candidate leaves the queue through the database.
    """
    if not key:
        return
    today = (today or _today()).isoformat()
    count, last = memory.get(key, [0, ""])
    if last != today:
        memory[key] = [count + 1, today]


def save(memory, today=None):
    if database.supabase is None:
        return False
    oldest = ((today or _today()) - FORGET_AFTER).isoformat()
    kept = {k: v for k, v in memory.items() if v[1] >= oldest}
    row = {"url": KEY, "url_key": KEY, "source_key": KEY, "title": "Nova Grants retry memory",
           "status": STATUS, "reminder_sent": True,
           "source_url": json.dumps({"version": 1, "failures": kept}, ensure_ascii=False)}
    try:
        table = database.supabase.table(database.TABLE)
        updated = execute_query(table.update({"source_url": row["source_url"]}).eq("url_key", KEY)).data
        if not updated:
            execute_query(database.supabase.table(database.TABLE).insert(row))
        return True
    except Exception as exc:
        print(f"  Qayta urinishlar xotirasi saqlanmadi ({type(exc).__name__}); post va grantlarga ta'siri yo'q.")
        return False
