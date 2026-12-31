"""Telegram kanalga xabar yuborish.

Telegram Bot API cheklovlari (rasmiy hujjatdan, core.telegram.org/bots/faq):
  • sendMessage matni — 4096 belgi (UTF-16 birlikda; emoji 2 birlik sanaladi)
  • bitta chatga    — sekundiga 1 xabar (qisqa portlashlarga ruxsat, keyin 429)
  • guruh/kanalga   — daqiqasiga 20 xabar
  • ommaviy tarqatish — sekundiga ~30 xabar
  • 429 javobida    — parameters.retry_after soniya kutish shart

Shuning uchun:
  • Uzun post GRANT CHEGARASIDA bo'linadi — HTML tegi hech qachon o'rtasidan kesilmaydi
  • Xabarlar orasida 3 soniya tanaffus (daqiqasiga 20 dan ancha past)
  • 429 kelsa retry_after qadar kutib qayta yuboriladi
  • Faqat Telegram ruxsat bergan teglar qoldiriladi
"""

import os
import re
import time
import html as html_module
import json
from pathlib import Path

import requests
from dotenv import load_dotenv
from rich_schema import validate_blocks, rich_usage

load_dotenv()

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHANNEL_ID = os.getenv("TELEGRAM_CHANNEL_ID")
ADMIN_ID = os.getenv("ADMIN_ID", "").strip()

# Plain sendMessage and rich messages have DIFFERENT limits in Bot API 10.4.
API_LIMIT = 4096
SAFE_LIMIT = 3500            # leave room for balanced HTML tags
PAUSE_BETWEEN = 3.0          # xabarlar orasidagi tanaffus (sekundiga 1 xabar limiti)
MAX_SEND_RETRY = 3
MAX_BLOCKS_PER_MESSAGE = 450  # includes nested blocks and list items


class DeliveryUncertain(RuntimeError):
    """Telegram may have accepted a write; never resend or fall back blindly."""


NOT_SENT = "not_sent:"


def _never_arrived(exc) -> bool:
    """True only when Telegram cannot have received the complete request.

    A failed connect sends nothing. A write that timed out leaves the HTTP body
    shorter than its Content-Length, so the request is never executed. A read
    timeout or a dropped connection after the body proves nothing.
    """
    if isinstance(exc, requests.ConnectTimeout):
        return True
    text = str(exc)
    return "write operation timed out" in text or any(
        name in text for name in ("NewConnectionError", "NameResolutionError", "Failed to establish a new connection"))

# Telegram HTML rejimida ruxsat etilgan teglar (rasmiy hujjat: core.telegram.org/bots/api)
# blockquote va "blockquote expandable" (yig'iladigan iqtibos) hamda tg-emoji —
# Telegram keyingi versiyalarda qo'shgan imkoniyatlar.
ALLOWED_TAGS = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del",
                "a", "code", "pre", "blockquote", "span", "tg-spoiler", "tg-emoji"}

# O'z-o'zini yopadigan yoki juftlik talab qilmaydigan teglar yo'q, lekin
# ehtiyot uchun <br/> kabi holatlarni ham hisobga olamiz.
_TAG = re.compile(r"</?([a-zA-Z0-9\-]+)(\s[^>]*?)?(/)?>")


def utf16_len(text: str) -> int:
    """Telegram uzunlikni UTF-16 birlikda o'lchaydi (emoji = 2)."""
    return len(text.encode("utf-16-le")) // 2


def sanitize_html(text: str) -> str:
    """Telegram qo'llab-quvvatlamaydigan teglarni olib tashlaydi (matni qoladi)."""
    def repl(m):
        return m.group(0) if m.group(1).lower() in ALLOWED_TAGS else ""
    return _TAG.sub(repl, text)


