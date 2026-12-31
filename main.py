"""Nova Grants — asosiy quvur.

Bosqichlar:
  1. YIG'ISH     — barcha manbalardan xom yozuvlar (scraper.py)
  2. SARALASH    — yangilik/reklama/qo'llanmalarni tashlash (filters.py)
  3. ESKIRIB     — allaqachon ko'rilgan maqolalarni tashlash (source_key bo'yicha)
  4. QAZISH      — aggregator maqolasidan ASL havolani topish (discovery.py, link_resolver.py)
  5. TAKROR      — asl havola va sarlavha izi bo'yicha takrorlar (dedup.py)
  6. POST        — AI matn yozadi, kanalga chiqadi (publishing.py, ai_agent.py, telegram_bot.py)
  7. ESLATMA     — muddati yaqinlashganlar haqida (reminders.py; yagona ruxsat etilgan takror)

Asosiy kafolat: kanalga FAQAT asl havola tushadi. Vaqtinchalik xatolar
doimiy rad etish bilan aralashtirilmaydi — yozuv keyingi yurishda qayta ko'riladi.
"""

import os
import sys
import time
from datetime import datetime, timezone

import delivery_journal
import discovery
import gemini_inbox
import retry_memory
import runtime
import selection_audit
from database import init_db, stats
from dedup import deduplicate
from discovery import RESOLVE_ISSUES, collect_candidates, enrich_deadlines, resolve_links
from link_resolver import is_aggregator
from official_evidence import verify_all as verify_official_pages
from publishing import MAX_POST_PER_RUN, PUBLISH_ISSUES, publish
from reminders import REMINDER_ISSUES, send_reminders
from resilience import transient_error
from scraper import SOURCE_ISSUES
from telegram_bot import DeliveryUncertain, notify_admin


