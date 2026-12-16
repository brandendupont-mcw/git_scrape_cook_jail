"""Collect Cook County Sheriff's daily population reports without Camelot.

Run from the repository root. By default, update missing dates in the last
30 days (including today, Chicago time). Chart publication is opt-in.
"""
import argparse
import csv
import io
import os
import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import pdfplumber

ROOT = Path(__file__).resolve().parent
DATA_FILE = "cook-jail-data.csv"
FAILURE_FILE = "scrape_failures.csv"
FIELDS = ["Date", "Jail Population", "Community Corrections", "Total Male And Female"]
FAILURE_FIELDS = ["Date", "failed_url", "reason", "attempted_at"]
BASELINE = "2023-09-17"
BASE_URL = "https://www.cookcountysheriffil.gov/wp-content/uploads"
CUSTODY = re.compile(r"^\s*Under\s+the\s+Custody\s+of\s+the\s+Sheriff\s*$", re.I | re.M)
BEHIND_WALLS = re.compile(r"^\s*Jail\s+Population\s*[-–—]\s*Behind\s+the\s+Walls\s*$", re.I | re.M)
REPORT_DATE = re.compile(r"^\s*([0-9]{1,2}/[0-9]{1,2}/[0-9]{4})\s*$", re.M)
NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"


def chicago_today():
    return datetime.now(ZoneInfo("America/Chicago")).date()


def pdf_url(day, folder=None):
    folder = folder or day
    return f"{BASE_URL}/{folder:%Y/%m}/CCSO_BIU_CommunicationsCCDOC_v1_{day:%Y_%m_%d}.pdf"


def candidate_urls(day):
    """Reports near month-end may be uploaded into the following month's folder."""
    urls = [pdf_url(day)]
    next_month = day + timedelta(days=3)
    if next_month.month != day.month:
        urls.append(pdf_url(day, folder=next_month))
    return urls


def parse_summary(text, expected_date):
    """Extract and validate only the three counts in the page-one summary."""
    marker = CUSTODY.search(text)
    if not marker:
        raise ValueError("Custody summary heading not found")
    date_match = REPORT_DATE.search(text[:marker.start()])
    if not date_match:
        raise ValueError("Report date not found above custody summary")
    report_date = datetime.strptime(date_match.group(1), "%m/%d/%Y").date()
    if report_date != expected_date:
        raise ValueError(f"Report date {report_date} does not match requested date {expected_date}")
    after = text[marker.end():]
    boundary = BEHIND_WALLS.search(after)
    if not boundary:
        raise ValueError("End of custody summary not found")
    summary = after[:boundary.start()]
    result = {"Date": report_date.isoformat()}
    for label in FIELDS[1:]:
        # Accept the value either on the same line or the following line.
        pattern = rf"^[ \t]*{re.escape(label)}[ \t]*(?:\n[ \t]*)?({NUMBER})[ \t]*$"
        matches = re.findall(pattern, summary, re.I | re.M)
        if len(matches) != 1:
            raise ValueError(f"Expected exactly one count for {label}; found {len(matches)}")
        result[label] = int(matches[0].replace(",", ""))
    if result["Jail Population"] + result["Community Corrections"] != result["Total Male And Female"]:
        raise ValueError("Jail + community corrections does not equal reported total")
    return result


def parse_pdf(content, expected_date):
    if not content.startswith(b"%PDF-"):
        raise ValueError("Response is not a PDF")
    with pdfplumber.open(io.BytesIO(content)) as document:
        if not document.pages:
            raise ValueError("PDF contains no pages")
        text = document.pages[0].extract_text() or ""
    return parse_summary(text, expected_date)


def fetch_url(url):
    """Fetch one URL with a timeout and a retry for transient errors."""
    for attempt in range(2):
        try:
            request = Request(url, headers={"User-Agent": "CCJ-jail-population-data/2.0"})
            with urlopen(request, timeout=20) as response:
                return response.read()
        except HTTPError as exc:
            if exc.code not in (408, 429, 500, 502, 503, 504) or attempt == 1:
                raise
        except (URLError, TimeoutError):
            if attempt == 1:
                raise
        time.sleep(2)


