"""7-bosqich: muddati yaqin grantlar eslatmasi (yagona ruxsat etilgan takror)."""

from datetime import datetime, timedelta, timezone

import delivery_journal
import publishing
import runtime
import selection_audit
from database import get_grants_nearing_deadline
from discovery import enrich_deadlines
from filters import validate_deadline_iso
from link_resolver import is_aggregator, is_blocked
from official_evidence import verify_all as verify_official_pages
from post_builder import CHANNEL_TAG, LISTING_NOTE, _deadline_label, _esc, _esc_attr, usable_cards
from telegram_bot import fits_single_message

REMINDER_ISSUES = []


def send_reminders():
    runtime.log("── Muddati yaqinlashgan grantlar tekshirilmoqda...")
    REMINDER_ISSUES.clear()
    if runtime.DB_READY and not runtime.DRY_RUN:
        resumed = delivery_journal.resume(runtime.CHANNEL_ID, "reminder", runtime.publish_post)
        if resumed is not None:
            runtime.log("   Bugungi eslatma jurnali tiklandi yoki allaqachon yuborilgan.")
            return
    grants = get_grants_nearing_deadline(days=5)

    if not grants:
        runtime.log("   Bugun eslatma yo'q.")
        return

    # Bazada 2800+ eski yozuv bor va ularning URL'i aggregator maqolasiniki.
    # Asosiy oqimda aggregator filtri bor, eslatmada yo'q edi — natijada
    # "faqat asl havola" kafolati aynan shu yerdan buzilardi.
    valid = []
    leaked = 0
    for g in grants:
        url = str(g.get("url") or "")
        if not url or not g.get("title"):
            continue
        if is_aggregator(url) or is_blocked(url):
            leaked += 1
            runtime.mark_reminder_sent(url)               # qayta ko'tarilmasin
            continue
        if not validate_deadline_iso(str(g.get("deadline") or "")):
            continue                              # muddat o'tib ketgan yoki ishonchsiz
        valid.append(g)

    # Keep the complete reminder, including its HTML fallback, in one message.
    # Unselected rows remain reminder_sent=False for another day.

    if leaked:
        runtime.log(f"   {leaked} ta eski aggregator havolasi eslatmadan chiqarildi.")

    if not valid:
        runtime.log("   Eslatma uchun yaroqli yozuv yo'q.")
        return

    valid = revalidate_reminders(valid)
    if not valid:
        runtime.log("   Hozirgi saralash bo'yicha tasdiqlangan eslatma yo'q; tekshirilmaganlar yuborilmadi.")
        return
    valid = sorted(valid, key=lambda g: g["deadline"])[:8]

    def deadline_text(g):
        return _deadline_label(g.get("deadline")) + (LISTING_NOTE if g.get("deadline_from_listing") else "")

    def render_reminder(valid):
        # Rich ko'rinish: sarlavha + har bir imkoniyat uchun havolali qator
        blocks = [
            {"type": "heading", "size": 2, "text": "Oxirgi muddat yaqinlashmoqda"},
            {"type": "paragraph",
             "text": "Quyidagi imkoniyatlar uchun hujjat topshirish muddati tugayapti."},
            {"type": "divider"},
            # Har bir element InputRichBlockListItem: ichida `blocks` bo'ladi
            {"type": "list", "items": [
                {"blocks": [{"type": "paragraph", "text": [
                    {"type": "url", "url": g["url"], "text": str(g["title"])[:120]},
                    f" — {deadline_text(g)}",
                ]}]} for g in valid
            ]},
            {"type": "paragraph", "text": "Kechikkan ariza qabul qilinmaydi."},
            {"type": "footer", "text": CHANNEL_TAG},
        ]

        # HTML zaxira — xuddi shu ma'lumotdan
        html = ["<b>Oxirgi muddat yaqinlashmoqda</b>", "",
                "Quyidagi imkoniyatlar uchun hujjat topshirish muddati tugayapti:", ""]
        for i, g in enumerate(valid, 1):
            html.append(f'{i}. <a href="{_esc_attr(g["url"])}">{_esc(str(g["title"])[:120])}</a>')
            html.append(f"   <i>Muddat: {_esc(deadline_text(g))}</i>")
            html.append("")
        html.append("Kechikkan ariza qabul qilinmaydi.")
        html.append("")
        html.append(CHANNEL_TAG)

        html = "\n".join(html)
        return blocks, html

    while valid:
        blocks, html = render_reminder(valid)
        if fits_single_message(blocks, html):
            break
        valid = valid[:-1]
    if not valid:
        raise RuntimeError("Eslatma bitta xabarga sig'madi; yuborish boshlanmadi")
    if runtime.DB_READY and not runtime.DRY_RUN:
        delivered = delivery_journal.deliver(
            runtime.CHANNEL_ID, "reminder", blocks, html, [], runtime.publish_post, len(valid),
            reminder_urls=[g["url"] for g in valid])
    else:
        delivered = runtime.publish_post(blocks, html)
    if delivered:
        if runtime.DRY_RUN or not runtime.DB_READY:
            for g in valid:
                runtime.mark_reminder_sent(g.get("url", ""))
        runtime.log(f"   {len(valid)} ta eslatma " + ("tayyorlandi (quruq sinov)." if runtime.DRY_RUN else "yuborildi."))
    else:
        runtime.log("   Eslatma yuborilmadi — keyingi safar qayta urinamiz.")


def revalidate_reminders(grants):
    """Legacy posted rows must satisfy the same current policy as new posts.

    The saved deadline stands in when the official page names no date; an
    official date still wins, and the reminder says which one it shows.
    """
    evidence = verify_official_pages([
        {**g, "listing_deadline_iso": validate_deadline_iso(str(g.get("deadline") or ""))} for g in grants])
    ready = []
    for item in evidence:
        selection_audit.record("reminder_evidence", item.grant, item.status, item.reason)
        if item.status == "ready":
            ready.append(item.grant)
        elif item.status in {"ineligible", "review"}:
            if item.status == "review":
                runtime.hold_for_review(item.grant, item.reason)
            runtime.mark_reminder_sent(item.grant["url"])
        else:
            REMINDER_ISSUES.append("Bitta eslatmaning rasmiy sahifasi vaqtincha o'qilmadi")
    selected = []
    for batch in publishing.editorial_batches(enrich_deadlines(ready)):
        content = publishing.generate_post_content(batch)
        if content is None:
            REMINDER_ISSUES.append("Eslatma saralashi uchun AI javobi olinmadi")
            continue
        for item in content.get("review", []):
            runtime.hold_for_review(item["grant"], item["reason"])
        for card in usable_cards(content.get("cards")):
            date = validate_deadline_iso(card.get("deadline_iso"))
            if not date:
                REMINDER_ISSUES.append("Eslatmaning yangi muddati tasdiqlanmadi")
                continue
            remaining = datetime.fromisoformat(date.replace("Z", "+00:00")) - datetime.now(timezone.utc)
            if not timedelta(0) < remaining <= timedelta(days=5):
                continue
            selected.append({**card["_source"], "title": card["name"], "deadline": date,
                             "deadline_from_listing": bool(card.get("deadline_from_listing"))})
        for url in content.get("rejected_urls", []):
            runtime.mark_reminder_sent(url)
        if content.get("unverified_urls"):
            REMINDER_ISSUES.append("Tasdiqlanmagan eslatmalar keyingi tekshiruvga qoldi")
    return selected
