import io
import json
import os
import re
import time
from datetime import datetime, timezone, timedelta
from urllib.parse import urljoin, urlparse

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
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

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


def is_freejobalert_domain(url: str) -> bool:
    hostname = (urlparse(url).hostname or "").lower()
    return hostname == "freejobalert.com" or hostname.endswith(".freejobalert.com")


def extract_fja_hosted_pdfs(detail_soup: BeautifulSoup, page_url: str) -> str:
    """Reads PDFs hosted on freejobalert.com domains only."""
    pdf_urls = []
    for a in detail_soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"].strip())
        if href.lower().endswith(".pdf") and is_freejobalert_domain(href):
            if href not in pdf_urls:
                pdf_urls.append(href)

    extracted_chunks = []
    for pdf_url in pdf_urls[:2]:
        try:
            resp = requests.get(pdf_url, headers=HEADERS, timeout=25)
            resp.raise_for_status()
            reader = PdfReader(io.BytesIO(resp.content))
            for page in reader.pages[:6]:
                txt = page.extract_text() or ""
                if txt.strip():
                    extracted_chunks.append(txt)
            print(f"[OK] Parsed FreeJobAlert PDF: {pdf_url}")
        except Exception as e:
            print(f"[WARN] Could not read FreeJobAlert PDF {pdf_url}: {e}")

    return "\n".join(extracted_chunks)


def parse_fja_detail_page(detail_soup: BeautifulSoup, page_url: str) -> dict:
    article = detail_soup.find("article") or detail_soup.body
    html_text = article.get_text("\n", strip=True) if article else ""
    fja_pdf_text = extract_fja_hosted_pdfs(detail_soup, page_url)
    combined_text = f"{html_text}\n{fja_pdf_text}".strip()

    kv_fields = {}
    if article:
        for table in article.find_all("table"):
            for row in table.find_all("tr"):
                cells = [re.sub(r"\s+", " ", c.get_text(" ", strip=True)) for c in row.find_all(["td", "th"])]
                if len(cells) == 2 and cells[0] and cells[1]:
                    key = cells[0].lower().strip(" :.-")
                    kv_fields[key] = cells[1]

    return {
        "full_text": combined_text,
        "kv_fields": kv_fields,
    }


def check_qualification(table_qual: str, parsed_page: dict) -> tuple[bool, str]:
    full_text = parsed_page["full_text"]
    kv_qual = ""
    for k, v in parsed_page["kv_fields"].items():
        if "qualification" in k or "eligibility" in k:
            kv_qual += f" {v}"

    combined = f"{table_qual}\n{kv_qual}\n{full_text}"

    has_eng = bool(ENG_DEGREE_PATTERN.search(combined))
    has_ece = bool(ECE_BRANCH_PATTERN.search(combined))

    if has_eng and has_ece:
        if kv_qual.strip() and ENG_DEGREE_PATTERN.search(kv_qual) and ECE_BRANCH_PATTERN.search(kv_qual):
            return True, kv_qual.strip()[:150]
        for line in full_text.splitlines():
            clean_line = re.sub(r"\s+", " ", line).strip()
            if ENG_DEGREE_PATTERN.search(clean_line) and ECE_BRANCH_PATTERN.search(clean_line):
                if 10 <= len(clean_line) <= 150:
                    return True, clean_line
        return True, "B.E/B.Tech / M.E/M.Tech (Electronics / Communication / ECE)"

    if ANY_DEGREE_PATTERN.search(combined) or re.fullmatch(r"\s*(?:any\s+)?graduate\s*", table_qual, re.IGNORECASE):
        if kv_qual.strip() and ANY_DEGREE_PATTERN.search(kv_qual):
            return True, kv_qual.strip()[:150]
        for line in full_text.splitlines():
            clean_line = re.sub(r"\s+", " ", line).strip()
            if ANY_DEGREE_PATTERN.search(clean_line) and 10 <= len(clean_line) <= 150:
                return True, clean_line
        return True, "Any Degree / Graduate"

    return False, ""


def check_age_at_least_34(parsed_page: dict) -> tuple[bool, str]:
    """
    Verifies upper age limit >= 34 years.
    If FreeJobAlert's summary page omits age details completely, keeps the job
    (marked as 'Check Notice') rather than dropping valid notifications.
    """
    full_text = parsed_page["full_text"]
    kv_age = " ".join(v for k, v in parsed_page["kv_fields"].items() if "age" in k)

    age_section_match = re.search(
        r"(age\s*limit.*?)(?:application\s*fee|important\s*dates|vacancy\s*details|qualification|how\s*to\s*apply|$)",
        full_text,
        re.IGNORECASE | re.DOTALL,
    )
    search_space = f"{kv_age}\n{age_section_match.group(1) if age_section_match else ''}"

    patterns = [
        r"(?:maximum|upper|max)\s*age(?:\s*limit)?\s*[:\-–]?\s*(\d{2})\s*(?:years|yrs)?",
        r"not\s*(?:exceeding|more\s*than|above)\s*(\d{2})\s*(?:years|yrs)",
        r"\b\d{2}\s*(?:to|\-|–)\s*(\d{2})\s*(?:years|yrs)",
        r"age\s*limit\s*[:\-–]?\s*(?:up\s*to\s*)?(\d{2})\s*(?:years|yrs)",
        r"up\s*to\s*(\d{2})\s*(?:years|yrs)",
        r"\b(\d{2})\s*(?:years|yrs)\b",
    ]

    found_upper_ages = []
    for pat in patterns:
        for match in re.finditer(pat, search_space, re.IGNORECASE):
            val = int(match.group(1))
            if 21 <= val <= 65:
                found_upper_ages.append(val)

    if not found_upper_ages:
        return True, "Age not on FJA summary"

    max_age = max(found_upper_ages)
    if max_age >= 34:
        return True, f"Max {max_age} yrs"
    return False, f"Max {max_age} yrs (< 34)"


