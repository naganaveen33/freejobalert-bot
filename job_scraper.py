import io
import json
import os
import re
import time
from datetime import datetime, timezone, timedelta
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader

# ==========================================
# 1. CREDENTIALS FROM GITHUB SECRETS
# ==========================================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

SEEN_FILE = "seen_jobs.json"
OUTPUT_IMAGE = "jobs_table.png"
IST = timezone(timedelta(hours=5, minutes=30))

# ==========================================
# 2. SCRAPER & FILTER CONFIGURATION
# ==========================================
BASE_URL = "https://www.freejobalert.com/latest-notifications/"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/126.0.0.0 Safari/537.36"
    )
}

# Broad pre-filter on main table before opening detail page & official PDF
PREFILTER_KEYWORDS = [
    "any degree",
    "any graduate",
    "graduate",
    "b.tech",
    "b.e",
    "m.tech",
    "m.e",
    "engineering",
    "electronics",
    "communication",
    "notification",
    "various",
]

ANY_DEGREE_PATTERN = re.compile(
    r"\b(any\s+degree|any\s+graduate|graduation\s+in\s+any\s+discipline|"
    r"bachelor['’]?s\s+degree\s+in\s+any\s+discipline|degree\s+from\s+a\s+recognized\s+university)\b",
    re.IGNORECASE,
)

ENG_DEGREE_PATTERN = re.compile(
    r"\b(b\.?\s*e\.?|b\.?\s*tech|m\.?\s*e\.?|m\.?\s*tech|bachelor\s+of\s+(?:engineering|technology)|"
    r"master\s+of\s+(?:engineering|technology))\b",
    re.IGNORECASE,
)

ECE_BRANCH_PATTERN = re.compile(
    r"\b(electronics\s*(?:&|and)\s*communication|electronics\s*(?:&|and)\s*telecommunication|"
    r"electronics|communication|ece|etc|e&tc)\b",
    re.IGNORECASE,
)


def load_seen_urls() -> set[str]:
    if not os.path.exists(SEEN_FILE):
        return set()
    try:
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return set(data) if isinstance(data, list) else set()
    except (json.JSONDecodeError, OSError):
        return set()


def save_seen_urls(seen_urls: set[str]):
    trimmed = list(seen_urls)[-1500:]
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(trimmed, f, indent=2)


def fetch_soup(url: str) -> BeautifulSoup | None:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=25)
        resp.raise_for_status()
        return BeautifulSoup(resp.text, "html.parser")
    except requests.RequestException as e:
        print(f"[ERROR] Failed to fetch {url}: {e}")
        return None


def find_official_notification_pdf(detail_soup: BeautifulSoup, page_url: str) -> str | None:
    """Finds the Official Notification PDF link inside the FreeJobAlert post."""
    candidates = []
    for a in detail_soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"].strip())
        anchor_text = a.get_text(" ", strip=True).lower()
        row_text = a.parent.get_text(" ", strip=True).lower() if a.parent else ""

        if href.lower().endswith(".pdf"):
            score = 0
            if any(k in anchor_text or k in row_text for k in ["notification", "official", "advt", "advertisement", "detailed"]):
                score += 10
            if "freejobalert" not in href.lower():
                score += 5
            candidates.append((score, href))
        elif any(k in anchor_text or k in row_text for k in ["official notification", "detailed notification", "notification pdf"]):
            candidates.append((3, href))

    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def extract_official_pdf_text(pdf_url: str) -> str:
    """Downloads and extracts text from the first 6 pages of the official notification PDF."""
    if not pdf_url:
        return ""
    try:
        resp = requests.get(pdf_url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "").lower()
        if "pdf" not in content_type and not pdf_url.lower().endswith(".pdf"):
            return ""

        reader = PdfReader(io.BytesIO(resp.content))
        pages_text = []
        for page in reader.pages[:6]:
            txt = page.extract_text() or ""
            if txt.strip():
                pages_text.append(txt)
        return "\n".join(pages_text)
    except Exception as e:
        print(f"[WARN] Could not parse official PDF {pdf_url}: {e}")
        return ""


