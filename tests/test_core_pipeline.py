"""Lost sends, programme identity, deadlines and retry backoff (Dec 2026 rewrite)."""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import requests

import channel_state
import database
import deadlines
import dedup
import delivery_journal as journal
import discovery
import link_resolver
import main
import official_evidence
import publishing
import reminders
import retry_memory
import runtime
import telegram_bot
from ai_agent import _attach_urls, _build_prompt
from link_resolver import program_fingerprint
from opportunity_content import opportunity_summary
from post_builder import build_post
from selection_policy import assess_exclusion
from test_reliability import grant, use_database

NOW = datetime.now(timezone.utc)
SOON = NOW + timedelta(days=40)


# ── Lost Telegram answers ─────────────────────────────────────────
def lost_send(monkeypatch, day=None, kind="digest", reminder_urls=()):
    db = use_database(monkeypatch)
    def timeout(*args):
        raise telegram_bot.DeliveryUncertain("timeout")
    with pytest.raises(telegram_bot.DeliveryUncertain):
        journal.deliver("@Nova_Grants", kind, [], "Test", [{"grant": grant(), "status": "posted"}],
                        timeout, 1, reminder_urls)
    if day:
        db.rows[0]["url_key"] = db.rows[0]["url_key"][:-10] + day
    return db


def channel(monkeypatch, *posts):
    monkeypatch.setattr(channel_state, "SETTLE", timedelta(0))
    monkeypatch.setattr(channel_state, "fetch_posts", lambda target: list(posts))


def test_absent_old_post_releases_its_grants_for_a_new_digest(monkeypatch):
    db = lost_send(monkeypatch, "2020-01-01")
    channel(monkeypatch, (636, NOW - timedelta(days=1)))
    sends = []
    assert journal.resume("@Nova_Grants", "digest", lambda *a: sends.append(a) or True) is None
    assert sends == [] and [r["status"] for r in db.rows] == ["delivery_prepared"]


def test_absent_post_of_today_is_sent_once(monkeypatch):
    db = lost_send(monkeypatch)
    channel(monkeypatch, (636, NOW - timedelta(days=1)))
    sends = []
    assert journal.resume("@Nova_Grants", "digest", lambda *a: sends.append(a) or True) == 1
    assert len(sends) == 1 and [r["status"] for r in db.rows] == ["delivery_done", "posted"]


def test_post_found_in_channel_is_recorded_not_resent(monkeypatch):
    db = lost_send(monkeypatch)
    channel(monkeypatch, (636, NOW - timedelta(days=1)), (637, datetime.now(timezone.utc)))
    sends = []
    assert journal.resume("@Nova_Grants", "digest", lambda *a: sends.append(a) or True) == 0
    assert sends == [] and [r["status"] for r in db.rows] == ["delivery_done", "posted"]


def test_unknown_send_of_today_still_blocks_only_its_own_kind(monkeypatch):
    lost_send(monkeypatch, kind="reminder")
    with pytest.raises(journal.UncertainDelivery):
        journal.resume("@Nova_Grants", "reminder", lambda *a: True)
    assert journal.resume("@Nova_Grants", "digest", lambda *a: True) is None


def test_channel_evidence_needs_coverage_and_a_single_match(monkeypatch):
    claim = NOW - timedelta(hours=5)
    def state(*posts, known=()):
        monkeypatch.setattr(channel_state, "fetch_posts", lambda target: list(posts) or None)
        return channel_state.delivery_state("@Nova_Grants", claim, known, NOW)[0]
    before, inside = (1, claim - timedelta(days=1)), (2, claim + timedelta(minutes=2))
    assert state() == "unknown"
    assert state((5, claim + timedelta(hours=1))) == "unknown"        # page starts too late
    assert state(before) == "absent"
    assert state(before, inside) == "delivered"
    assert state(before, inside, known={2}) == "absent"
    assert state(before, inside, (3, claim + timedelta(minutes=3))) == "unknown"
    assert channel_state.delivery_state("@Nova_Grants", NOW, (), NOW)[0] == "unknown"


def test_channel_page_is_parsed_even_when_posts_are_not_rendered():
    html = '''<div data-post="Nova_Grants/635">Please open Telegram <time datetime="2026-12-24T06:34:12+00:00"></time></div>
    <div data-post="Nova_Grants/636"><time class="time">0:15</time><time datetime="2026-12-25T06:29:32+00:00"></time></div>'''
    assert channel_state.parse_posts(html, "nova_grants") == [
        (635, datetime(2026, 12, 24, 6, 34, 12, tzinfo=timezone.utc)),
        (636, datetime(2026, 12, 25, 6, 29, 32, tzinfo=timezone.utc))]