def split_message(text: str, limit: int = SAFE_LIMIT) -> list:
    """Matnni Telegram limitiga moslab bo'ladi — HTML tuzilishini buzmasdan.

    Avval bo'sh qator bilan ajratilgan bloklarga (har bir grant — alohida blok)
    bo'lamiz va bloklarni to'ldirib boramiz. Bitta blokning o'zi limitdan katta
    bo'lsagina qator bo'yicha, u ham katta bo'lsa teg chegarasida kesamiz.
    """
    text = text.strip()
    if utf16_len(text) <= limit:
        return [text] if text else []

    chunks, current = [], ""

    def flush():
        nonlocal current
        if current.strip():
            chunks.append(current.strip())
        current = ""

    for block in re.split(r"\n\s*\n", text):
        block = block.strip()
        if not block:
            continue

        if utf16_len(block) > limit:
            flush()
            chunks.extend(_split_oversized(block, limit))
            continue

        candidate = f"{current}\n\n{block}" if current else block
        if utf16_len(candidate) > limit:
            flush()
            current = block
        else:
            current = candidate

    flush()
    return _rebalance_tags(chunks)


def _open_tag_stack(text: str) -> list:
    """Matn oxirida ochiq qolgan teglar ro'yxati (ichkaridan tashqariga)."""
    stack = []
    for m in _TAG.finditer(text):
        name = (m.group(1) or "").lower()
        if name not in ALLOWED_TAGS or m.group(3):     # noma'lum yoki <br/> turi
            continue
        if m.group(0).startswith("</"):
            for i in range(len(stack) - 1, -1, -1):
                if stack[i][0] == name:
                    stack.pop(i)
                    break
        else:
            stack.append((name, m.group(0)))
    return stack


def _rebalance_tags(chunks: list) -> list:
    """Bo'lish paytida ochiq qolgan teglarni yopadi va keyingi qismda qayta ochadi.

    Telegram tugallanmagan tegli xabarni "can't parse entities" xatosi bilan rad
    etadi. Bu ayniqsa <blockquote expandable> kabi ko'p qatorli teglarda muhim.
    """
    fixed, carry = [], []
    for chunk in chunks:
        if carry:
            chunk = "".join(tag for _, tag in carry) + chunk

        stack = _open_tag_stack(chunk)
        if stack:
            chunk += "".join(f"</{name}>" for name, _ in reversed(stack))

        fixed.append(chunk)
        carry = stack
    return fixed


def _split_oversized(block: str, limit: int) -> list:
    """Bitta blok ham limitdan katta bo'lsa — qator, keyin teg chegarasida kesamiz."""
    out, current = [], ""
    for line in block.split("\n"):
        candidate = f"{current}\n{line}" if current else line
        if utf16_len(candidate) > limit:
            if current:
                out.append(current)
                if utf16_len(line) > limit:
                    out.extend(_hard_split(line, limit))
                    current = ""
                else:
                    current = line
            else:
                # Bitta qatorning o'zi juda uzun — teg ichida kesib qo'ymaslik uchun
                # teg chegaralarida bo'lamiz
                out.extend(_hard_split(line, limit))
                current = ""
        else:
            current = candidate
    if current.strip():
        out.append(current)
    return out


def _hard_split(line: str, limit: int) -> list:
    """Oxirgi chora: teglarni butun saqlagan holda bo'lish."""
    parts, current = [], ""
    # Matnni teg va oddiy matn bo'laklariga ajratamiz
    for piece in re.split(r"(<[^>]+>|&(?:#[0-9]+|#x[0-9a-fA-F]+|[a-zA-Z]+);)", line):
        if not piece:
            continue
        if utf16_len(current) + utf16_len(piece) > limit and current:
            parts.append(current)
            current = ""
        if piece.startswith("<") or (piece.startswith("&") and piece.endswith(";")):
            # Never split an HTML tag/attribute or an escaped entity.
            current += piece
        elif utf16_len(piece) > limit:           # juda uzun oddiy matn
            while piece:
                room = limit - utf16_len(current)
                units = 0
                pos = 0
                for char in piece:
                    width = 2 if ord(char) > 0xFFFF else 1
                    if units + width > room:
                        break
                    units += width
                    pos += 1
                if pos == 0:
                    if current:
                        parts.append(current)
                        current = ""
                        continue
                    raise ValueError("Xabar limiti bitta belgidan kichik")
                cut = piece[:pos]
                current += cut
                piece = piece[len(cut):]
                if piece:
                    parts.append(current)
                    current = ""
        else:
            current += piece
    if current:
        parts.append(current)
    return parts