def check_qualification(table_qual: str, combined_text: str) -> tuple[bool, str]:
    """
    Matches:
    - B.Tech / B.E / M.Tech / M.E in Electronics / Communication / ECE
    - OR Any Degree / Any Graduate
    Returns (is_match, clean_essential_qualification_summary).
    """
    full_blob = f"{table_qual}\n{combined_text}"

    # Check Engineering + ECE/Electronics/Communication first for specific label
    has_eng = bool(ENG_DEGREE_PATTERN.search(full_blob))
    has_ece = bool(ECE_BRANCH_PATTERN.search(full_blob))

    if has_eng and has_ece:
        # Extract exact line mentioning B.E/B.Tech/M.E/M.Tech + Electronics/Comm
        for line in combined_text.splitlines():
            clean_line = re.sub(r"\s+", " ", line).strip()
            if ENG_DEGREE_PATTERN.search(clean_line) and ECE_BRANCH_PATTERN.search(clean_line):
                if 12 <= len(clean_line) <= 160:
                    return True, clean_line
        return True, "B.E/B.Tech / M.E/M.Tech (Electronics / Communication / ECE)"

    # Check Any Degree / Any Graduate
    if ANY_DEGREE_PATTERN.search(full_blob) or re.fullmatch(r"\s*(?:any\s+)?graduate\s*", table_qual, re.IGNORECASE):
        for line in combined_text.splitlines():
            clean_line = re.sub(r"\s+", " ", line).strip()
            if ANY_DEGREE_PATTERN.search(clean_line) and 10 <= len(clean_line) <= 150:
                return True, clean_line
        return True, "Any Degree / Graduate"

    return False, ""


def check_age_at_least_34(combined_text: str) -> bool:
    """
    Requires upper/maximum age limit to be AT LEAST 34 years (>= 34).
    """
    patterns = [
        r"(?:maximum|upper|max)\s*age(?:\s*limit)?\s*[:\-–]?\s*(\d{2})\s*(?:years|yrs)?",
        r"not\s*(?:exceeding|more\s*than|above)\s*(\d{2})\s*(?:years|yrs)",
        r"\b\d{2}\s*(?:to|\-|–)\s*(\d{2})\s*(?:years|yrs)",
        r"age\s*limit\s*[:\-–]?\s*(?:up\s*to\s*)?(\d{2})\s*(?:years|yrs)",
        r"up\s*to\s*(\d{2})\s*(?:years|yrs)\s*(?:of\s*age)?",
    ]

    found_upper_ages = []
    for pat in patterns:
        for match in re.finditer(pat, combined_text, re.IGNORECASE):
            val = int(match.group(1))
            if 21 <= val <= 65:
                found_upper_ages.append(val)

    if not found_upper_ages:
        return False

    return max(found_upper_ages) >= 34


def extract_field_details(combined_text: str) -> tuple[str, str, str]:
    """
    Extracts:
    1. Essential Certifications / Experience
    2. Desirable Certifications / Qualifications
    3. Place of Posting
    """
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in combined_text.splitlines() if ln.strip()]

    # 1. Essential Certifications / Experience
    essential_items = []
    ess_pattern = re.compile(
        r"(\d+\s*(?:\+|to|\-|–)?\s*\d*\s*(?:years?|yrs?)\s*(?:of\s*)?(?:post[\s\-]?qualification\s*)?(?:relevant\s*)?(?:work\s*)?experience|"
        r"(?:essential|mandatory|minimum)\s*(?:experience|certification)s?\s*[:\-–]?\s*[^.;\n]{3,90}|"
        r"experience\s*[:\-–]\s*[^.;\n]{3,90}|"
        r"valid\s+(?:gate|net|nielit|ccc|ccna)\b[^.;\n]{0,60})",
        re.IGNORECASE,
    )
    for ln in lines:
        if len(ln) > 220:
            continue
        m = ess_pattern.search(ln)
        if m:
            snippet = m.group(0).strip(" .:-–")
            if snippet.lower() not in [x.lower() for x in essential_items]:
                essential_items.append(snippet)
        if len(essential_items) >= 2:
            break
    essential_str = "; ".join(essential_items)[:130] if essential_items else "Nil / Freshers Eligible"

    # 2. Desirable Certifications / Qualifications
    desirable_items = []
    des_pattern = re.compile(
        r"(?:desirable|desired|preferred)\s*(?:qualification|certification|experience|skills?)s?\s*[:\-–]?\s*([^;\n]{4,110})",
        re.IGNORECASE,
    )
    for ln in lines:
        if len(ln) > 240:
            continue
        m = des_pattern.search(ln)
        if m:
            snippet = m.group(1).strip(" .:-–")
            if snippet and snippet.lower() not in [x.lower() for x in desirable_items]:
                desirable_items.append(snippet)
        if len(desirable_items) >= 2:
            break
    desirable_str = "; ".join(desirable_items)[:130] if desirable_items else "None Specified"

    # 3. Place of Posting
    posting_str = "Across India / Check Notification"
    post_pattern = re.compile(
        r"(?:place\s*of\s*posting|job\s*location|work\s*location|posting\s*location|location)\s*[:\-–]\s*([^.;\n]{2,75})",
        re.IGNORECASE,
    )
    for ln in lines:
        if len(ln) > 180:
            continue
        m = post_pattern.search(ln)
        if m:
            candidate = m.group(1).strip(" .:-–")
            if len(candidate) >= 2:
                posting_str = candidate[:80]
                break

    return essential_str, desirable_str, posting_str