def extract_field_details(parsed_page: dict) -> tuple[str, str, str]:
    full_text = parsed_page["full_text"]
    kv_fields = parsed_page["kv_fields"]
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in full_text.splitlines() if ln.strip()]

    # 1. Essential Certifications / Experience
    essential_items = []
    for k, v in kv_fields.items():
        if "experience" in k and v.lower() not in ("nil", "no", "na", "n/a", "-"):
            essential_items.append(v)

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
    for k, v in kv_fields.items():
        if "desirable" in k or "preferred" in k:
            desirable_items.append(v)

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
    posting_str = ""
    for k, v in kv_fields.items():
        if any(loc_k in k for loc_k in ["job location", "place of posting", "location", "state"]):
            posting_str = v[:80]
            break

    if not posting_str:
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

    if not posting_str:
        posting_str = "Across India / Check Post"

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

    wrapped_headers = [
        wrap_text(dummy_draw, h, header_font, w - 2 * pad_x)
        for h, w in zip(headers, col_widths)
    ]
    max_header_lines = max(len(lines) for lines in wrapped_headers)
    header_height = max_header_lines * 22 + 2 * pad_y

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

    header_bg = "#1B365D"
    border_color = "#CBD5E1"
    x = 0
    for w, lines in zip(col_widths, wrapped_headers):
        draw.rectangle([x, 0, x + w, header_height], fill=header_bg, outline="#0F2342", width=1)
        y_text = pad_y
        for line in lines:
            draw.text((x + pad_x, y_text), line, fill="#FFFFFF", font=header_font)
            y_text += 22
        x += w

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

    # Ensure Telegram sendPhoto max dimension limit (width + height <= 10000) is never exceeded
    if (total_width + total_height) > 9500:
        scale = 9500 / (total_width + total_height)
        new_size = (int(total_width * scale), int(total_height * scale))
        img = img.resize(new_size, Image.Resampling.LANCZOS)

    img.save(output_path, format="PNG")
    print(f"[OK] Saved table image to {output_path} ({img.width}x{img.height})")


def send_telegram_photo_only(image_path: str):
    """Sends ONLY the single table image to Telegram without any text message."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[ERROR] TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is empty in GitHub Secrets!")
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
        print(f"[ERROR] Telegram sendPhoto failed ({resp.status_code}): {resp.text}")


def scrape_jobs():
    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    print(f"[{now_ist}] Checking FreeJobAlert... (Loaded {len(load_seen_urls())} seen URLs)")

    seen_urls = load_seen_urls()
    soup = fetch_soup(BASE_URL)
    if not soup:
        return

    matched_jobs = []
    processed_this_run = set()
    skipped_seen = 0
    checked_count = 0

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
                skipped_seen += 1
                continue

            if not any(kw in table_qual.lower() for kw in PREFILTER_KEYWORDS):
                seen_urls.add(detail_url)
                continue

            checked_count += 1
            time.sleep(0.5)
            detail_soup = fetch_soup(detail_url)
            if not detail_soup:
                continue

            seen_urls.add(detail_url)
            parsed_page = parse_fja_detail_page(detail_soup, detail_url)

            # 1. Check Qualification
            qual_ok, essential_qual = check_qualification(table_qual, parsed_page)
            if not qual_ok:
                print(f"  [SKIP-QUAL] {department} - {post_name} ({table_qual})")
                continue

            # 2. Check Age Limit >= 34
            age_ok, age_reason = check_age_at_least_34(parsed_page)
            if not age_ok:
                print(f"  [SKIP-AGE] {department} - {post_name} ({age_reason})")
                continue

            print(f"  [MATCH] {department} - {post_name} | {essential_qual} | {age_reason}")
            essential_certs_exp, desirable_certs_qual, place_of_posting = extract_field_details(parsed_page)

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
    print(f"Summary: Skipped {skipped_seen} already-seen URLs | Inspected {checked_count} new posts | Matched {len(matched_jobs)}.")

    if not matched_jobs:
        print("No matching jobs found today. Nothing sent to Telegram.")
        return

    render_jobs_table_image(matched_jobs, OUTPUT_IMAGE)
    send_telegram_photo_only(OUTPUT_IMAGE)


if __name__ == "__main__":
    scrape_jobs()
