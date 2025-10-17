#!/usr/bin/env python3
"""
scrape_profiles.py

What it does:
- Crawl the specified base URLs (and basic pagination)
- For each profile page, detect if profile contains a travel/airplane indicator
- If airplane present, attempt to extract:
    - stage_name
    - travel_destination / travel_dates (where traveling + dates when available)
    - home_location
    - profile_url, source_site
    - real_name (looked up from local celeb_sheet.csv if present)

Output:
- results.csv (CSV of all found profiles)
- prints a small JSON sample at end

Notes:
- This uses heuristics. For production scraping you may need per-site selectors.
- Respect robots.txt & site terms of service before running.
"""
import re
import time
import csv
import sys
from urllib.parse import urljoin, urlparse, parse_qs, urlencode
import requests
from bs4 import BeautifulSoup
from tqdm import tqdm
import pandas as pd
from dateutil import parser as dateparser
from pathlib import Path
import json

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; profile-scraper/1.0; +https://example.com/bot)"
}

# User-provided sites (from your message)
BASE_SITES = [
    "https://tryst.link/search?gender%5B%5D=female&loc=&page=1&q=porn+star&trans=false&within=50kms",
    "https://porncompanions.com/",
    "https://www.cravetheauto.com/autograph-appearances",
    "https://www.eros.com/california/los_angeles/files/3902032.htm?cat=32",
    # Note: We will treat eros.com as a pattern; script will try to discover pagination/other states.
]

# Some settings
REQUEST_DELAY = 0.8  # seconds between requests (be polite)
MAX_PAGES_PER_SITE = 50  # hard cap to avoid runaway crawling

# Local celeb sheet file (optional)
CELEB_SHEET_PATH = Path(
    "celeb_sheet.csv"
)  # expects columns: stage_name,real_name (CSV)

# Output
OUT_CSV = Path("results.csv")

# Heuristic helpers
plane_indicators = [
    "plane",
    "airplane",
    "fa-plane",
    "fa-plane",
    "flight",
    "✈",
    "air travel",
    "air-travel",
]

date_regex = re.compile(
    r"((?:\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\b\s+\d{1,2}(?:st|nd|rd|th)?(?:,\s*\d{4})?)|"
    r"(\d{4}-\d{2}-\d{2})|"
    r"(\b\d{1,2}[\/\-]\d{1,2}[\/\-]\d{2,4}\b)|"
    r"((?:Arriv(?:ing|al)|Available|Dates?)[:\s]*[A-Za-z0-9\-\–\,\s]+))",
    flags=re.I,
)


def load_celeb_sheet(path: Path):
    if not path.exists():
        return {}
    df = pd.read_csv(path)
    mapping = {}
    if "stage_name" in df.columns and "real_name" in df.columns:
        for _, r in df.iterrows():
            mapping[str(r["stage_name"]).strip().lower()] = str(r["real_name"]).strip()
    else:
        # try first two columns
        cols = list(df.columns)
        if len(cols) >= 2:
            for _, r in df.iterrows():
                mapping[str(r[cols[0]]).strip().lower()] = str(r[cols[1]]).strip()
    return mapping


def request_get(url, **kwargs):
    try:
        r = requests.get(url, headers=HEADERS, timeout=20, **kwargs)
        r.raise_for_status()
        return r
    except Exception as e:
        print(f"[WARN] Request failed: {url} -> {e}", file=sys.stderr)
        return None


def has_plane_indicator(soup: BeautifulSoup):
    # Look for images or icons related to plane
    # 1) look for text containing the airplane unicode
    text = soup.get_text(separator=" ").lower()
    if "✈" in text or "airplane" in text or "plane" in text:
        # but 'plane' is generic; we check for proximity to travel words
        if re.search(
            r"(✈|airplan|flight|travel|arriv|depart|available)", text, flags=re.I
        ):
            return True

    # 2) look for <img> src/alt that include plane words
    for img in soup.find_all("img"):
        src = (img.get("src") or "").lower()
        alt = (img.get("alt") or "").lower()
        if any(p in src for p in plane_indicators) or any(
            p in alt for p in plane_indicators
        ):
            return True

    # 3) look for font-awesome or icon classes like fa-plane
    for tag in soup.find_all(True):
        classes = tag.get("class") or []
        for cls in classes:
            if any(ind in cls.lower() for ind in plane_indicators):
                return True

    # fallback: check for words "Travelling to" / "Traveling to" nearby
    if re.search(
        r"(travell?ing to|travell?ing from|available in|arriv(?:ing|al)|coming to)\s",
        text,
        flags=re.I,
    ):
        return True

    return False


