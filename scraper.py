import html
import json
import os
import re
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

sys.stdout.reconfigure(encoding="utf-8")

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
if not SUPABASE_URL or not SUPABASE_KEY:
    print("Missing SUPABASE_URL or SUPABASE_KEY. Set them first (see instructions).")
    sys.exit(1)

BASE = "https://www.eis.gov.lv"
PAGE_URL = BASE + "/EKEIS/Supplier"
API_URL = BASE + "/EKEIS/supplier/searchprocurements"

# How many pages to scan. Quick runs use 10, full runs use 600 (set via MAX_PAGES env var).
MAX_PAGES = int(os.environ.get("MAX_PAGES", "10"))
PAGE_SIZE = 20

# CPV codes are only on each listing's own page, so every lookup is one extra visit to EIS.
# This caps the visits per run; listings that don't fit wait for the next run.
MAX_CPV_LOOKUPS = int(os.environ.get("MAX_CPV_LOOKUPS", "60"))

NOW = datetime.now(ZoneInfo("Europe/Riga")).replace(tzinfo=None)


def start_session():
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36",
    })
    html = session.get(PAGE_URL, timeout=30).text
    match = re.search(r'__RequestVerificationToken[^>]*value="([^"]+)"', html)
    token = match.group(1) if match else None
    return session, token


def fetch_page(session, token, offset):
    payload = {
        "ListMode": 0,
        "Paging": True,
        "IsAllPublishedProcurements": False,
        "FormCode": "SUP.S01",
        "SearchParameters": {
            "IsDynamicProcurementSystemHasBeenApplied": 1,
            "IsDynamicProcurementSystemHasNotBeenApplied": 0,
            "Mode": 1,
            "SearchEventCode": "SUP.810",
            "AdvancedSearch": False,
            "Keywords": None,
            "SearchWithoutGrammaticalCases": False,
            "SearchExactPhrase": False,
            "PublicationDateFrom": "2026-01-01T00:00:00",
            "PublicationDateUntil": None,
            "CpvIdList": [],
            "CpvTable": [],
            "From": offset,
        },
        "Results": [],
        "From": offset,
    }
    headers = {
        "X-Requested-With": "XMLHttpRequest",
        "Origin": BASE,
        "Referer": PAGE_URL,
    }
    if token:
        headers["__RequestVerificationToken"] = token

    last_error = None
    for attempt in range(1, 4):
        try:
            r = session.post(API_URL, json=payload, headers=headers, timeout=60)
            r.raise_for_status()
            event = r.json().get("EventData") or {}
            return event.get("Items", []), event.get("Hits")
        except Exception as e:
            last_error = e
            print(f"  Offset {offset}, attempt {attempt} failed: {e}")
            time.sleep(5 * attempt)
    raise last_error


def is_expired(item):
    """True only if we can clearly tell the submission deadline is in the past."""
    raw = item.get("LastStagePlannedProposalSubmissionTime")
    if not raw:
        return False  # no deadline listed -> keep it
    try:
        deadline = datetime.fromisoformat(str(raw)[:19])
    except ValueError:
        return False  # can't read it -> keep it
    return deadline < NOW


def to_row(item):
    return {
        "id": item["Id"],
        "link": f"https://www.eis.gov.lv/EKEIS/Supplier/Procurement/{item['Id']}",
        "identification_number": item.get("ProcurementIdentificationNumber"),
        "title": item.get("ProcurementTitle"),
        "customer_name": item.get("CustomerTitle"),
        "customer_reg_number": item.get("CustomerRegistrationNumber"),
        "status_code": item.get("StatusCode"),
        "status_title": item.get("StatusTitle"),
        "is_poster": item.get("IsPoster"),
        "announced_at": item.get("ProcurementAnnouncementDate"),
        "submission_deadline": item.get("LastStagePlannedProposalSubmissionTime"),
        "last_amended_at": item.get("LastAmendmentsDate"),
    }


def supabase_headers(prefer=None):
    headers = {
        "apikey": SUPABASE_KEY,
        "Content-Type": "application/json",
    }
    if prefer:
        headers["Prefer"] = prefer
    if SUPABASE_KEY.startswith("eyJ"):  # old-style keys also need this header
        headers["Authorization"] = "Bearer " + SUPABASE_KEY
    return headers


def save_rows(rows):
    headers = supabase_headers("resolution=merge-duplicates,return=minimal")
    r = requests.post(
        SUPABASE_URL + "/rest/v1/eis_listings?on_conflict=id",
        json=rows, headers=headers, timeout=60,
    )
    if r.status_code >= 300:
        print("Supabase said no:", r.status_code, r.text[:500])
        sys.exit(1)