@pytest.mark.parametrize("error,arrived", [
    (requests.ConnectionError("Connection aborted.", TimeoutError("The write operation timed out")), False),
    (requests.ConnectTimeout("connect"), False),
    (requests.ReadTimeout("read"), True),
    (requests.ConnectionError("Connection aborted.", ConnectionResetError(104, "reset by peer")), True),
])
def test_only_a_provably_incomplete_request_may_be_repeated(monkeypatch, error, arrived):
    def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr(telegram_bot, "BOT_TOKEN", "test")
    monkeypatch.setattr(telegram_bot.requests, "post", fail)
    if arrived:
        with pytest.raises(telegram_bot.DeliveryUncertain):
            telegram_bot._post({}, "sendRichMessage")
    else:
        assert telegram_bot._post({}, "sendRichMessage")[1].startswith(telegram_bot.NOT_SENT)


def test_interrupted_cover_upload_is_retried_in_the_same_format(monkeypatch):
    replies = iter([(False, telegram_bot.NOT_SENT + "ConnectionError"), (True, "")])
    methods = []
    monkeypatch.setattr(telegram_bot, "BOT_TOKEN", "test")
    monkeypatch.setattr(telegram_bot, "CHANNEL_ID", "test")
    monkeypatch.setattr(telegram_bot, "_rich_supported", True)
    monkeypatch.setattr(telegram_bot.time, "sleep", lambda *a: None)
    monkeypatch.setattr(telegram_bot, "_post", lambda payload, method="sendMessage": methods.append(method) or next(replies))
    assert telegram_bot.publish([{"type": "paragraph", "text": "Test"}], "Test")
    assert methods == ["sendRichMessage"] * 2


def test_cover_is_small_enough_to_upload_quickly():
    cover = official_evidence.__file__.rsplit("official_evidence", 1)[0] + "assets/nova-grants-cover.jpg"
    with open(cover, "rb") as media:
        assert len(media.read()) < 400_000


def test_unanswered_reminder_does_not_cancel_the_digest(monkeypatch):
    use_database(monkeypatch)
    stages = []
    def lost():
        raise telegram_bot.DeliveryUncertain("timeout")
    monkeypatch.setattr(runtime, "DRY_RUN", False)
    monkeypatch.setattr(runtime, "DB_READY", False)      # restored after run() sets it
    monkeypatch.setattr(runtime, "CHANNEL_ID", "@Nova_Grants")
    monkeypatch.setattr(main, "init_db", lambda **kwargs: True)
    monkeypatch.setattr(main, "send_reminders", lost)
    monkeypatch.setattr(main, "collect_candidates", lambda: stages.append("collect") or [])
    reports = []
    monkeypatch.setattr(main, "notify_admin", reports.append)
    main.run()
    assert stages == ["collect"] and "Eslatma natijasi" in reports[0]


# ── One programme, or several? ────────────────────────────────────
@pytest.mark.parametrize("a,b", [
    (("RESCO Erasmus Mundus Scholarship 2027", "https://resco-master.eu/apply"),
     ("Erasmus Mundus MAGMa Scholarship 2027", "https://gla.ac.uk/magma")),
    (("DAAD EPOS Scholarship", "https://daad.de/epos"), ("DAAD Research Grants", "https://daad.de/research")),
    (("Amgen Scholars NUS", "https://nus.edu.sg/amgen"), ("Amgen Scholars Tokyo", "https://u-tokyo.ac.jp/amgen")),
    (("OIST Research Internship", "https://oist.jp/internship"), ("OIST PhD Programme", "https://oist.jp/phd")),
])
def test_umbrella_name_does_not_merge_separate_programmes(monkeypatch, a, b):
    assert program_fingerprint(*a) != program_fingerprint(*b)
    monkeypatch.setattr(runtime, "DB_READY", False)
    items = [{**grant(i), "title": t, "url": u, "url_key": u[8:], "fingerprint": f"f{i}"} for i, (t, u) in enumerate([a, b])]
    assert len(dedup.deduplicate(items)) == 2


def test_same_erasmus_programme_from_two_sources_is_still_one(monkeypatch):
    monkeypatch.setattr(runtime, "DB_READY", False)
    titles = ["Erasmus Mundus EMLE Scholarship 2027 (Fully Funded)", "Erasmus Mundus EMLE Scholarship 2027 | Fully Funded"]
    items = [{**grant(i), "title": t, "url": f"https://emle.org/{i}", "url_key": f"emle.org/{i}", "fingerprint": ""}
             for i, t in enumerate(titles)]
    assert len(dedup.deduplicate(items)) == 1