def run():
    problems = []                # yurish oxirida adminga yuboriladi
    runtime.REVIEW_ISSUES.clear()
    delivery_journal.NOTICES.clear()
    started = datetime.now(timezone.utc)
    runtime.log("=" * 66)
    runtime.log(f"Nova Grants — {started.strftime('%Y-%m-%d %H:%M')} UTC"
                + ("   [QURUQ SINOV]" if runtime.DRY_RUN else ""))
    runtime.log("=" * 66)

    runtime.DB_READY = init_db(strict=not runtime.DRY_RUN)
    if runtime.DB_READY:
        runtime.log(f"Baza holati: {stats()}")
    elif runtime.DRY_RUN:
        runtime.log("Baza tayyor emas — quruq sinovda takror tekshiruvisiz davom etamiz.")
    runtime.log()

    # Avval eslatmalar (bu yagona ruxsat etilgan takror)
    if runtime.DB_READY:
        try:
            send_reminders()
        except (DeliveryUncertain, delivery_journal.UncertainDelivery):
            # An unanswered reminder is settled later; the digest is independent.
            problems.append("Eslatma natijasi noma'lum qoldi; keyingi yurish kanal bo'yicha tekshiradi")
        problems.extend(REMINDER_ISSUES)
    runtime.log()

    if runtime.DB_READY and not runtime.DRY_RUN:
        resumed = delivery_journal.resume(runtime.CHANNEL_ID, "digest", runtime.publish_post)
        for notice in delivery_journal.NOTICES:
            runtime.log(f"── Yuborish jurnali: {notice}")
        if resumed is not None:
            runtime.log(f"Yakunlandi: {resumed} ta imkoniyat. Bugungi digest jurnali yopilgan.")
            return

    problems.extend(delivery_journal.NOTICES)
    discovery.RETRIES = retry_memory.load() if runtime.DB_READY else {}
    candidates = collect_candidates()
    if SOURCE_ISSUES:
        problems.append(f"{len(SOURCE_ISSUES)} ta manba vaqtincha o'qilmadi; qolganlari ishlatildi")
    if not candidates:
        runtime.log("\nYangi imkoniyat yo'q.")

    resolved = resolve_links(candidates)
    if RESOLVE_ISSUES:
        problems.append(f"{len(RESOLVE_ISSUES)} ta havola xatosi ajratildi va keyingi yurishga qoldi")
    if candidates and len(resolved) < len(candidates[:discovery.MAX_RESOLVE_PER_RUN]) * 0.35:
        problems.append(f"Asl havola topish darajasi past: "
                        f"{len(resolved)}/{len(candidates[:discovery.MAX_RESOLVE_PER_RUN])}")

    # Xavfsizlik to'ri: aggregator havolasi hech qanday holatda o'tmasin
    leaked = [g for g in resolved if is_aggregator(g["url"])]
    if leaked:
        runtime.log(f"── DIQQAT: {len(leaked)} ta aggregator havolasi filtrdan o'tib ketdi — tashlandi.")
        problems.append(f"{len(leaked)} ta aggregator havolasi filtrdan o'tib ketdi")
        resolved = [g for g in resolved if not is_aggregator(g["url"])]

    # The owner's Gemini task files official links as GitHub issues. They are
    # already resolved and go through the same checks as every other source.
    inbox, inbox_issues, inbox_problems = gemini_inbox.fetch()
    problems.extend(inbox_problems)
    if inbox_issues:
        runtime.log(f"── Gemini inbox: {len(inbox_issues)} ta issue, {len(inbox)} ta imkoniyat")
    unique = deduplicate(enrich_deadlines(inbox + resolved))
    unique.sort(key=lambda g: g.get("source_id") != gemini_inbox.SOURCE_ID)
    evidence = verify_official_pages(unique[:MAX_POST_PER_RUN])
    for item in evidence:
        selection_audit.record("official", item.grant, item.status, item.reason or "official_evidence_read")
    ready = [item.grant for item in evidence if item.status == "ready"]
    rejected = [item.grant for item in evidence if item.status == "ineligible"]
    policy_reviews = [item for item in evidence if item.status == "review"]
    deferred = [item for item in evidence if item.status == "retry"]
    if rejected:
        runtime.save_grants_batch([{"grant": g, "status": "skipped"} for g in rejected])
    if policy_reviews:
        for item in policy_reviews:
            runtime.hold_for_review(item.grant, item.reason)
        problems.append(f"{len(policy_reviews)} ta pullik xususiy forum avtomatik nashrdan olib qolindi")
    if deferred:
        problems.append(f"{len(deferred)} ta dastur uchun rasmiy dalil olinmadi; qayta tekshirishga qoldi")
        for item in deferred:
            runtime.log(f"   Rasmiy tekshiruv: {item.reason} — {item.grant.get('title', '')[:65]}")
    runtime.log(f"── Rasmiy tekshiruv: {len(ready)} tayyor, {len(rejected)} mos emas, {len(deferred)} qayta uriniladi")
    try:
        if deferred and not ready and not (rejected or policy_reviews):
            raise RuntimeError("Rasmiy sahifalardan yetarli dalil olinmadi; tasdiqlanmagan grant chiqarilmadi")
        # Hammasi birdan ochilmasa — bu uzilish; alohida nomzodga yozilmaydi.
        for item in deferred:
            retry_memory.note_failure(discovery.RETRIES, item.grant.get("source_key"))
        posted = publish(enrich_deadlines(ready))
    finally:
        # Backoff is worth keeping even when AI or Telegram fails afterwards.
        if runtime.writable() and discovery.RETRIES:
            retry_memory.save(discovery.RETRIES)
    problems.extend(PUBLISH_ISSUES)
    if runtime.REVIEW_ISSUES:
        problems.append(f"{len(set(runtime.REVIEW_ISSUES))} ta saralash qarori tekshiruv navbatida; sabablar saralash hisobotida saqlandi")
    if ready and not posted:
        problems.append(f"{len(ready)} ta nomzod bor edi, lekin hech biri post qilinmadi")
    if inbox_issues and not runtime.DRY_RUN:
        gemini_inbox.finish(inbox_issues, inbox, selection_audit.snapshot()["decisions"])

    elapsed = int((datetime.now(timezone.utc) - started).total_seconds())
    runtime.log()
    runtime.log("=" * 66)
    if runtime.DRY_RUN:
        runtime.log(f"Quruq sinov yakunlandi: {posted} ta kartochka tayyorlandi, yuborilmadi ({elapsed}s)")
    else:
        runtime.log(f"Yakunlandi: {posted} ta yangi imkoniyat kanalga chiqdi ({elapsed}s)")
    runtime.log("=" * 66)

    if not runtime.DRY_RUN:
        title = "⚠️ <b>Nova Grants — diqqat talab qiladi</b>" if problems else "✅ <b>Nova Grants — Kunlik hisobot</b>"
        lines = [title, ""]
        if problems:
            lines.append("<b>Aniqlangan muammolar:</b>")
            lines.extend(f"• {p}" for p in problems)
            lines.append("")
        lines.append(f"📊 <b>Kanalga chiqdi:</b> {posted} ta yangi grant")
        lines.append(f"⏱ <b>Vaqt:</b> {elapsed} soniya")
        db_stat = stats()
        if db_stat:
            lines.append(f"🗄 <b>Bazada saqlangan:</b> {db_stat.get('posted', 0)} ta grant")
            if db_stat.get("review"):
                lines.append(f"Tekshiruv navbatida: {db_stat['review']} ta")
        lines.append(f"📅 <b>Yurish vaqti:</b> {started.strftime('%Y-%m-%d %H:%M')} UTC")
        notify_admin("\n".join(lines))


def run_with_recovery():
    """Restart only a known transient DB failure; Telegram uncertainty is final."""
    selection_audit.reset()
    for attempt in range(3):
        try:
            return run()
        except (DeliveryUncertain, delivery_journal.UncertainDelivery):
            raise
        except Exception as exc:
            if attempt == 2 or not transient_error(exc):
                raise
            delay = (5, 15)[attempt]
            runtime.log(f"Baza vaqtincha uzildi; jurnal orqali {delay}s dan keyin xavfsiz tiklash.")
            time.sleep(delay)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        run_with_recovery()
    except Exception as exc:
        if not runtime.DRY_RUN and os.getenv("NOVA_WORKFLOW_ALERT") != "1":
            notify_admin(f"⚠️ <b>Nova Grants: yurish yakunlanmadi</b>\nXato turi: {type(exc).__name__}. "
                         "GitHub Actions logini va yuborish jurnalini tekshiring; "
                         "yetkazilgani tasdiqlangan post qayta yuborilmaydi.")
        raise
    finally:
        selection_audit.write_report()
