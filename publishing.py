"""6-bosqich: AI saralashi va kuniga bitta digest."""

import time

import ai_agent
import delivery_journal
import discovery
import retry_memory
import runtime
import selection_audit
from ai_agent import BATCH_SIZE, GEMINI_OFFICIAL_BATCH, generate_post_content
from filters import validate_deadline_iso
from post_builder import build_post, usable_cards
from selection_policy import priority as selection_priority
from telegram_bot import fits_single_message

MAX_POST_PER_RUN = 32        # AI tekshiradigan nomzodlar; nashr — kuniga bitta digest
MAX_DIGEST_CARDS = 8
MAX_EDITORIAL_BATCHES = MAX_POST_PER_RUN
# Saralash bosqichining vaqt chegarasi: Groq'ga tushilganda har nomzod ~1 daqiqa.
# Workflow 90 daqiqada to'xtatiladi; yig'ish va rasmiy tekshiruvga joy qoldiriladi.
EDITORIAL_TIME_BUDGET_SECONDS = 40 * 60
PUBLISH_ISSUES = []
# Sahifada dalil yo'q: har kuni AI kvotasini sarflamay, orasini ochib qaytamiz.
UNPROVEN = {"insufficient_evidence", "exclusion_quote_unsupported"}


def publish(items):
    """6-bosqich: AI matn yozadi va kanalga chiqaramiz."""
    PUBLISH_ISSUES.clear()
    if runtime.DB_READY and not runtime.DRY_RUN:
        resumed = delivery_journal.resume(runtime.CHANNEL_ID, "digest", runtime.publish_post)
        if resumed is not None:
            runtime.log("── Bugungi digest jurnali tiklandi yoki allaqachon yuborilgan.")
            return resumed
    if not items:
        runtime.log("── Post qilinadigan yangi imkoniyat yo'q.")
        return 0

    if len(items) > MAX_POST_PER_RUN:
        # Bular yo'qolmaydi: bazaga yozilmagani uchun keyingi yurishda yana keladi.
        runtime.log(f"── {len(items)} tadan {MAX_POST_PER_RUN} tasi tekshiriladi, "
            f"qolgan {len(items) - MAX_POST_PER_RUN} tasi keyingi yurishga qoladi.")
        items = items[:MAX_POST_PER_RUN]

    tokens = 0
    selected = []   # (card, grant): AI tanlagan, hali post qilinmagan
    rejected = []   # AI rad etgan — "skipped", ertaga qayta ishlanmaydi
    review_records = []
    failure = None          # infrastructure problem: AI unavailable, broken cards
    evidence_pending = 0    # editorial outcome: evidence not proven, retried later

    # 1) AI barcha to'plamlarni ko'rib chiqadi. Post hali yuborilmaydi: aks holda
    # har to'plam (8 ta) o'z muqovasi bilan alohida, ko'pincha 1 grantli post bo'lardi.
    editorial_started = time.monotonic()
    for number, batch in enumerate(editorial_batches(items), 1):
        if number > MAX_EDITORIAL_BATCHES:
            runtime.log("── Tahrir uchun so'rov chegarasi tugadi; qolgan nomzodlar keyingi yurishga qoldi.")
            break
        if time.monotonic() - editorial_started > EDITORIAL_TIME_BUDGET_SECONDS:
            runtime.log("── Saralash vaqti chegarasi tugadi; qolgan nomzodlar keyingi yurishga qoldi.")
            break
        if not ai_agent.any_provider_available():
            runtime.log("── Gemini va Groq'ning bugungi bepul kvotasi tugagan; qolgan nomzodlar keyingi yurishga qoldi.")
            failure = failure or RuntimeError("AI provayderlarining kunlik kvotasi tugagan — grantlar keyingi yurishga qoldi")
            break
        runtime.log(f"── {number}-to'plam: {len(batch)} ta imkoniyat AI ga yuborilmoqda...")

        content = generate_post_content(batch)

        # Bitta to'plamdagi nosozlik qolganlarini to'xtatmaydi: bu to'plam bazaga
        # yozilmay keyingi yurishga qoladi, xato esa oxirida adminga bildiriladi.
        if content is None:
            runtime.log("   AI javobi olinmadi — bu to'plam keyingi yurishga qoldi.")
            failure = RuntimeError("AI javobi olinmadi — grantlar keyingi yurishga qoldirildi")
            continue

        retry_later = set(content.get("unverified_urls") or ())
        rejected_urls = set(content.get("rejected_urls") or ())
        reviews = {r["grant"]["url"]: r for r in content.get("review", [])}
        review_records.extend(reviews.values())
        declared = {c.get("_source", {}).get("url") for c in content.get("cards", [])}
        retry_later.update(g["url"] for g in batch
                           if g["url"] not in declared | rejected_urls | set(reviews))
        unanswered = set()
        for decision in content.get("decisions", []):
            source = next((g for g in batch if g["url"] == decision["url"]), {})
            selection_audit.record("editorial", source, decision["state"], decision["reason"])
            if decision["reason"] in UNPROVEN:
                retry_memory.note_failure(discovery.RETRIES, source.get("source_key"))
            if decision["reason"] == "provider_unavailable":
                unanswered.add(decision["url"])
        if unanswered:
            failure = failure or RuntimeError("AI javobi olinmadi — grantlar keyingi yurishga qoldirildi")
        evidence_pending += len(retry_later - unanswered)
        if not content.get("cards"):
            runtime.log("   AI bu to'plamdan tasdiqlangan mos imkoniyat topmadi"
                + (f" ({len(retry_later)} tasi keyingi yurishda qayta ko'riladi)." if retry_later else "."))
            rejected += [{"grant": g, "deadline_iso": g.get("deadline_iso"), "status": "skipped"}
                         for g in batch if g["url"] in rejected_urls]
            continue

        usage = content.get("usage") or {}
        if usage:
            tokens += usage.get("total", 0)
            runtime.log(f"   {usage.get('model')} | {usage.get('total')} token")

        cards = usable_cards(content["cards"])
        if not cards:
            runtime.log("   AI kartochkalari yaroqsiz — bu to'plam keyingi yurishga qoldi.")
            failure = RuntimeError("AI kartochkalari yaroqsiz — grantlar saqlanmagan holda qoldirildi")
            continue

        chosen = {c["_source"]["url"]: c for c in cards if c.get("_source")}
        for g in batch:
            if g["url"] in chosen:
                selected.append((chosen[g["url"]], g))
            elif g["url"] in rejected_urls:
                rejected.append({"grant": g, "deadline_iso": g.get("deadline_iso"), "status": "skipped"})
        later = sum(g["url"] in retry_later for g in batch)
        runtime.log(f"   {len(chosen)} ta tanlandi, {len(rejected_urls)} tasi asosli rad etildi, {len(reviews)} tasi tahrir tekshiruviga qoldi"
            + (f", {later} tasi keyingi yurishda qayta ko'riladi." if later else "."))

    if rejected:
        runtime.save_grants_batch(rejected)
    if review_records:
        for record in review_records:
            runtime.hold_for_review(record["grant"], record["reason"])

    # 2) Exactly ONE message. Overflow stays retryable, never `skipped`.
    posted = 0
    if selected:
        selected.sort(key=lambda item: selection_priority(item[0]), reverse=True)
        chunk = selected[:MAX_DIGEST_CARDS]
        while chunk:
            cards = [card for card, _ in chunk]
            blocks, html = build_post(f"{len(cards)} ta yangi xalqaro imkoniyat", cards)
            if fits_single_message(blocks, html):
                break
            chunk = chunk[:-1]
        if not chunk:
            raise RuntimeError("Bitta kartochka ham xabar limitiga sig'madi; talablar kesilmadi")
        cards = [card for card, _ in chunk]
        # A mixed digest can contain partial awards. Do not let an AI headline
        # claim that every opportunity is fully funded or has one eligibility.
        blocks, html = build_post(f"{len(cards)} ta yangi xalqaro imkoniyat", cards)

        saves = []
        for card, g in chunk:
            # AI bergan sanani tekshiramiz — o'tib ketgan bo'lsa o'zimiznikiga qaytamiz
            deadline = validate_deadline_iso(card.get("deadline_iso")) or g.get("deadline_iso") or g.get("listing_deadline_iso")
            saves.append({"grant": g, "deadline_iso": deadline, "status": "posted"})
            for alias in g.get("_aliases", []):
                saves.append({"grant": alias, "status": "duplicate", "key": alias.get("source_key")})
        if runtime.DB_READY and not runtime.DRY_RUN:
            posted = delivery_journal.deliver(
                runtime.CHANNEL_ID, "digest", blocks, html, saves, runtime.publish_post, len(chunk))
        else:
            if not runtime.publish_post(blocks, html):
                raise RuntimeError("Telegram xabari to'liq yuborilmadi — Actions logini tekshiring")
            runtime.save_grants_batch(saves)
            posted = len(chunk)
        if len(selected) > len(chunk):
            runtime.log(f"   {len(selected) - len(chunk)} ta tanlangan imkoniyat keyingi yurishga qoldi (bazaga rad etilmadi).")
        for _, grant in selected[len(chunk):]:
            selection_audit.record("publication", grant, "defer", "digest_limit")
        for _, grant in chunk:
            selection_audit.record("publication", grant, "prepared" if runtime.DRY_RUN else "posted", "ranked_verified_opportunity")
        action = "tayyorlandi (yuborilmadi)" if runtime.DRY_RUN else "post qilindi"
        runtime.log(f"   ✅ {len(chunk)} ta imkoniyat bitta postda {action}.")

    if tokens:
        runtime.log(f"── Jami sarflangan token: {tokens}")
    if failure:
        if not posted:
            raise failure
        PUBLISH_ISSUES.append(str(failure))
        runtime.log(f"── Qisman yakunlandi: {failure}. Tasdiqlangan digest tayyor, qolganlari qayta tekshiriladi.")
    if evidence_pending:
        # Not a failed run: every candidate was screened and none was proven
        # eligible yet. Publishing nothing is the correct outcome; the admin
        # report lists it, and the candidates come back next run.
        PUBLISH_ISSUES.append(f"{evidence_pending} ta nomzod uchun moslik dalili hali tasdiqlanmadi; keyingi yurishda qayta tekshiriladi")
        if not posted:
            runtime.log("── Bugun tasdiqlangan mos imkoniyat topilmadi — kanalga tasdiqlanmagan post chiqarilmadi.")
    return posted


def editorial_batches(items):
    """Keep larger official evidence inside a bounded per-request token budget.

    Lazily evaluated: provider availability is re-read before every batch. Gemini
    (large context, ~20 free requests a day per model) gets several official
    programmes per request; once only Groq is left, one programme per request,
    because Groq's free per-minute token limit fits one full screening.
    """
    batch, size = [], 0
    for grant in items:
        cost = len(str(grant.get("summary") or "")) + len(str(grant.get("title") or ""))
        gemini = ai_agent.gemini_available()
        official = grant.get("official_evidence_url") or any(g.get("official_evidence_url") for g in batch)
        limit = (GEMINI_OFFICIAL_BATCH if gemini else 1) if official else BATCH_SIZE
        budget = 26000 if gemini else 12000
        if batch and (len(batch) >= limit or size + cost > budget):
            yield batch
            batch, size = [], 0
        batch.append(grant)
        size += cost
    if batch:
        yield batch