_ANCHOR = re.compile(r'<a\s+href="([^"]*)"[^>]*>(.*?)</a>', re.I | re.S)


def strip_tags_keep_links(html: str) -> str:
    """Teglarni olib tashlaydi, LEKIN havolani matn sifatida saqlab qoladi.

    Ilgari bu joyda oddiy `re.sub(r"<[^>]+>", "", ...)` bor edi. HTML xatosi
    yuz berganda u <a> tegini ham o'chirar va post KANALGA HAVOLASIZ chiqardi.
    Botning butun maqsadi havola yetkazish bo'lgani uchun bu eng yomon
    nosozlik edi — endi havola oddiy matnda qoladi.
    """
    def repl(m):
        url = (m.group(1) or "").replace("&amp;", "&").replace("&quot;", '"')
        text = re.sub(r"<[^>]+>", "", m.group(2) or "").strip()
        if not url:
            return text
        return f"{text}: {url}" if text else url

    out = _ANCHOR.sub(repl, html or "")
    out = re.sub(r"<[^>]+>", "", out)
    return html_module.unescape(out)


# Shu publish() davomida yuborilgan xabarlar (ulashish tugmasi uchun).
_sent_messages = []
_last_result = None



def _post(payload: dict, method: str = "sendMessage") -> tuple:
    """Bitta so'rov yuboradi. Qaytaradi: (muvaffaqiyat, xato_matni)."""
    global _last_result
    _last_result = None
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    try:
        if method == "sendRichMessage" and "attach://nova_cover" in str(payload):
            cover = Path(__file__).resolve().parent / "assets" / "nova-grants-cover.jpg"
            with cover.open("rb") as media:
                data = {key: json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value
                        for key, value in payload.items()}
                resp = requests.post(url, data=data, files={"nova_cover": (cover.name, media, "image/jpeg")}, timeout=(15, 90))
        else:
            resp = requests.post(url, json=payload, timeout=30)
    except requests.RequestException as exc:
        if _never_arrived(exc):
            return False, NOT_SENT + type(exc).__name__
        raise DeliveryUncertain("Telegram javobi noma'lum; avtomatik qayta yuborilmadi") from exc
    except Exception as e:
        return False, type(e).__name__

    if resp.status_code >= 500:
        raise DeliveryUncertain(f"Telegram HTTP {resp.status_code}; yuborish natijasi noma'lum")

    if resp.status_code == 429:
        retry_after = 5
        try:
            retry_after = resp.json().get("parameters", {}).get("retry_after", 5)
        except Exception:
            retry_after = 5
        return False, f"429:{retry_after}"

    try:
        data = resp.json()
    except Exception:
        if resp.status_code < 400:
            raise DeliveryUncertain("Telegram muvaffaqiyat javobi o'qilmadi")
        return False, f"HTTP {resp.status_code}"

    if not isinstance(data, dict):
        raise DeliveryUncertain("Telegram javobining tuzilishi noma'lum")
    if data.get("ok") is True:
        _last_result = data.get("result")
        if method in {"sendMessage", "sendRichMessage"} and not (
                isinstance(_last_result, dict) and type(_last_result.get("message_id")) is int):
            raise DeliveryUncertain("Telegram yetkazilgan xabar identifikatorini qaytarmadi")
        return True, ""
    if data.get("ok") is not False and resp.status_code < 400:
        raise DeliveryUncertain("Telegram natijasi tasdiqlanmadi; qayta yuborilmadi")
    return False, data.get("description", f"HTTP {resp.status_code}")