def parse_cpv(page):
    """Pull the CPV codes out of a listing page. Returns None if the page isn't a normal listing page."""
    main_block = re.search(
        r'id="SubjectDescription_CpvMainId"[^>]*>\s*(?:<span class="field-text">(.*?)</span>)?', page, re.S)
    extra_block = re.search(r"var SubjectDescription_CpvAdditionals_items = (\[.*\]);", page)
    if not main_block or not extra_block:
        return None
    main_code = html.unescape(main_block.group(1) or "").strip()
    extras = [(item.get("Title") or "").strip() for item in json.loads(extra_block.group(1))]
    extras = [title for title in extras if title]
    codes = []
    for text in [main_code] + extras:
        match = re.match(r"\d{8}", text)  # "45000000-7 Celtniecibas darbi" -> "45000000"
        if match and match.group() not in codes:
            codes.append(match.group())
    return {
        "cpv_main": main_code or None,
        "cpv_additional": ", ".join(extras) or None,
        "cpv_codes": codes,
    }


def fetch_cpv(session, listing_id):
    r = session.get(f"{PAGE_URL}/Procurement/{listing_id}", timeout=60)
    if r.status_code in (404, 410):  # listing was taken down, don't keep asking for it
        return {"cpv_main": None, "cpv_additional": None, "cpv_codes": []}
    r.raise_for_status()
    cpv = parse_cpv(r.text)
    if cpv is None:
        raise ValueError("no CPV section on the page")
    return cpv


def read_listings(params):
    r = requests.get(
        SUPABASE_URL + "/rest/v1/eis_listings",
        params=params, headers=supabase_headers(), timeout=60,
    )
    if r.status_code >= 300:
        raise RuntimeError(f"Supabase said no: {r.status_code} {r.text[:300]}")
    return r.json()


def listings_needing_cpv(amended):
    """Ids to look up: listings EIS changed since our last look, then never-checked ones, newest first."""
    ids = []
    amended_ids = list(amended)
    for start in range(0, len(amended_ids), 100):
        chunk = ",".join(str(i) for i in amended_ids[start:start + 100])
        for row in read_listings({
            "select": "id,cpv_checked_at",
            "id": f"in.({chunk})",
            "cpv_checked_at": "not.is.null",
        }):
            if amended[row["id"]][:19] > row["cpv_checked_at"][:19]:
                ids.append(row["id"])
    ids = ids[:MAX_CPV_LOOKUPS]
    room = MAX_CPV_LOOKUPS - len(ids)
    if room > 0:
        ids += [row["id"] for row in read_listings({
            "select": "id",
            "cpv_checked_at": "is.null",
            "order": "announced_at.desc.nullslast,id.desc",
            "limit": room,
        })]
    return ids


def update_cpv(session, amended):
    ids = listings_needing_cpv(amended)
    print(f"CPV codes: {len(ids)} listings to look up (max {MAX_CPV_LOOKUPS} per run)")
    done = 0
    failed_in_a_row = 0
    for listing_id in ids:
        time.sleep(1)  # same politeness pause as above
        try:
            cpv = fetch_cpv(session, listing_id)
        except Exception as e:
            print(f"  CPV for listing {listing_id} failed: {e}")
            failed_in_a_row += 1
            if failed_in_a_row == 5:
                print("  5 failures in a row, leaving EIS alone until the next run.")
                break
            continue
        failed_in_a_row = 0
        cpv["cpv_checked_at"] = NOW.isoformat(timespec="seconds")
        r = requests.patch(
            SUPABASE_URL + "/rest/v1/eis_listings", params={"id": f"eq.{listing_id}"},
            json=cpv, headers=supabase_headers("return=minimal"), timeout=60,
        )
        if r.status_code >= 300:
            raise RuntimeError(f"Supabase said no: {r.status_code} {r.text[:300]}")
        done += 1
    print(f"CPV codes: saved for {done} of {len(ids)} listings.")


def main():
    session, token = start_session()
    print("Security token found:", bool(token))
    print("Max pages this run:", MAX_PAGES)
    total_saved = 0
    total_skipped = 0
    amended = {}
    for page in range(MAX_PAGES):
        offset = page * PAGE_SIZE
        items, hits = fetch_page(session, token, offset)
        if not items:
            print("No more listings, stopping.")
            break
        live_items = [i for i in items if not is_expired(i)]
        total_skipped += len(items) - len(live_items)
        if live_items:
            rows = {row["id"]: row for row in map(to_row, live_items)}.values()
            save_rows(list(rows))
            total_saved += len(rows)
            amended.update({i["Id"]: i["LastAmendmentsDate"] for i in live_items if i.get("LastAmendmentsDate")})
        print(f"Page {page + 1}: kept {len(live_items)} of {len(items)} (Hits: {hits})")
        time.sleep(1)  # 1 second pause so they dont think theyre getting ddosed
    print(f"Done. Saved/updated {total_saved} listings, skipped {total_skipped} expired.")

    # The listings above are already saved, so a CPV problem is reported but doesn't fail the run.
    try:
        update_cpv(session, amended)
    except Exception as e:
        print("::warning::CPV codes were not updated. Has sql/001_add_cpv_columns.sql been run in Supabase?", e)


if __name__ == "__main__":
    main()
