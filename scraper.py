import csv
import json
import os
import random
import re
from datetime import date, datetime, timedelta
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse

import gspread
from google.oauth2.service_account import Credentials
from seleniumbase import SB

# ------------------------- CONFIG -------------------------
DESTINATION = "Bethlehem West Bank, Palestinian Territory"
MONTHS_TO_SCRAPE = 12
NIGHTS = 1  # checkout = check-in + 1 day

# label -> weekday number (Monday=0 ... Sunday=6)
READINGS = {
    "sunday_workweek_start": 6,
    "wednesday_midweek": 2,
    "friday_weekend": 4,
    "saturday_weekend": 5,
}
WHICH_OCCURRENCE = 2

OUTPUT_CSV = "folder/booking_result.csv"
CSV_FIELDS = [
    "scraped_at", "reading_type", "check_in", "check_out", "lead_days",
    "property_name", "price_raw", "price_value", "review_score",
]

# Google Sheets Config
SPREADSHEET_ID = os.environ.get("SPREADSHEET_ID", "YOUR_SPREADSHEET_ID")
WORKSHEET_NAME = "Sheet1"  # Change if your tab has a different name
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
# ----------------------------------------------------------


def get_worksheet():
    """Authenticate with Google Sheets using env var JSON or local file."""
    creds_json = os.environ.get("GOOGLE_CREDENTIALS")
    if creds_json:
        creds_info = json.loads(creds_json)
        creds = Credentials.from_service_account_info(creds_info, scopes=SCOPES)
    else:
        # Local fallback for testing on your machine
        creds = Credentials.from_service_account_file("service_account.json", scopes=SCOPES)

    client = gspread.authorize(creds)
    sheet = client.open_by_key(SPREADSHEET_ID).worksheet(WORKSHEET_NAME)

    # Add header row if the sheet is completely empty
    if not sheet.get_all_values():
        sheet.append_row(CSV_FIELDS)
    return sheet


def append_to_sheet(worksheet, rows):
    """Batch-append rows to Google Sheets."""
    if not rows:
        return
    values = [[row[field] for field in CSV_FIELDS] for row in rows]
    worksheet.append_rows(values, value_input_option="USER_ENTERED")


