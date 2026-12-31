"""5-bosqich: takrorlar — aniq kalitlar bo'yicha guruhlash va tashkilot tarixi."""

import database
import runtime
from discovery import candidate_quality
from link_resolver import (canonical_url_key, host_of, is_aggregator, is_blocked,
                           program_fingerprint, root_domain)
from selection_policy import cycle_hint, discovery_priority

RECENT_PER_SITE = 5


def attach_recent_posts(items):
    """Give the editor this organisation's recent posts.

    Exact keys cannot see that "OSCE Academy: Magistratura uchun grant" and
    "Magistraturada BEPUL o'qing" on another page are one call.
    """
    if not runtime.DB_READY or not items:
        return
    sites = {}
    for row in database.recent_posts():
        sites.setdefault(root_domain(host_of(row.get("url", ""))), []).append(row)
    for grant in items:
        rows = sites.get(root_domain(host_of(grant["url"])), [])[-RECENT_PER_SITE:]
        if rows:
            grant["_recent_posts"] = [f"{str(r.get('title'))[:120]} ({str(r.get('posted_date'))[:10]})" for r in rows]


def deduplicate(items):
    """5-bosqich: asl havola, kanonik kalit, semantik slug va barmoq izi bo'yicha takrorlarni tashlash."""
    # Har bir grant uchun semantik slug va kanonik kalit tayyorlaymiz, agregatorlarni suzamiz
    clean_items = []
    for g in sorted(items, key=candidate_quality, reverse=True):
        u = g.get("url", "")
        if not u or is_aggregator(u) or is_blocked(u):
            continue
        title = g.get("title", "")
        if not g.get("canonical_url_key"):
            g["canonical_url_key"] = canonical_url_key(u, title)
        if not g.get("program_fingerprint"):
            g["program_fingerprint"] = program_fingerprint(title, u)
        if not g.get("semantic_slug"):
            g["semantic_slug"] = database.make_semantic_slug(title, host_of(u), g.get("deadline_iso"), u)
        clean_items.append(g)

    items = clean_items
    url_queries = [g["url_key"] for g in items if g.get("url_key")] + [g["canonical_url_key"] for g in items if g.get("canonical_url_key")]
    seen_urls = runtime.seen_url_keys(url_queries)
    seen_exact_urls = database.get_seen_urls([g["url"] for g in items]) if runtime.DB_READY else set()
    seen_fps = database.get_seen_fingerprint_scopes([g["fingerprint"] for g in items if g.get("fingerprint")]) if runtime.DB_READY else set()
    seen_slugs = database.get_seen_semantic_slugs([g["semantic_slug"] for g in items if g.get("semantic_slug")]) if runtime.DB_READY else set()
    prior_rows = database.posted_identity_rows(items) if runtime.DB_READY else []

    # Group connected identities before choosing representatives. A later
    # bridging article can connect two earlier records; a greedy set misses it.
    parents = list(range(len(items)))
    def root(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i
    owners = {}
    for i, g in enumerate(items):
        domain = root_domain(host_of(g["url"]))
        identities = [
            ("url", g.get("url_key")), ("url", g.get("canonical_url_key")),
            ("title", (g.get("fingerprint"), domain) if g.get("fingerprint") else None),
            ("program", g.get("program_fingerprint")), ("slug", g.get("semantic_slug")),
        ]
        for kind, identity in identities:
            if not identity:
                continue
            key = (kind, identity)
            if key in owners:
                parents[root(i)] = root(owners[key])
            else:
                owners[key] = i
    groups = {}
    for i, g in enumerate(items):
        groups.setdefault(root(i), []).append(g)

    unique, duplicates_to_save = [], []
    dropped_db = dropped_batch = 0
    for group in groups.values():
        in_database = any(
            g.get("url") in seen_exact_urls or g.get("url_key") in seen_urls or g.get("canonical_url_key") in seen_urls
            or (g.get("fingerprint"), root_domain(host_of(g["url"]))) in seen_fps
            or g.get("semantic_slug") in seen_slugs
            for g in group)
        if in_database:
            for grant in group:
                incoming_year = cycle_hint(grant.get("title"))
                matches = [row for row in prior_rows if (
                    row.get("url") == grant["url"] or row.get("url_key") in {grant.get("url_key"), grant.get("canonical_url_key")}
                    or (row.get("semantic_slug") and row.get("semantic_slug") == grant.get("semantic_slug"))
                    or (row.get("fingerprint") and row.get("fingerprint") == grant.get("fingerprint")
                        and root_domain(host_of(row.get("url", ""))) == root_domain(host_of(grant["url"]))))]
                known_years = [cycle_hint(row.get("title")) for row in matches]
                known_years = [year for year in known_years if year]
                if incoming_year and matches and (not known_years or incoming_year > max(known_years)):
                    runtime.hold_for_review(grant, "new_intake_same_programme_needs_confirmation")
                    runtime.log(f"   Yangi qabul davri tekshiruvga qoldi: {grant.get('title', '')[:70]}")
                    grant["_cycle_review"] = True
            dropped_db += len(group)
            duplicates_to_save.extend({"grant": g, "status": "duplicate", "key": g.get("source_key")} for g in group if not g.get("_cycle_review"))
            continue
        winner = group[0]  # already ordered by evidence quality
        winner["_aliases"] = group[1:]
        unique.append(winner)
        dropped_batch += len(group) - 1

    if duplicates_to_save:
        runtime.save_grants_batch(duplicates_to_save)

    attach_recent_posts(unique)
    runtime.log(f"── Takrorlar tashlandi: bazada bor {dropped_db} ta, shu yurishda takror {dropped_batch} ta")
    runtime.log(f"── Post uchun qoldi: {len(unique)} ta")
    return sorted(unique, key=lambda g: (*discovery_priority(g), *candidate_quality(g)), reverse=True)