def extract_name(soup: BeautifulSoup, url: str):
    # Try common patterns: h1, title, profile-name
    h1 = soup.find("h1")
    if h1 and h1.get_text(strip=True):
        return h1.get_text(strip=True)
    # meta title
    t = soup.title.string if soup.title else ""
    if t:
        return t.strip().split("|")[0].strip()
    # fallback: last part of URL
    parsed = urlparse(url)
    last = Path(parsed.path).stem
    if last:
        return last.replace("_", " ").replace("-", " ").title()
    return ""


# -----------------------------
# EROS HELPERS
# -----------------------------
def eros_find_travel_profile_links(base_url: str, soup: BeautifulSoup):
    """
    On Eros listing pages, cards that are traveling display an airplane icon.
    We try to limit to those cards by checking the anchor/card container text for plane indicators.
    """
    links = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        full = urljoin(base_url, href)
        if "/files/" not in full:
            continue
        # check card/container text for plane indicator
        container = a
        for _ in range(3):
            if container and container.parent:
                container = container.parent
        card_text = (
            container.get_text(" ", strip=True)
            if container
            else a.get_text(" ", strip=True)
        ).lower()
        if re.search(r"(✈|airplan|plane|travell?ing|visiting)", card_text, flags=re.I):
            links.add(full)
    return list(links)


def eros_parse_profile(soup: BeautifulSoup):
    """Extract phone, email, socials, notes and current city from an Eros profile page."""
    text = soup.get_text("\n", strip=True)
    # City/where: often appears as "Escort in <City>" or breadcrumb
    where = None
    m = re.search(r"Escort in\s+([A-Za-z\s,]+)", text, flags=re.I)
    if m:
        where = m.group(1).strip()
    if not where:
        bc = soup.select_one(".breadcrumbs, nav.breadcrumbs")
        if bc:
            where = bc.get_text(" ", strip=True)

    # Contact section
    phone = None
    email = None
    contact_block = soup.find(string=re.compile(r"Contact Details", re.I))
    if contact_block:
        blk = contact_block.find_parent()
        if blk:
            # phone
            m = re.search(r"(\+?\d[\d\s().-]{6,})", blk.get_text(" ", strip=True))
            if m:
                phone = m.group(1).strip()
            # email
            m = re.search(
                r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
                blk.get_text(" ", strip=True),
            )
            if m:
                email = m.group(0).strip()
    # fallback email scan
    if not email:
        m = re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text)
        if m:
            email = m.group(0)

    # Socials: look for anchors to ig/tiktok/twitter/onlyfans
    socials = []
    for a in soup.find_all("a", href=True):
        h = a["href"].strip()
        if any(
            s in h.lower()
            for s in [
                "instagram.com",
                "tiktok.com",
                "x.com",
                "twitter.com",
                "onlyfans.com",
                "linktr.ee",
                "snapchat.com",
            ]
        ):
            socials.append(h)

    # Notes: take the ABOUT ME block if present
    notes = None
    about_hdr = soup.find(string=re.compile(r"About Me", re.I))
    if about_hdr:
        blk = about_hdr.find_parent()
        if blk:
            notes = blk.get_text(" ", strip=True)
    if not notes:
        # short summary under gallery
        p = soup.find("p")
        if p:
            notes = p.get_text(" ", strip=True)

    info = extract_home_and_travel(soup)
    return {
        "home_location": info.get("home_location") or where,
        "travel_destination": info.get("travel_destination"),
        "travel_dates": info.get("travel_dates"),
        "phone": phone,
        "email": email,
        "socials": ";".join(sorted(set(socials))) if socials else None,
        "notes": notes,
    }