def send_telegram_message(text: str, target_chat_id: str = None) -> bool:
    """Kanalga xabar yuboradi. Uzun bo'lsa bo'lib, limitlarga rioya qilib yuboradi."""
    if not text or not text.strip():
        print("Bo'sh xabar — yuborilmadi.")
        return False

    text = sanitize_html(text)

    chat_id = target_chat_id or CHANNEL_ID
    if not BOT_TOKEN or BOT_TOKEN in {"your_telegram_bot_token_here", "your_bot_token_here"} or not chat_id:
        print("Telegram sozlamalari topilmadi. Xabar konsolga chiqariladi:")
        print("=" * 60)
        print(text)
        print("=" * 60)
        return False

    chunks = split_message(text)
    print(f"Xabar {len(chunks)} qismga bo'lindi (eng kattasi {max(utf16_len(c) for c in chunks)} belgi).")

    sent_count = 0
    for i, chunk in enumerate(chunks, 1):
        payload = {
            "chat_id": chat_id,
            "text": chunk,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }

        sent = False
        for attempt in range(MAX_SEND_RETRY):
            ok, err = _post(payload)
            if ok:
                _remember_sent()
                print(f"  ✅ {i}/{len(chunks)}-qism yuborildi")
                sent = True
                sent_count += 1
                break

            if err.startswith("429:"):
                wait = int(err.split(":")[1]) + 1
                print(f"  ⏳ Limit (429). {wait}s kutilmoqda...")
                time.sleep(wait)
                continue

            if "can't parse entities" in err.lower():
                print(f"  ⚠️  HTML xatosi: {err}. Teglarsiz qayta yuborilmoqda...")
                payload.pop("parse_mode", None)
                payload["text"] = strip_tags_keep_links(chunk)
                continue

            print(f"  ❌ {i}-qism xatosi: {err}")
            time.sleep(2)

        if not sent:
            if sent_count:
                raise DeliveryUncertain("HTML xabarning faqat bir qismi yetkazildi")
            return False

        if i < len(chunks):
            time.sleep(PAUSE_BETWEEN)

    return True


# ──────────────────────────────────────────────────────────────────
# Rich messages (Bot API 10.1+) — sarlavha, ro'yxat, yig'iladigan bo'lim
# ──────────────────────────────────────────────────────────────────
_rich_supported = None       # None = hali tekshirilmagan


def rich_messages_available() -> bool:
    """sendRichMessage bu bot API'sida bormi — bir marta tekshirib eslab qoladi."""
    global _rich_supported
    if _rich_supported is not None:
        return _rich_supported
    if not BOT_TOKEN:
        _rich_supported = False
        return False

    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendRichMessage",
            json={}, timeout=15)
        # Metod yo'q bo'lsa 404 "Not Found" keladi. Boshqa xato = metod bor.
        _rich_supported = resp.status_code != 404
    except Exception:
        _rich_supported = False

    print(f"Rich messages: {'mavjud' if _rich_supported else 'mavjud emas — HTML ishlatiladi'}")
    return _rich_supported


def _split_blocks(blocks: list, limit: int = MAX_BLOCKS_PER_MESSAGE) -> list:
    """Bloklarni bo'ladi — imkoniyat chegarasida (heading size=3 dan oldin)."""
    cards, card = [], []
    for block in blocks:
        starts_card = block.get("type") == "anchor" or (
            block.get("type") == "heading" and block.get("size") == 3
            and not (card and card[-1].get("type") == "anchor"))
        if starts_card and card:
            cards.append(card)
            card = []
        card.append(block)
    if card:
        cards.append(card)
    groups, current = [], []
    for card in cards:
        count, chars = rich_usage(current + card)
        if current and (count > limit or chars > 30000):
            groups.append(current)
            current = []
        count, chars = rich_usage(card)
        if count > limit or chars > 30000:
            raise ValueError("Bitta grant rich-message chegarasidan katta")
        current.extend(card)
    if current:
        groups.append(current)
    if len(groups) > 1:
        # Message-internal navigation cannot point into another Telegram message.
        groups = [[b for b in group if "anchor_link" not in str(b)]
                  for group in groups]
    return groups