def append_to_csv(rows):
    """Optional local CSV backup."""
    file_exists = os.path.exists(OUTPUT_CSV)
    os.makedirs(os.path.dirname(OUTPUT_CSV) or ".", exist_ok=True)
    with open(OUTPUT_CSV, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        if not file_exists:
            writer.writeheader()
        writer.writerows(rows)


def js_click(sb, selector):
    sb.cdp.evaluate(
        f"""
        (() => {{
            const el = document.querySelector({selector!r});
            if (el) {{ el.click(); return true; }}
            return false;
        }})()
        """
    )


def dismiss_popups(sb):
    for sel in (
        'button[aria-label="Dismiss sign-in info."]',
        "#onetrust-accept-btn-handler",
    ):
        try:
            if sb.cdp.is_element_visible(sel):
                sb.cdp.click(sel)
                sb.cdp.sleep(1)
        except Exception:
            pass


def add_months(first_of_month, n):
    total = first_of_month.year * 12 + (first_of_month.month - 1) + n
    return date(total // 12, total % 12 + 1, 1)


def nth_weekday(first_of_month, weekday, n):
    offset = (weekday - first_of_month.weekday()) % 7
    return first_of_month + timedelta(days=offset + 7 * (n - 1))


def build_schedule():
    today = date.today()
    start = add_months(date(today.year, today.month, 1), 1)
    schedule = []
    for m in range(MONTHS_TO_SCRAPE):
        month_start = add_months(start, m)
        for label, weekday in READINGS.items():
            schedule.append((label, nth_weekday(month_start, weekday, WHICH_OCCURRENCE)))
    return sorted(schedule, key=lambda x: x[1])


def build_url(base_url, check_in, check_out):
    parts = urlparse(base_url)
    params = parse_qs(parts.query)
    params["checkin"] = [check_in.isoformat()]
    params["checkout"] = [check_out.isoformat()]
    return urlunparse(parts._replace(query=urlencode(params, doseq=True)))


def parse_price(raw):
    cleaned = re.sub(r"[^\d.]", "", raw.replace(",", ""))
    try:
        return float(cleaned) if cleaned else None
    except ValueError:
        return None


def initial_search(sb, check_in, check_out):
    sb.activate_cdp_mode("https://www.booking.com/")
    sb.cdp.sleep(3)
    dismiss_popups(sb)

    dest_sel = 'input[name="ss"]'
    sb.cdp.wait_for_element_visible(dest_sel, timeout=15)
    sb.cdp.click(dest_sel)
    sb.cdp.type(dest_sel, DESTINATION)
    sb.cdp.sleep(2)

    first_suggestion = 'li[id^="autocomplete-result"]'
    if sb.cdp.is_element_visible(first_suggestion):
        sb.cdp.click(first_suggestion)
        sb.cdp.sleep(1)

    in_sel = f'span[data-date="{check_in.isoformat()}"]'
    out_sel = f'span[data-date="{check_out.isoformat()}"]'

    if not sb.cdp.is_element_visible(in_sel):
        js_click(sb, '[data-testid="date-display-field-start"]')
        sb.cdp.sleep(1)

    sb.cdp.wait_for_element_visible(in_sel, timeout=15)
    js_click(sb, in_sel)
    sb.cdp.sleep(1)
    js_click(sb, out_sel)
    sb.cdp.sleep(1)

    sb.cdp.click('button[type="submit"]')
    sb.cdp.sleep(6)
    dismiss_popups(sb)
    sb.cdp.wait_for_element_visible('div[data-testid="property-card"]', timeout=20)
    return sb.cdp.get_current_url()


def scrape_current_page(sb, reading_type, check_in, check_out):
    rows = []
    scraped_at = datetime.now().isoformat(timespec="seconds")
    lead_days = (check_in - date.today()).days

    cards = sb.cdp.find_elements('div[data-testid="property-card"]')
    for card in cards:
        try:
            title = card.query_selector('div[data-testid="title"]')
            price = card.query_selector('span[data-testid="price-and-discounted-price"]')
            review = card.query_selector('div[data-testid="review-score"]')

            price_raw = price.text.strip() if price else ""
            rows.append({
                "scraped_at": scraped_at,
                "reading_type": reading_type,
                "check_in": check_in.isoformat(),
                "check_out": check_out.isoformat(),
                "lead_days": lead_days,
                "property_name": title.text.strip() if title else "",
                "price_raw": price_raw,
                "price_value": parse_price(price_raw),
                "review_score": review.text.strip().replace("\n", " ") if review else "",
            })
        except Exception as e:
            print("   card parse error:", e)
    return rows


def main():
    worksheet = get_worksheet()
    schedule = build_schedule()
    print(f"{len(schedule)} readings planned ({schedule[0][1]} -> {schedule[-1][1]})\n")

    # xvfb=True enables a virtual display on Linux (GitHub Actions) so uc=True works reliably
    is_linux = os.name == "posix" and os.environ.get("GITHUB_ACTIONS") == "true"
    with SB(uc=True, test=True, locale="en", ad_block=True, xvfb=is_linux) as sb:
        first_label, first_in = schedule[0]
        base_url = initial_search(sb, first_in, first_in + timedelta(days=NIGHTS))
        print("Base URL captured.\n")

        for i, (label, check_in) in enumerate(schedule, start=1):
            check_out = check_in + timedelta(days=NIGHTS)
            print(f"[{i}/{len(schedule)}] {label} | {check_in} -> {check_out}")

            try:
                sb.cdp.open(build_url(base_url, check_in, check_out))
                sb.cdp.sleep(4)
                dismiss_popups(sb)
                sb.cdp.wait_for_element_visible('div[data-testid="property-card"]', timeout=25)

                rows = scrape_current_page(sb, label, check_in, check_out)
                append_to_sheet(worksheet, rows)
                append_to_csv(rows)
                print(f"   saved {len(rows)} properties")

            except Exception as e:
                print(f"   FAILED for {check_in}: {e}")

            sb.cdp.sleep(random.uniform(4, 8))

    print("\nDone. Data saved to Google Sheets.")


if __name__ == "__main__":
    main()
