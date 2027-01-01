"""1-4 bosqichlar: yig'ish, saralash, ko'rilganlarni tashlash, asl havola."""

import concurrent.futures
import time
from collections import defaultdict, deque

import retry_memory
import runtime
import selection_audit
from deadlines import find_deadline, iso, listing_deadline
from filters import discovery_decision
from link_resolver import resolve_grant
from opportunity_content import article_text
from scraper import fetch_all
from selection_policy import discovery_priority

MAX_RESOLVE_PER_RUN = 120    # bir yurishda nechta maqolani ochamiz (tarmoq nazorati)
RESOLVE_WORKERS = 14         # parallel oqimlar (har bir domen alohida throttle nazoratida)
RESOLVE_ISSUES = []
RETRIES = {}                 # retry_memory.load() natijasi; run() boshida to'ldiriladi


def candidate_quality(grant):
    """Prefer the most informative account when sources describe one programme."""
    import re
    summary = str(grant.get("summary") or "")
    eligibility = bool(re.search(r"uzbek|o.zbekiston|all nationalities|all countries|worldwide", summary, re.I))
    return (eligibility, bool(grant.get("deadline_iso")),
            grant.get("kind") == "official", min(len(summary), 1800))


def collect_candidates():
    """Yig'ish → saralash → eskilarini tashlash."""
    raw = fetch_all()
    if not raw:
        raise RuntimeError("Hech bir manbadan ma'lumot yig'ilmadi — manbalarni tekshiring")

    # 2-bosqich: mavzu bo'yicha saralash
    relevant = []
    for item in raw:
        state, reason = discovery_decision(item.get("title", ""), item.get("summary", ""), item.get("topic", ""),
            refresh_details=item.get("kind") == "official" and item.get("fetch_details"))
        selection_audit.record("discovery", item, state, reason)
        if state == "reject":
            continue
        relevant.append(item)

    runtime.log(f"── Saralash: {len(raw)} → {len(relevant)} ta imkoniyatga o'xshash yozuv")

    # 3-bosqich: allaqachon ko'rilgan maqolalar
    seen_sources = runtime.seen_source_keys([i["source_key"] for i in relevant],
                                   {i["source_key"]: i.get("title", "") for i in relevant})
    fresh = [i for i in relevant if i["source_key"] not in seen_sources
             or (i.get("kind") == "official" and i.get("fetch_details"))]
    runtime.log(f"── Yangi: {len(fresh)} ta ({len(relevant) - len(fresh)} tasi avval ko'rilgan)")

    # Ko'p marta ochilmagan havolalar har kuni joy egallamasin.
    due = [i for i in fresh if retry_memory.is_due(RETRIES, i["source_key"])]
    if len(due) < len(fresh):
        runtime.log(f"── Keyinroq qayta uriniladi: {len(fresh) - len(due)} ta (avval ochilmagan yoki dalili topilmagan)")
    return due


def resolve_links(items):
    """4-bosqich: asl havolalarni qazib olish."""
    # Round-robin across sources so one failing feed cannot fill the entire budget.
    queues = defaultdict(deque)
    for item in sorted(items, key=lambda g: (*discovery_priority(g), *candidate_quality(g)), reverse=True):
        queues[item.get("source_id", "unknown")].append(item)
    batch = []
    while queues and len(batch) < MAX_RESOLVE_PER_RUN:
        for source in list(queues):
            batch.append(queues[source].popleft())
            if not queues[source]:
                del queues[source]
            if len(batch) == MAX_RESOLVE_PER_RUN:
                break
    if len(items) > MAX_RESOLVE_PER_RUN:
        runtime.log(f"── Diqqat: {len(items)} tadan faqat {MAX_RESOLVE_PER_RUN} tasi qayta ishlanadi, "
            f"qolgan {len(items) - MAX_RESOLVE_PER_RUN} tasi keyingi yurishga qoladi.")

    runtime.log(f"── {len(batch)} ta yozuvda asl havola qidirilmoqda...")
    started = time.time()

    RESOLVE_ISSUES.clear()
    crashed = set()
    def resolve_safely(grant):
        try:
            result = resolve_grant(dict(grant))
            if not isinstance(result, dict) or not isinstance(result.get("url", ""), str):
                raise TypeError("Havola natijasi yaroqsiz")
            return result
        except Exception as exc:
            RESOLVE_ISSUES.append(type(exc).__name__)
            crashed.add(grant.get("source_key"))
            runtime.log(f"   Bitta havola qayta tekshirishga qoldi: {type(exc).__name__}")
            return {**grant, "url": ""}
    with concurrent.futures.ThreadPoolExecutor(max_workers=RESOLVE_WORKERS) as ex:
        resolved = list(ex.map(resolve_safely, batch))

    ok = [g for g in resolved if g.get("url")]
    failed = [g for g in resolved if not g.get("url")]

    runtime.log(f"── Asl havola topildi: {len(ok)}/{len(resolved)} ta ({time.time() - started:.0f}s)")

    # Failure may be a timeout/429. Never hide these source keys permanently:
    # each repeated failure only lengthens the pause before the next attempt.
    # When nothing at all opened, the network failed, not these candidates.
    for grant in failed if ok else ():
        if grant.get("source_key") not in crashed:
            retry_memory.note_failure(RETRIES, grant.get("source_key"))
    if failed:
        runtime.log(f"── Havolasi topilmagan {len(failed)} ta yozuv qayta urinish uchun qoldi.")

    return ok


def _listing_text(grant):
    """The whole announcement: `summary` is cut and often loses the date."""
    body = grant.get("article_text") or article_text(grant.get("feed_html")) or ""
    summary = str(grant.get("summary") or "")
    return f"{grant.get('title', '')}\n{body if len(body) > len(summary) else summary}"


def enrich_deadlines(items):
    """The official page's date wins; the announcement's date is kept apart."""
    for g in items:
        text = f"{g.get('title', '')}\n{g.get('summary', '')}"
        if "listing_deadline_iso" not in g:
            # The summary may hold a date the article text lost, e.g. in an inbox item.
            g["listing_deadline_iso"] = iso(listing_deadline(_listing_text(g)) or listing_deadline(text))
        fallback = iso(find_deadline(text)[0]) if g.get("official_evidence_url") else g["listing_deadline_iso"]
        g["deadline_iso"] = g.get("official_deadline_iso") or fallback
    return items