def html_to_plain(html: str) -> str:
    """HTML dan oddiy matn — rich message'ning `text` maydoni uchun."""
    text = re.sub(r"<[^>]+>", "", html or "")
    text = html_module.unescape(text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def send_rich_message(blocks: list, plain_text: str = "", target_chat_id: str = None) -> tuple:
    """Rich message yuboradi.

    Qaytaradi: (to'liq_yuborildi, yuborilgan_qism_soni).

    `sent_count` MUHIM: ilgari bu funksiya faqat True/False qaytarardi va
    3 qismdan 2-si xato bersa `publish()` BUTUN postni HTML da qaytadan
    yuborardi — kanalda yarim takror post paydo bo'lardi. Endi chaqiruvchi
    hech nima yuborilmagandagina zaxiraga o'tadi.

    InputRichMessage da `html`, `markdown` yoki `blocks` dan AYNAN BITTASI
    bo'lishi kerak (rasmiy hujjat, Bot API 10.2). `text` degan maydon yo'q.
    """
    if not blocks or not BOT_TOKEN or not (target_chat_id or CHANNEL_ID):
        return False, 0
    if not rich_messages_available():
        return False, 0

    chat_id = target_chat_id or CHANNEL_ID
    groups = _split_blocks(blocks)
    sent_count = 0

    for i, group in enumerate(groups, 1):
        problems = validate_blocks(group)
        if problems:
            raise ValueError("Rich-message sxemasi: " + "; ".join(problems[:3]))
        payload = {"chat_id": chat_id, "rich_message": {"blocks": group}}

        sent = False
        for attempt in range(MAX_SEND_RETRY):
            ok, err = _post(payload, method="sendRichMessage")
            if ok:
                _remember_sent()
                print(f"  ✅ {i}/{len(groups)}-qism yuborildi (rich, {len(group)} blok)")
                sent = True
                sent_count += 1
                break
            if err.startswith("429:"):
                wait = int(err.split(":")[1]) + 1
                print(f"  ⏳ Limit (429). {wait}s kutilmoqda...")
                time.sleep(wait)
                continue
            if err.startswith(NOT_SENT) and attempt + 1 < MAX_SEND_RETRY:
                print(f"  ⏳ So'rov Telegram'ga yetib bormadi; {10 * (attempt + 1)}s dan keyin qayta uriniladi.")
                time.sleep(10 * (attempt + 1))
                continue
            print(f"  ⚠️  Rich xabar yuborilmadi: {err}")
            return False, sent_count              # HTML zaxirasiga o'tamiz

        if not sent:
            return False, sent_count
        if i < len(groups):
            time.sleep(PAUSE_BETWEEN)

    return True, sent_count


def validate_rich_blocks(blocks: list, plain_text: str = "") -> tuple:
    """Validate locally against our Bot API 10.4 subset, without API probes."""
    problems = validate_blocks(blocks)
    return not problems, "; ".join(problems)


def legacy_rich_blocks(blocks):
    """Remove new display features after a confirmed rejection; keep rich layout."""
    def convert(value):
        if isinstance(value, list):
            out = []
            for v in value:
                if isinstance(v, dict) and v.get("type") == "buttons":
                    links = [{"type": "url", "url": b["url"], "text": b["text"]}
                             for b in v.get("buttons", []) if b.get("url")]
                    if links:
                        out.append({"type": "paragraph", "text": links})
                elif not isinstance(v, dict) or v.get("type") not in {"table", "anchor", "photo"}:
                    converted = convert(v)
                    if not (isinstance(converted, dict) and converted.get("type") == "details" and not converted.get("blocks")):
                        out.append(converted)
            return out
        if isinstance(value, dict):
            if value.get("type") == "date_time":
                return value.get("text", "")
            return {k: convert(v) for k, v in value.items()}
        return value
    return convert(blocks)


def _remember_sent():
    if isinstance(_last_result, dict) and _last_result.get("message_id"):
        _sent_messages.append(_last_result)


def delivery_receipts():
    return [{"message_id": m["message_id"], "chat_id": (m.get("chat") or {}).get("id"),
             "username": (m.get("chat") or {}).get("username")}
            for m in _sent_messages]


def fits_single_message(blocks: list, html_text: str) -> bool:
    """Every fallback must fit too, before the first Telegram write."""
    return (bool(blocks) and not validate_blocks(blocks)
            and len(_split_blocks(blocks)) == 1
            and len(_split_blocks(legacy_rich_blocks(blocks))) == 1
            and bool(html_text.strip())
            and len(split_message(sanitize_html(html_text))) == 1)


def publish_single(blocks: list, html_text: str, target_chat_id: str = None) -> bool:
    if not fits_single_message(blocks, html_text):
        raise ValueError("Digest barcha formatlarda bitta xabarga sig'ishi kerak")
    return publish(blocks, html_text, target_chat_id)


def publish(blocks: list, html_text: str, target_chat_id: str = None) -> bool:
    """Avval rich message bilan urinadi, bo'lmasa HTML ga qaytadi.

    Ikkala ko'rinish ham post_builder.py da BIR MANBADAN quriladi, shuning uchun
    qaysi yo'l ishlashidan qat'i nazar mazmun va HAVOLALAR bir xil bo'ladi.
    """
    _sent_messages.clear()
    # Telegram's native Forward preserves the original post and attribution.
    # A share/url button only sends a link; it is not an equivalent action.
    return _publish(blocks, html_text, target_chat_id)


def _publish(blocks: list, html_text: str, target_chat_id: str = None) -> bool:
    if blocks:
        ok, sent = send_rich_message(blocks, html_to_plain(html_text), target_chat_id)
        if ok:
            return True
        if sent:
            # Qism-qism yuborilib, o'rtada uzilib qoldi. HTML ni qaytadan
            # yuborsak kanalda TAKROR post paydo bo'ladi — shuning uchun
            # yuborilganini qoldirib, xatoni oshkora bildiramiz.
            print(f"  ❌ Rich xabar {sent}-qismdan keyin uzildi. HTML zaxirasi "
                  f"YUBORILMADI (takror postning oldini olish uchun).")
            raise DeliveryUncertain("Rich xabarning faqat bir qismi yetkazildi")
        legacy = legacy_rich_blocks(blocks)
        if legacy != blocks and rich_messages_available():
            ok, sent = send_rich_message(legacy, html_to_plain(html_text), target_chat_id)
            if ok:
                return True
            if sent:
                raise DeliveryUncertain("Legacy rich xabarning faqat bir qismi yetkazildi")
        print("  Rich message ishlamadi — HTML ko'rinishga o'tilmoqda.")
    return send_telegram_message(html_text, target_chat_id)


def notify_admin(text: str) -> bool:
    """Nosozlik haqida adminga shaxsiy xabar.

    `ADMIN_ID` .env.example da bor edi, lekin kodda umuman ishlatilmasdi —
    ya'ni bot buzilsa hech kim bilmasdi. Endi yurish oxirida xulosa keladi.
    Sozlanmagan bo'lsa jimgina o'tkazib yuboriladi.
    """
    if not ADMIN_ID or not BOT_TOKEN or ADMIN_ID == "your_admin_id":
        return False
    try:
        ok, err = _post({
            "chat_id": ADMIN_ID,
            "text": text[:4000],
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        })
    except DeliveryUncertain:
        print("Adminga bildirishnoma yetgani tasdiqlanmadi.")
        return False
    if not ok:
        print(f"  Adminga xabar ketmadi: {err}")
    return ok


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")

    print("--- Bo'lish sinovi ---")
    demo = "\n\n".join(
        f"<b>Grant {i}</b>\n<i>Tavsif matni bu yerda.</i>\n"
        f'<a href="https://example.org/grant/{i}">Batafsil va ariza topshirish</a>'
        for i in range(1, 61)
    )
    parts = split_message(demo)
    print(f"Umumiy uzunlik: {utf16_len(demo)}, qismlar: {len(parts)}")
    for p in parts:
        opened = len(re.findall(r"<a\s", p))
        closed = p.count("</a>")
        status = "OK" if opened == closed else "TEG BUZILDI!"
        print(f"  {utf16_len(p):>5} belgi | <a>={opened} </a>={closed} | {status}")

    print("\n--- Teg tozalash sinovi ---")
    print(sanitize_html('<b>qoladi</b> <script>alert(1)</script> <div>tashlanadi</div> <a href="#">havola</a>'))
