"""Shared run state and the only gates to the database and Telegram.

Every stage calls these through the module (`runtime.save_grants_batch`), so
the dry-run switch is honoured in exactly one place.
"""

import os
import sys

import database
import selection_audit
from telegram_bot import CHANNEL_ID, delivery_receipts, publish_single as _publish  # noqa: F401

# Quruq sinov: hech narsa yuborilmaydi va bazaga yozilmaydi.
#   python main.py --dry-run     yoki     DRY_RUN=1
DRY_RUN = os.getenv("DRY_RUN") == "1" or "--dry-run" in sys.argv
# Baza sxemasi tayyormi (quruq sinovda tayyor bo'lmasligi mumkin)
DB_READY = False
REVIEW_ISSUES = []


def log(msg=""):
    print(msg, flush=True)


def writable():
    return DB_READY and not DRY_RUN


def save_grants_batch(items_with_meta):
    if writable():
        database.save_grants_batch(items_with_meta)


def seen_source_keys(keys, incoming_titles=None):
    return database.get_seen_source_keys(keys, incoming_titles) if DB_READY else set()


def seen_url_keys(keys):
    return database.get_seen_url_keys(keys) if DB_READY else set()


def hold_for_review(grant, reason):
    selection_audit.record("policy", grant, "review", reason)
    REVIEW_ISSUES.append((grant.get("source_key") or grant.get("url"), reason))
    if writable():
        database.save_review(grant, reason)


def mark_reminder_sent(url):
    if not DRY_RUN:
        database.mark_reminder_sent(url)


def publish_post(blocks, html):
    if DRY_RUN:
        log(f"\n┌─ QURUQ SINOV — {len(blocks)} ta rich blok (Telegram so'rovisiz)")
        log("│  HTML ko'rinishi (zaxira):")
        for line in html.split("\n"):
            log(f"│ {line}")
        log("└─\n")
        return True
    if not _publish(blocks, html):
        return False
    return {"delivered": True, "messages": delivery_receipts()}