def test_old_umbrella_duplicate_gets_a_second_look(monkeypatch):
    use_database(monkeypatch, [
        {"url": "a", "url_key": "a", "source_key": "lost", "status": "duplicate", "semantic_slug": "gla.ac.uk:erasmus"},
        {"url": "b", "url_key": "b", "source_key": "real", "status": "duplicate", "semantic_slug": "kaust.edu.sa:kaust:mewc"},
        {"url": "c", "url_key": "c", "source_key": "done", "status": "posted", "semantic_slug": "x.org:erasmus"}])
    assert database.get_seen_source_keys(["lost", "real", "done"]) == {"real", "done"}


def test_editor_sees_recent_posts_of_the_same_organisation_only(monkeypatch):
    use_database(monkeypatch, [
        {"url": "https://osce-academy.net/", "url_key": "o", "title": "OSCE Academy magistratura", "status": "posted",
         "posted_date": NOW.isoformat()},
        {"url": "https://other.example/", "url_key": "x", "title": "Other", "status": "posted", "posted_date": NOW.isoformat()}])
    monkeypatch.setattr(runtime, "DB_READY", True)
    g = {**grant(), "url": "https://osce-academy.net/ru/admission-2/"}
    dedup.attach_recent_posts([g])
    assert len(g["_recent_posts"]) == 1 and "OSCE Academy" in _build_prompt([g])


def test_repeat_verdict_requires_history_we_supplied():
    verdict = {"reason": "already_posted", "evidence": ""}
    assert assess_exclusion(verdict, {"_recent_posts": ["OSCE Academy"]}).state == "reject"
    assert assess_exclusion(verdict, {}).state == "retry"


# ── Deadlines ─────────────────────────────────────────────────────
def found(text, **kw):
    date_, _ = deadlines.find_deadline(text, **kw)
    return date_ and date_.date()


@pytest.mark.parametrize("template", [
    "Deadline for applications:\n{d}", "{d} – Application deadline\nResults follow later",
    "Applications are open until {d}", "Submit your application by {d}", "Applications close {d}"])
def test_deadline_layouts_of_official_pages(template):
    assert found(template.format(d=SOON.strftime("%d %B %Y"))) == SOON.date()


def test_application_period_uses_its_end():
    start, end = NOW + timedelta(days=5), NOW + timedelta(days=50)
    assert found(f"Application period: {start:%d %B %Y} - {end:%d %B %Y}") == end.date()


def test_other_dates_are_not_application_deadlines():
    assert found(f"Deadline for referees: {SOON:%d %B %Y}") is None
    assert found(f"The programme starts {SOON:%d %B %Y}") is None
    past = NOW - timedelta(days=30)
    assert found(f"Application deadline: {past:%d %B %Y}\n{SOON:%d %B %Y} opening ceremony") is None


def test_missing_year_is_inferred_only_when_near_and_allowed():
    text = f"Deadline: {SOON:%d %B}"
    assert found(text) is None
    assert found(text, yearless=deadlines.LISTING_HORIZON) == SOON.date()
    passed = NOW - timedelta(days=20)
    assert found(f"Deadline: {passed:%d %B}", yearless=deadlines.LISTING_HORIZON) is None
    assert deadlines.official_deadline(text)[0] is None                       # page never names the year
    assert deadlines.official_deadline(text + f"\nIntake {SOON.year}")[0].date() == SOON.date()


def test_uzbek_until_suffix_is_a_deadline():
    months = "yanvar fevral mart aprel may iyun iyul avgust sentabr oktabr noyabr dekabr".split()
    name = months[SOON.month - 1]
    assert found(f"Hujjatlar {SOON.year}-yil {SOON.day}-{name}gacha qabul qilinadi") == SOON.date()
    graduation = f"{SOON.year}-yil {SOON.day}-{name}gacha bakalavriatni tamomlaydigan nomzodlar qatnashadi"
    assert found(graduation) is None and deadlines.listing_deadline(graduation) is None


def test_ai_date_is_confirmed_by_its_place_on_the_page():
    day = f"{SOON:%d %B %Y}"
    page = f"Application deadline\n{day}\nThe course begins next year."
    assert deadlines.quote_confirms(deadlines.iso(SOON), day, page)
    assert not deadlines.quote_confirms(deadlines.iso(SOON + timedelta(days=1)), day, page)
    assert not deadlines.quote_confirms(deadlines.iso(SOON), day, f"The festival is held on {day} in Rome.")
    assert not deadlines.quote_confirms(deadlines.iso(SOON), day, "No date here.")