def load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    font_paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for path in font_paths:
        if os.path.exists(path):
            return ImageFont.truetype(path, size=size)
    return ImageFont.load_default()


def wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int) -> list[str]:
    words = text.split()
    if not words:
        return ["-"]
    lines = []
    current = words[0]
    for word in words[1:]:
        test_line = f"{current} {word}"
        bbox = draw.textbbox((0, 0), test_line, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            current = test_line
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def render_jobs_table_image(jobs: list[dict], output_path: str):
    """Generates a single clean PNG image containing ONLY the requested 8-column table."""
    headers = [
        "S.No.",
        "Job Name",
        "Department",
        "Last Date to Apply",
        "Essential Qualification",
        "Essential Certifications/Experience",
        "Desirable Certifications/Qualifications",
        "Place of Posting",
    ]
    col_widths = [70, 230, 220, 155, 260, 260, 250, 185]
    total_width = sum(col_widths)

    header_font = load_font(17, bold=True)
    cell_font = load_font(15, bold=False)
    sno_font = load_font(15, bold=True)

    pad_x = 12
    pad_y = 12
    line_spacing = 5

    dummy_img = Image.new("RGB", (total_width, 200), "white")
    dummy_draw = ImageDraw.Draw(dummy_img)

    # Calculate header height
    wrapped_headers = [
        wrap_text(dummy_draw, h, header_font, w - 2 * pad_x)
        for h, w in zip(headers, col_widths)
    ]
    max_header_lines = max(len(lines) for lines in wrapped_headers)
    header_height = max_header_lines * 22 + 2 * pad_y

    # Calculate row heights
    rows_wrapped = []
    row_heights = []
    for idx, job in enumerate(jobs, 1):
        row_values = [
            str(idx),
            job["Job Name"],
            job["Department"],
            job["Last Date to Apply"],
            job["Essential Qualification"],
            job["Essential Certifications/Experience"],
            job["Desirable Certifications/Qualifications"],
            job["Place of Posting"],
        ]
        wrapped_cells = [
            wrap_text(dummy_draw, val, cell_font, w - 2 * pad_x)
            for val, w in zip(row_values, col_widths)
        ]
        rows_wrapped.append(wrapped_cells)
        max_lines = max(len(lines) for lines in wrapped_cells)
        row_heights.append(max_lines * (19 + line_spacing) + 2 * pad_y)

    total_height = header_height + sum(row_heights) + 2

    img = Image.new("RGB", (total_width, total_height), "#FFFFFF")
    draw = ImageDraw.Draw(img)

    # Draw Header Row
    header_bg = "#1B365D"
    border_color = "#CBD5E1"
    x = 0
    for col_idx, (w, lines) in enumerate(zip(col_widths, wrapped_headers)):
        draw.rectangle([x, 0, x + w, header_height], fill=header_bg, outline="#0F2342", width=1)
        y_text = pad_y
        for line in lines:
            draw.text((x + pad_x, y_text), line, fill="#FFFFFF", font=header_font)
            y_text += 22
        x += w

    # Draw Data Rows
    y = header_height
    for r_idx, (wrapped_cells, r_height) in enumerate(zip(rows_wrapped, row_heights)):
        bg_color = "#FFFFFF" if r_idx % 2 == 0 else "#F8FAFC"
        x = 0
        for c_idx, (w, lines) in enumerate(zip(col_widths, wrapped_cells)):
            draw.rectangle([x, y, x + w, y + r_height], fill=bg_color, outline=border_color, width=1)
            y_text = y + pad_y
            font_to_use = sno_font if c_idx == 0 else cell_font
            for line in lines:
                draw.text((x + pad_x, y_text), line, fill="#0F172A", font=font_to_use)
                y_text += 19 + line_spacing
            x += w
        y += r_height

    img.save(output_path, format="PNG")
    print(f"[OK] Saved table image to {output_path} ({total_width}x{total_height})")


def send_telegram_photo_only(image_path: str):
    """Sends ONLY the single table image to Telegram without any text message."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[SKIP] Telegram secrets missing.")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    with open(image_path, "rb") as img_file:
        resp = requests.post(
            url,
            data={"chat_id": TELEGRAM_CHAT_ID},
            files={"photo": img_file},
            timeout=30,
        )

    if resp.ok:
        print("[OK] Single table image sent to Telegram.")
    else:
        print(f"[ERROR] Telegram sendPhoto failed: {resp.text}")


def scrape_jobs():
    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    print(f"[{now_ist}] Checking FreeJobAlert...")

    seen_urls = load_seen_urls()
    soup = fetch_soup(BASE_URL)
    if not soup:
        return

    matched_jobs = []
    processed_this_run = set()

    for table in soup.find_all("table"):
        for row in table.find_all("tr"):
            cols = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
            if len(cols) < 6:
                continue

            if "post date" in cols[0].lower() or "recruitment board" in cols[1].lower():
                continue

            post_date, department, post_name, table_qual, advt_no, last_date = cols[:6]

            link_tag = row.find("a", href=True)
            detail_url = urljoin(BASE_URL, link_tag["href"]) if link_tag else ""
            if not detail_url or detail_url in processed_this_run:
                continue
            processed_this_run.add(detail_url)

            if detail_url in seen_urls:
                continue

            # Pre-filter obvious non-matching qualifications (e.g., 10th/12th/ITI only)
            if not any(kw in table_qual.lower() for kw in PREFILTER_KEYWORDS):
                seen_urls.add(detail_url)
                continue

            time.sleep(0.8)
            detail_soup = fetch_soup(detail_url)
            if not detail_soup:
                continue

            seen_urls.add(detail_url)

            article = detail_soup.find("article") or detail_soup.body
            summary_text = article.get_text("\n", strip=True) if article else ""

            # Fetch and read the Official Notification PDF linked on the page
            official_pdf_url = find_official_notification_pdf(detail_soup, detail_url)
            official_pdf_text = extract_official_pdf_text(official_pdf_url)

            combined_text = f"{summary_text}\n{official_pdf_text}"

            # 1. Check Qualification (B.E/B.Tech/M.E/M.Tech in Electronics/Comm OR Any Degree)
            qual_ok, essential_qual = check_qualification(table_qual, combined_text)
            if not qual_ok:
                continue

            # 2. Check Age Limit (At least above 34 years -> max age >= 34)
            if not check_age_at_least_34(combined_text):
                continue

            # 3. Extract Essential Certs/Exp, Desirable Certs/Quals, and Place of Posting
            essential_certs_exp, desirable_certs_qual, place_of_posting = extract_field_details(combined_text)

            matched_jobs.append(
                {
                    "Job Name": post_name,
                    "Department": department,
                    "Last Date to Apply": last_date,
                    "Essential Qualification": essential_qual,
                    "Essential Certifications/Experience": essential_certs_exp,
                    "Desirable Certifications/Qualifications": desirable_certs_qual,
                    "Place of Posting": place_of_posting,
                }
            )

    save_seen_urls(seen_urls)

    if not matched_jobs:
        print("No matching jobs found today. Nothing sent to Telegram.")
        return

    render_jobs_table_image(matched_jobs, OUTPUT_IMAGE)
    send_telegram_photo_only(OUTPUT_IMAGE)


if __name__ == "__main__":
    scrape_jobs()