def download_pdf(day):
    """Try the date's month first; on 404 try next month's upload folder."""
    urls = candidate_urls(day)
    for index, url in enumerate(urls):
        try:
            data = fetch_url(url)
            if index:
                print(f"Using alternate upload URL for {day}: {url}", flush=True)
            return data
        except HTTPError as exc:
            if exc.code != 404:
                raise
            if index == len(urls) - 1:
                raise ValueError("HTTP 404 at " + "; ".join(urls)) from exc


def scrape_one(day):
    try:
        return day, parse_pdf(download_pdf(day), day), None
    except Exception as exc:
        return day, None, f"{type(exc).__name__}: {exc}"


def read_history(path):
    """Preserve existing CSV field values; reject unexpected schema/duplicate dates."""
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None or set(reader.fieldnames) != set(FIELDS):
            raise ValueError(f"Expected CSV columns: {FIELDS}; found {reader.fieldnames}")
        history = {}
        for row in reader:
            if None in row or any(row[field] is None for field in FIELDS):
                raise ValueError("Malformed historical CSV row")
            key = date.fromisoformat(row["Date"])
            if key in history:
                raise ValueError(f"Duplicate date in existing CSV: {key}")
            history[key] = row
    return reader.fieldnames, history


def atomic_csv(path, fields, rows):
    """Write to a temporary file, then replace the target only after success."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                         dir=path.parent, delete=False) as handle:
            temp = Path(handle.name)
            writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
        os.replace(temp, path)
    finally:
        if temp and temp.exists():
            temp.unlink()


def save_failures(path, failures):
    # Do not touch the legacy failed_url.csv: it contains concatenated URLs.
    if not failures:
        return
    existing = []
    if path.exists():
        with path.open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames != FAILURE_FIELDS:
                raise ValueError(f"Unexpected failure log columns in {path}")
            existing = list(reader)
    atomic_csv(path, FAILURE_FIELDS, existing + failures)


def date_range(start, end):
    if start > end:
        raise ValueError("Start date must be on or before the end date")
    return [start + timedelta(days=n) for n in range((end - start).days + 1)]


def update_data(data_dir, start, end, dry_run=False, workers=1):
    path = data_dir / DATA_FILE
    fields, history = read_history(path)
    requested = date_range(start, end)
    missing = [day for day in requested if day not in history]
    print(f"Existing records: {len(history)}; range {start} to {end}; missing: {len(missing)}", flush=True)
    successes, failures = [], []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for day, row, error in pool.map(scrape_one, missing):
            if row is not None:
                print(f"OK {day}: jail={row['Jail Population']}; community={row['Community Corrections']}; total={row['Total Male And Female']}", flush=True)
                successes.append(row)
            else:
                print(f"FAILED {day}: {error}", flush=True)
                failures.append({"Date": day.isoformat(), "failed_url": pdf_url(day),
                                 "reason": error, "attempted_at": datetime.now(ZoneInfo("America/Chicago")).isoformat()})
    if not dry_run:
        for row in successes:
            key = date.fromisoformat(row["Date"])
            history[key] = row
        if successes:
            atomic_csv(path, fields, (history[day] for day in sorted(history)))
        save_failures(data_dir / FAILURE_FILE, failures)
    print(f"{'DRY RUN (no files written): would add' if dry_run else 'Added'} {len(successes)}; failed {len(failures)}; already present {len(requested) - len(missing)}.", flush=True)
    return successes, failures


def ordinal(day):
    suffix = "th" if 11 <= day % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix}"


def chart_descriptions(data_dir):
    """Keep the existing chart IDs and PFA comparison date."""
    _, history = read_history(data_dir / DATA_FILE)
    if not history:
        raise ValueError("No historical records")
    baseline = history[date.fromisoformat(BASELINE)]
    latest_date = max(history)
    latest = history[latest_date]
    highlight = '<b style="background-color: rgb(255, 191, 0); padding-left: 3px; padding-right: 3px">'
    descriptions = {}
    for chart, field, name in [
        ("JoeoH", "Jail Population", "jail"),
        ("GlakD", "Community Corrections", "community corrections"),
    ]:
        old, new = float(baseline[field]), float(latest[field])
        delta = new - old
        if old == 0:
            comparison = f"changed by {delta:+,.0f} people"
        elif delta == 0:
            comparison = "unchanged"
        else:
            direction = "down" if delta < 0 else "up"
            comparison = f"{direction} {highlight}{abs(delta / old * 100):.1f}%</b> ({highlight}{abs(delta):,.0f}</b> {'fewer' if delta < 0 else 'more'} people)"
        descriptions[chart] = (
            f"<br>On {latest_date:%B} {ordinal(latest_date.day)}, {latest_date.year}, "
            f"the Cook County {name} population was {comparison} compared with September 17, "
            "2023, the day before the implementation of the PFA."
        )
    return descriptions


def publish_charts(data_dir):
    # Imported only for explicit publication, so local scraper tests need no API key.
    from datawrapper import Datawrapper

    token = os.environ.get("DATAWRAPPER_API")
    if not token:
        raise RuntimeError("DATAWRAPPER_API is not set; charts were not published")
    dw = Datawrapper(access_token=token)
    for chart, description in chart_descriptions(data_dir).items():
        dw.update_description(chart_id=chart, intro=description)
        time.sleep(2)
        dw.publish_chart(chart_id=chart)
        print(f"Published chart {chart}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data",
                        help="Directory containing the historical CSV (default: repository data/)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--date", type=date.fromisoformat, help="One report date (YYYY-MM-DD)")
    group.add_argument("--start-date", type=date.fromisoformat, help="First date of a backfill")
    group.add_argument("--publish-only", action="store_true", help="Publish chart descriptions without scraping")
    parser.add_argument("--end-date", type=date.fromisoformat, help="Last backfill date, inclusive (default: today)")
    parser.add_argument("--pdf", type=Path, help="Local PDF to validate; requires --date and never writes files")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and validate without changing any files")
    parser.add_argument("--workers", type=int, choices=range(1, 5), default=1, help="Concurrent downloads (1–4; default 1)")
    args = parser.parse_args()

    if args.end_date and not args.start_date:
        parser.error("--end-date requires --start-date")
    if args.pdf:
        if not args.date:
            parser.error("--pdf requires --date")
        row = parse_pdf(args.pdf.read_bytes(), args.date)
        print("Local PDF validated; no CSV or charts changed.")
        print(",".join(FIELDS))
        print(",".join(str(row[field]) for field in FIELDS))
        return 0
    if args.publish_only:
        if args.dry_run:
            for chart, description in chart_descriptions(args.data_dir).items():
                print(f"{chart}: {description}")
            return 0
        publish_charts(args.data_dir)
        return 0

    today = chicago_today()
    if args.date:
        start = end = args.date
    elif args.start_date:
        start, end = args.start_date, args.end_date or today
    else:
        start, end = today - timedelta(days=29), today
    successes, failures = update_data(args.data_dir, start, end, args.dry_run, args.workers)
    # Missing/invalid public reports are logged, not imputed. A targeted date or
    # explicit backfill with any failures returns nonzero for easy review.
    # A 404 is a normal missing/not-yet-posted report in the daily workflow.
    # Other errors (network/changed PDF/validation) flag the workflow for review.
    hard_failures = [failure for failure in failures if not failure["reason"].startswith("ValueError: HTTP 404 at ")]
    return 1 if hard_failures or (failures and (args.date or args.start_date)) else 0


if __name__ == "__main__":
    raise SystemExit(main())