def test_announcement_deadline_survives_and_is_labelled():
    listing = {**grant(), "summary": f"Deadline: {SOON:%d %B %Y}"}
    discovery.enrich_deadlines([listing])
    verified = {**listing, "summary": "Official page without a date.", "official_evidence_url": listing["url"]}
    discovery.enrich_deadlines([verified])
    assert verified["deadline_iso"] is None
    card = _attach_urls({"cards": [{"index": 1, "name": "Fellowship", "summary": "Tavsif", "eligibility": "Talabalar"}]}, [verified])["cards"][0]
    assert card["deadline_iso"][:10] == SOON.date().isoformat() and card["deadline_from_listing"]
    blocks, html = build_post("Test", [card])
    assert "e'lon bo'yicha" in str(blocks) and "e'lon bo'yicha" in html
    assert telegram_bot.fits_single_message(blocks, html)


def test_deadline_cut_from_the_summary_is_read_from_the_whole_article():
    body = ("<p>Deadline matters, so prepare before the deadline.</p>" + "<p>Benefits of the fellowship.</p>" * 200
            + f"<p>The last date to apply is {SOON:%d %B %Y}.</p>")
    g = {**grant(), "feed_html": body, "summary": opportunity_summary(body)}
    assert found(g["summary"]) is None
    assert discovery.enrich_deadlines([g])[0]["listing_deadline_iso"][:10] == SOON.date().isoformat()


def test_article_deadline_is_the_repeated_one_not_the_nearest():
    other, later = SOON - timedelta(days=9), SOON + timedelta(days=9)
    article = (f"The application deadline is {SOON:%d %B %Y}.\nReferees: submit their letter by {later:%d %B %Y}\n"
               f"Apply by {SOON:%d %B %Y}\nRelated\nAnother Summit, deadline {other:%d %B %Y}")
    assert found(article) == other.date()
    assert deadlines.listing_deadline(article).date() == SOON.date()
    once = f"Deadline: {SOON:%d %B %Y}\nAnother Summit, deadline {other:%d %B %Y}"
    assert deadlines.listing_deadline(once).date() == SOON.date()
    assert deadlines.listing_deadline("No date") is None


def test_excerpt_feed_takes_the_deadline_from_the_opened_article(monkeypatch):
    official = grant()["url"]
    page = (f'<article><p>{"Fully funded research fellowship. " * 10}</p><p>Deadline: {SOON:%d %B %Y}</p>'
            f'<a href="{official}">Apply now</a></article>')
    monkeypatch.setattr(link_resolver, "_get", lambda url, **kw: SimpleNamespace(status_code=200, url=url, text=page))
    g = {**grant(), "url": "https://opportunitiescorners.com/fellowship/", "feed_html": "<p>Short excerpt […]</p>",
         "summary": "Short excerpt […]"}
    resolved = link_resolver.resolve_grant(g)
    assert resolved["url"] == official
    assert discovery.enrich_deadlines([resolved])[0]["listing_deadline_iso"][:10] == SOON.date().isoformat()


def test_date_without_official_evidence_is_labelled_unless_official():
    base = {**grant(), "evidence_from_listing": True, "summary": f"Deadline: {SOON:%d %B %Y}"}
    def card_for(source):
        discovery.enrich_deadlines([source])
        return _attach_urls({"cards": [{"index": 1, "name": "F", "summary": "T", "eligibility": "Talabalar"}]}, [source])["cards"][0]
    assert card_for(dict(base))["deadline_from_listing"]
    official = deadlines.iso(SOON + timedelta(days=3))
    card = card_for({**base, "official_deadline_iso": official})
    assert card["deadline_iso"][:10] == official[:10] and not card.get("deadline_from_listing")


def test_reminder_keeps_the_saved_deadline_when_the_official_page_has_none(monkeypatch):
    near, official = NOW + timedelta(days=3), NOW + timedelta(days=4)
    sent, page_date = [], {}
    monkeypatch.setattr(runtime, "DB_READY", False)
    monkeypatch.setattr(reminders, "get_grants_nearing_deadline", lambda days: [{**grant(), "deadline": near.isoformat()}])
    monkeypatch.setattr(reminders, "verify_official_pages", lambda items: [
        official_evidence.Evidence({**g, **page_date, "official_evidence_url": g["url"], "summary": "Official page."}, "ready") for g in items])
    monkeypatch.setattr(publishing, "generate_post_content", lambda batch: _attach_urls(
        {"cards": [{"index": 1, "name": "Fellowship", "summary": "Tavsif", "eligibility": "Talabalar"}]}, batch))
    monkeypatch.setattr(runtime, "publish_post", lambda blocks, html: sent.append(str(blocks) + html) or True)
    monkeypatch.setattr(runtime, "mark_reminder_sent", lambda url: None)
    reminders.send_reminders()
    assert len(sent) == 1 and sent[0].count(reminders._deadline_label(near.isoformat()) + " (e'lon bo'yicha") == 2   # rich and HTML
    page_date["official_deadline_iso"] = deadlines.iso(official)
    reminders.send_reminders()
    assert reminders._deadline_label(official.isoformat()) in sent[1] and "bo'yicha" not in sent[1]


