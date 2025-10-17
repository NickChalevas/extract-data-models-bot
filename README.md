## Profile & Events Scraper

This project scrapes traveling escort profiles from Eros and Tryst, plus autograph events from CraveTheAuto, and writes results to `results.csv`.

### What it extracts
- **stage_name**
- **home_location** (or city on page)
- **travel_destination** and **travel_dates** (when detectable)
- **profile_url** and **source**
- For Eros, also: **phone**, **email**, **socials** (semicolon-separated), **notes** (About Me)
- From `celeb_sheet.csv` (optional): **real_name** lookup by stage_name (case-insensitive)

### Requirements
- Python 3.10+
- Windows/macOS/Linux

### Install
```bash
# from the project directory
python -m venv venv
venv\Scripts\activate  # on Windows
# source venv/bin/activate  # on macOS/Linux

# install deps (file name is intentionally spelled as in the repo)
pip install -r requiremenets.txt
```

### Configure (optional)
Open `main.py` and adjust the constants near the top:
- `BASE_SITES`: start URLs to crawl (Tryst search, Eros listings or profiles, CraveTheAuto events page)
- `REQUEST_DELAY`: polite delay (seconds) between requests
- `MAX_PAGES_PER_SITE`: how deep to paginate per site

You can also populate `celeb_sheet.csv` with two columns:
```csv
stage_name,real_name
Stormy Daniels,Stephanie Clifford
```

### Run
```bash
python main.py
```
Outputs:
- `results.csv` — aggregated and de-duplicated results
- Console sample of the first few records

### Performance note
```md
Why it’s slow:
It crawls up to MAX_PAGES_PER_SITE=50 per site, 0.8s delay between every page/profile, plus network time.
Each profile is fetched separately; only a few qualify (airplane), so many requests are “wasted.”

Rough ETA:
If a listing has ~20 cards per page and 50 pages: >1,000 requests.
At ~1–2s per request (0.8s delay + network), that can be 15–30 minutes per site.

Speed it up now:
In main.py at the top, set:
REQUEST_DELAY = 0.2
MAX_PAGES_PER_SITE = 5–10
Temporarily keep only one URL in BASE_SITES (start with Tryst or a specific Eros city).
Use a more targeted listing URL to reduce pages.
If you want, I can flip those constants for a quick run and re-start to confirm results appear in results.csv faster.
```

### Notes
- Scraper uses heuristics; site HTML can change. For production, add site-specific selectors as needed.
- Respect each site’s terms of service and robots.txt before running.