# -----------------------------
# TRYST HELPERS
# -----------------------------
def tryst_find_travel_profile_links(base_url: str, soup: BeautifulSoup):
    links = set()
    for card in soup.find_all(True, class_=re.compile(r"card|result", re.I)):
        txt = card.get_text(" ", strip=True).lower()
        # cards show plane icon and date like "Oct 9–13: Miami"
        if re.search(r"(✈|plane|travel|visiting|\b\w{3}\s?\d{1,2}[-–]\d{1,2})", txt):
            a = card.find("a", href=True)
            if a:
                href = a["href"]
                full = urljoin(base_url, href)
                if "/profile" in full:
                    links.add(full)
    # fallback generic collection
    if not links:
        for a in soup.find_all("a", href=True):
            full = urljoin(base_url, a["href"])
            if "tryst.link" in full and "/profile" in full:
                links.add(full)
    return list(links)


def tryst_parse_profile(soup: BeautifulSoup):
    info = extract_home_and_travel(soup)
    # home sometimes printed as city line near header
    if not info.get("home_location"):
        hdr = soup.find(
            ["h1", "h2"], string=re.compile(r"Porn Star|Escort|Model", re.I)
        )
        if hdr:
            line = hdr.find_next(string=True)
            if line:
                m = re.search(r"([A-Za-z\s]+,\s*[A-Z]{2},\s*US)", str(line))
                if m:
                    info["home_location"] = m.group(1)
    return {
        "home_location": info.get("home_location"),
        "travel_destination": info.get("travel_destination"),
        "travel_dates": info.get("travel_dates"),
        "phone": None,
        "email": None,
        "socials": None,
        "notes": None,
    }


def extract_home_and_travel(soup: BeautifulSoup):
    text = soup.get_text(separator="\n")
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    home = None
    travel = None
    travel_dates = None

    # Common label searches
    for i, line in enumerate(lines):
        low = line.lower()
        if "home" in low or "lives in" in low or "based in" in low or "from:" in low:
            # try to extract the location after these words
            m = re.search(
                r"(?:home|lives in|based in|from)[:\s\-]*([A-Za-z0-9\,\s\-]+)",
                line,
                flags=re.I,
            )
            if m:
                home = m.group(1).strip()
                # stop searching home here
        if re.search(
            r"(travell?ing to|travell?ing from|available in|coming to|arriv(?:ing|al)|dates?)",
            low,
        ):
            # try to capture the destination and optional date nearby (next few lines)
            # gather the next 2 lines as context
            ctx = " ".join(lines[max(0, i - 1) : i + 3])
            # destination extraction heuristic
            m_dest = re.search(
                r"(?:travell?ing to|coming to|available in|in)\s+([A-Za-z0-9\,\s\-]+)",
                ctx,
                flags=re.I,
            )
            if m_dest:
                travel = m_dest.group(1).strip()
            # look for date pattern
            m_date = date_regex.search(ctx)
            if m_date:
                travel_dates = m_date.group(0).strip()
            # if we found travel info, keep it
            if travel or travel_dates:
                break

    # More heuristics: explicit labels like "Available Dates"
    if not travel_dates:
        for line in lines:
            if re.search(r"(available|dates|booking)\s*[:\-]", line, flags=re.I):
                m_date = date_regex.search(line)
                if m_date:
                    travel_dates = m_date.group(0).strip()
                    break

    return {
        "home_location": home,
        "travel_destination": travel,
        "travel_dates": travel_dates,
    }