def test_official_deadline_wins_over_the_announcement():
    g = {**grant(), "listing_deadline_iso": "2099-01-01T00:00:00Z", "official_evidence_url": "https://university.example",
         "official_deadline_iso": deadlines.iso(SOON)}
    assert discovery.enrich_deadlines([g])[0]["deadline_iso"] == deadlines.iso(SOON)


def test_deadline_is_read_from_the_dates_page(monkeypatch):
    call = ("<main><h1>Research Fellowship 1</h1><p>Applicants of all nationalities may apply. " + "Funding is provided. " * 12
            + '</p><a href="/apply/dates">Important dates</a></main>')
    dates = "<main><p>" + "Read the schedule carefully. " * 8 + f"</p><p>Application deadline: {SOON:%d %B %Y}</p></main>"
    def get(url, **kw):
        html = dates if url.endswith("/dates") else call
        return SimpleNamespace(status_code=200, url=url, text=html, content=html.encode())
    monkeypatch.setattr(official_evidence, "_get", get)
    result = official_evidence.verify_one(grant())
    assert result.status == "ready" and result.grant["official_deadline_iso"][:10] == SOON.date().isoformat()
    assert f"{SOON:%d %B %Y}" in result.grant["summary"]


# ── Retry backoff ─────────────────────────────────────────────────
def test_backoff_grows_and_counts_one_failure_a_day():
    memory, day = {}, date(2026, 12, 1)
    retry_memory.note_failure(memory, "k", day)
    retry_memory.note_failure(memory, "k", day)
    assert memory["k"][0] == 1
    assert not retry_memory.is_due(memory, "k", day) and retry_memory.is_due(memory, "k", day + timedelta(days=1))
    retry_memory.note_failure(memory, "k", day + timedelta(days=1))
    assert not retry_memory.is_due(memory, "k", day + timedelta(days=3))
    assert retry_memory.is_due(memory, "k", day + timedelta(days=4))
    assert retry_memory.is_due(memory, "new", day)


def test_memory_round_trip_and_damage_never_stop_a_run(monkeypatch):
    db = use_database(monkeypatch)
    memory = {"k": [2, retry_memory._today().isoformat()], "old": [1, "2020-01-01"]}
    assert retry_memory.save(memory) and retry_memory.save(memory)
    assert len(db.rows) == 1 and list(retry_memory.load()) == ["k"]
    db.rows[0]["source_url"] = "broken"
    assert retry_memory.load() == {}
    db.fail_writes = True
    assert retry_memory.save(memory) is False


def test_missing_evidence_backs_off_although_the_link_opens(monkeypatch):
    key = grant()["source_key"]
    discovery.RETRIES[key] = [1, "2020-01-01"]
    monkeypatch.setattr(runtime, "DB_READY", False)
    monkeypatch.setattr(discovery, "resolve_grant", lambda g: g)
    monkeypatch.setattr(publishing, "generate_post_content", lambda batch: {
        "cards": [], "unverified_urls": [grant()["url"]],
        "decisions": [{"url": grant()["url"], "state": "retry", "reason": "insufficient_evidence"}]})
    assert publishing.publish(discovery.resolve_links([grant()])) == 0
    assert discovery.RETRIES[key][0] == 2


def test_dead_link_leaves_room_but_a_crash_is_not_counted(monkeypatch):
    def resolve(g):
        if g["title"].endswith("2"):
            raise ValueError("bug")
        return g if g["title"].endswith("3") else {**g, "url": ""}
    monkeypatch.setattr(discovery, "resolve_grant", resolve)
    discovery.resolve_links([grant(1), grant(2)])
    assert discovery.RETRIES == {}            # nothing opened: an outage, not dead links
    discovery.resolve_links([grant(1), grant(2), grant(3)])
    assert list(discovery.RETRIES) == [grant(1)["source_key"]]
    monkeypatch.setattr(runtime, "DB_READY", False)
    monkeypatch.setattr(discovery, "fetch_all", lambda: [grant(1), grant(2)])
    assert [g["title"] for g in discovery.collect_candidates()] == [grant(2)["title"]]
