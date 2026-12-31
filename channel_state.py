"""Did an unanswered send reach the channel? Read the public preview page.

Telegram has no idempotency key, so a lost response used to need a human: the
journal row stayed `delivery_sending` and blocked every later day. The public
preview (t.me/s/<channel>) lists message ids and times even for rich posts it
cannot render, which is enough to answer the question for a public channel.
"""

import re
from datetime import datetime, timedelta, timezone

import requests

SETTLE = timedelta(minutes=30)       # the preview page is cached for a while
BEFORE = timedelta(minutes=1)        # clock skew between the bot and Telegram
WINDOW = timedelta(minutes=20)       # a claimed send finishes well within this
_USERNAME = re.compile(r"^@?([A-Za-z][A-Za-z0-9_]{3,31})$")
_POST = re.compile(r'data-post="([A-Za-z0-9_]+)/(\d+)"')
_TIME = re.compile(r'<time[^>]*\sdatetime="([^"]+)"')


def fetch_posts(target):
    """[(message_id, time)] from the public preview, or None when unavailable."""
    match = _USERNAME.match(str(target or "").strip())
    if not match:
        return None                  # numeric ids and private channels have no preview
    name = match[1]
    try:
        response = requests.get(f"https://t.me/s/{name}", timeout=20)
    except requests.RequestException:
        return None
    if response.status_code != 200:
        return None
    return parse_posts(response.text, name)


def parse_posts(html, name):
    marks = [m for m in _POST.finditer(html) if m[1].lower() == name.lower()]
    posts = {}
    for index, mark in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else len(html)
        stamp = _TIME.search(html, mark.end(), end)
        if not stamp:
            continue
        try:
            when = datetime.fromisoformat(stamp[1].replace("Z", "+00:00"))
        except ValueError:
            continue
        if when.tzinfo is not None:
            posts[int(mark[2])] = when.astimezone(timezone.utc)
    return sorted(posts.items()) or None


def delivery_state(target, claimed_at, known_ids=(), now=None):
    """("delivered", message_id), ("absent", None) or ("unknown", None).

    "absent" needs proof that the page covers the claim: an older post must be
    visible. Two unexplained posts in the window stay unknown.
    """
    now = now or datetime.now(timezone.utc)
    if claimed_at is None or now - claimed_at < SETTLE:
        return "unknown", None
    posts = fetch_posts(target)
    if not posts or posts[0][1] >= claimed_at - BEFORE:
        return "unknown", None
    known = set(known_ids)
    matches = [number for number, when in posts
               if number not in known and claimed_at - BEFORE <= when <= claimed_at + WINDOW]
    if len(matches) == 1:
        return "delivered", matches[0]
    return ("unknown", None) if matches else ("absent", None)