def find_profile_links_from_search_page(base_url, soup: BeautifulSoup):
    """
    Generic heuristic to find profile links on a search/listing page.
    We look for anchor tags with hrefs that look like profile pages (contain /files/ or /profile/ or /escort/ etc.)
    """
    links = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        parsed = urlparse(href)
        if parsed.scheme and parsed.netloc:
            full = href
        else:
            full = urljoin(base_url, href)
        low = full.lower()
        # heuristics for profile-like urls
        if any(
            token in low
            for token in [
                "/files/",
                "/profile",
                "/escort",
                "/models/",
                "/profiles/",
                "/user/",
                "/lady/",
                "/girls/",
                "/girls-",
            ]
        ):
            links.add(full)
        # allow site-specific patterns
        elif "eros.com" in full and "/files/" in full:
            # Prefer only traveling cards if possible
            # We will collect here but a site-specific filter may replace this at crawl time
            links.add(full)
        elif "tryst.link" in full and "/profile" in full:
            links.add(full)
        # porncompanions tends to have direct profile pages: detect '/companions' or '/profile'
        elif "porncompanions" in full and (
            "/escort" in full or "/profile" in full or "/girls" in full
        ):
            links.add(full)
    return list(links)


def get_pagination_next_url(base_url, soup: BeautifulSoup):
    # Look for 'next' rel link
    next_link = soup.find("a", string=re.compile(r"next", re.I))
    if next_link and next_link.get("href"):
        return urljoin(base_url, next_link["href"])
    # try rel next
    ln = soup.find("link", rel="next")
    if ln and ln.get("href"):
        return urljoin(base_url, ln["href"])
    # try common page param increment if 'page=' in URL
    if "page=" in base_url:
        parsed = urlparse(base_url)
        qs = parse_qs(parsed.query)
        if "page" in qs:
            try:
                current = int(qs["page"][0])
                qs["page"] = [str(current + 1)]
                new_q = urlencode({k: v[0] for k, v in qs.items()})
                new = parsed._replace(query=new_q).geturl()
                return new
            except:
                return None
    return None


def crawl_site(start_url, max_pages=MAX_PAGES_PER_SITE):
    found_profiles = []
    visited_pages = set()
    to_visit = [start_url]
    pages = 0

    while to_visit and pages < max_pages:
        url = to_visit.pop(0)
        if url in visited_pages:
            continue
        visited_pages.add(url)
        pages += 1

        r = request_get(url)
        if not r:
            continue
        soup = BeautifulSoup(r.text, "html.parser")

        # find profile links on this page
        if "eros.com" in url:
            profile_links = eros_find_travel_profile_links(
                url, soup
            ) or find_profile_links_from_search_page(url, soup)
        elif "tryst.link" in url:
            profile_links = tryst_find_travel_profile_links(
                url, soup
            ) or find_profile_links_from_search_page(url, soup)
        else:
            profile_links = find_profile_links_from_search_page(url, soup)
        for pl in profile_links:
            if pl in [p["profile_url"] for p in found_profiles]:
                continue
            # fetch profile
            time.sleep(REQUEST_DELAY)
            rp = request_get(pl)
            if not rp:
                continue
            sp = BeautifulSoup(rp.text, "html.parser")
            # For listing-derived links we still require travel indicator (some pages may be static)
            if not has_plane_indicator(sp) and (
                "eros.com" not in pl and "tryst.link" not in pl
            ):
                continue
            name = extract_name(sp, pl)
            enrich = {}
            if "eros.com" in pl:
                enrich = eros_parse_profile(sp)
            elif "tryst.link" in pl:
                enrich = tryst_parse_profile(sp)
            else:
                enrich = extract_home_and_travel(sp)
            record = {
                "stage_name": name,
                "home_location": enrich.get("home_location"),
                "travel_destination": enrich.get("travel_destination"),
                "travel_dates": enrich.get("travel_dates"),
                "profile_url": pl,
                "source": start_url,
                "phone": enrich.get("phone"),
                "email": enrich.get("email"),
                "socials": enrich.get("socials"),
                "notes": enrich.get("notes"),
            }
            found_profiles.append(record)

        # try to add next page(s)
        next_url = get_pagination_next_url(url, soup)
        if next_url and next_url not in visited_pages:
            to_visit.append(next_url)
        # small polite delay
        time.sleep(REQUEST_DELAY)

    return found_profiles


def crawl_explicit_url(url):
    """For single profile pages like the provided eros.com example, try to detect if it's a profile page and parse directly."""
    r = request_get(url)
    if not r:
        return []
    soup = BeautifulSoup(r.text, "html.parser")
    if has_plane_indicator(soup):
        enrich = {}
        if "eros.com" in url:
            enrich = eros_parse_profile(soup)
        else:
            enrich = extract_home_and_travel(soup)
        return [
            {
                "stage_name": extract_name(soup, url),
                "home_location": enrich.get("home_location"),
                "travel_destination": enrich.get("travel_destination"),
                "travel_dates": enrich.get("travel_dates"),
                "profile_url": url,
                "source": url,
                "phone": enrich.get("phone"),
                "email": enrich.get("email"),
                "socials": enrich.get("socials"),
                "notes": enrich.get("notes"),
            }
        ]
    return []


# -----------------------------
# CRAVE THE AUTO (events)
# -----------------------------
def crawl_crave_events(url: str):
    r = request_get(url)
    if not r:
        return []
    soup = BeautifulSoup(r.text, "html.parser")
    results = []
    for btn in soup.find_all(
        "a", string=re.compile(r"SEE FULL DETAILS|VIEW EVENT", re.I)
    ):
        container = btn
        for _ in range(4):
            if container and container.parent:
                container = container.parent
        block_text = container.get_text(" \n", strip=True)
        # Event name: usually in caps line; take the first line with many caps
        name = None
        for line in block_text.split("\n"):
            if re.search(r"[A-Z]{3,}", line) and len(line.split()) <= 12:
                name = line.strip()
                break
        # Dates: look for typical date line near the button
        dates = None
        m = date_regex.search(block_text)
        if m:
            dates = m.group(0)
        results.append(
            {
                "stage_name": name,
                "travel_dates": dates,
                "profile_url": urljoin(url, btn.get("href")),
                "source": url,
                "home_location": None,
                "travel_destination": None,
                "phone": None,
                "email": None,
                "socials": None,
                "notes": None,
            }
        )
    return results


def main():
    print("Loading celeb sheet (if present)...")
    celeb_map = load_celeb_sheet(CELEB_SHEET_PATH)
    print(
        f"Loaded {len(celeb_map)} mappings from {CELEB_SHEET_PATH}"
        if celeb_map
        else "No celeb sheet found or empty."
    )

    all_results = []

    # Crawl each base site. For some base sites that are explicit profile pages, parse directly.
    for base in BASE_SITES:
        print(f"\n[CRAWL] Starting: {base}")
        # If the URL looks like a listing/search page -> crawl
        if any(
            token in base
            for token in [
                "search?",
                "/search",
                "search",
                "/files/",
                "autograph-appearances",
                "/california/",
                "porncompanions.com",
            ]
        ):
            # Some sites may be single profile pages — still try generic crawl
            if "cravetheauto.com" in base:
                results = crawl_crave_events(base)
            else:
                results = crawl_site(base)
            print(f" -> Found {len(results)} airplane-tagged profiles on {base}")
            all_results.extend(results)
        else:
            # treat as explicit profile page
            r = crawl_explicit_url(base)
            if r:
                print(
                    f" -> Found {len(r)} airplane-tagged profiles on explicit URL {base}"
                )
                all_results.extend(r)

    # De-duplicate by profile_url
    unique = {}
    for rec in all_results:
        key = rec.get("profile_url")
        if not key:
            continue
        if key not in unique:
            unique[key] = rec
        else:
            # merge non-null fields
            for k, v in rec.items():
                if not unique[key].get(k) and v:
                    unique[key][k] = v

    results = list(unique.values())

    # Cross-check celeb sheet
    for r in results:
        stage = (r.get("stage_name") or "").strip().lower()
        r["real_name"] = celeb_map.get(stage) if stage else None

    # Save to CSV
    if results:
        df = pd.DataFrame(results)
        df.to_csv(OUT_CSV, index=False)
        print(f"\nSaved {len(results)} results to {OUT_CSV}")
    else:
        print("\nNo results found.")

    # Print a small sample (JSON)
    sample = results[:5]
    print("\nSample output (first 5 records):")
    print(json.dumps(sample, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
