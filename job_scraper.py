import html
import json
import os
import re
import time
from datetime import datetime, timezone, timedelta
from urllib.parse import urljoin
import requests
from bs4 import BeautifulSoup

# ==========================================
# 1. CREDENTIALS FROM GITHUB SECRETS
# ==========================================
ALERT_CHANNEL = os.getenv("ALERT_CHANNEL", "telegram").lower()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN", "")
TWILIO_FROM_WHATSAPP = os.getenv("TWILIO_FROM_WHATSAPP", "whatsapp:+14155238886")
YOUR_WHATSAPP_NUMBER = os.getenv("YOUR_WHATSAPP_NUMBER", "")

SEEN_FILE = "seen_jobs.json"
IST = timezone(timedelta(hours=5, minutes=30))

# ==========================================
# 2. SCRAPER CONFIGURATION
# ==========================================
BASE_URL = "https://www.freejobalert.com/latest-notifications/"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}

TABLE_QUAL_KEYWORDS = [
    "any degree",
    "any graduate",
    "graduate",
    "b.tech",
    "b.e",
    "m.tech",
    "m.e",
]

ANY_DEGREE_PATTERN = re.compile(
    r"\b(any\s+degree|any\s+graduate|graduation\s+in\s+any\s+discipline|bachelor['’]?s\s+degree\s+in\s+any)\b",
    re.IGNORECASE,
)

ENG_DEGREE_PATTERN = re.compile(
    r"\b(b\.?\s*e\.?|b\.?\s*tech|m\.?\s*e\.?|m\.?\s*tech)\b",
    re.IGNORECASE,
)

ECE_BRANCH_PATTERN = re.compile(
    r"\b(electronics\s*(?:&|and)?\s*communication|electronics|communication|ece|etc)\b",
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
    # Keep the most recent 1,500 URLs so the file stays lightweight forever
    trimmed = list(seen_urls)[-1500:]
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(trimmed, f, indent=2)


def fetch_soup(url: str) -> BeautifulSoup | None:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        return BeautifulSoup(resp.text, "html.parser")
    except requests.RequestException as e:
        print(f"[ERROR] Failed to fetch {url}: {e}")
        return None


def matches_qualification(table_qual: str, detail_text: str) -> tuple[bool, str]:
    combined = f"{table_qual}\n{detail_text}"

    if ANY_DEGREE_PATTERN.search(combined) or re.fullmatch(
        r"\s*graduate\s*", table_qual, re.IGNORECASE
    ):
        return True, "Any Degree / Graduate"

    has_eng_degree = bool(ENG_DEGREE_PATTERN.search(combined))
    has_ece_branch = bool(ECE_BRANCH_PATTERN.search(combined))

    if has_eng_degree and has_ece_branch:
        return True, "B.E/B.Tech or M.E/M.Tech (ECE / Electronics / Comm.)"

    return False, ""


def check_age_limit(detail_text: str) -> tuple[bool, str]:
    age_section_match = re.search(
        r"(age\s*limit.*?)(?:application\s*fee|important\s*dates|vacancy\s*details|qualification|$)",
        detail_text,
        re.IGNORECASE | re.DOTALL,
    )
    search_space = age_section_match.group(1) if age_section_match else detail_text

    patterns = [
        r"(?:maximum|upper|max)\s*age(?:\s*limit)?\s*[:\-]?\s*(\d{2})\s*(?:years|yrs)?",
        r"not\s*(?:exceeding|more\s*than)\s*(\d{2})\s*(?:years|yrs)",
        r"\b\d{2}\s*(?:to|\-|–)\s*(\d{2})\s*(?:years|yrs)",
        r"age\s*limit\s*[:\-]?\s*(\d{2})\s*(?:years|yrs)",
    ]

    found_ages = []
    for pat in patterns:
        for match in re.finditer(pat, search_space, re.IGNORECASE):
            age_val = int(match.group(1))
            if 18 <= age_val <= 65:
                found_ages.append(age_val)

    if not found_ages:
        return True, "Not listed (Check link)"

    max_found = max(found_ages)
    if max_found < 35:
        return True, f"Max {max_found} yrs"
    return False, f"Max {max_found} yrs"


def extract_prerequisites(detail_text: str) -> tuple[str, str]:
    lines = [line.strip() for line in detail_text.splitlines() if line.strip()]

    exp_snippets = []
    exp_pattern = re.compile(
        r"(\d+\s*(?:\+|to|\-|–)?\s*\d*\s*(?:years?|yrs?)\s*(?:of\s*)?(?:post[\s\-]?qualification\s*)?(?:relevant\s*)?(?:work\s*)?experience|"
        r"(?:essential|required|desirable|desired)\s*experience\s*[:\-]?\s*[^.;\n]{3,80}|"
        r"experience\s*[:\-]\s*[^.;\n]{3,80}|"
        r"freshers?\s*(?:can\s*apply|eligible|welcome))",
        re.IGNORECASE,
    )

    for line in lines:
        if len(line) > 220:
            continue
        match = exp_pattern.search(line)
        if match:
            cleaned = re.sub(r"\s+", " ", match.group(0)).strip(" .:-")
            if cleaned.lower() not in [s.lower() for s in exp_snippets]:
                exp_snippets.append(cleaned)
        if len(exp_snippets) >= 2:
            break

    experience_summary = "; ".join(exp_snippets) if exp_snippets else "Not specified / Freshers check link"

    cert_snippets = []
    cert_pattern = re.compile(
        r"\b(certificat(?:e|ion)s?\s*(?:in|of|course|required|desired|desirable)?\s*[^.;\n]{0,70}|"
        r"diploma\s*/\s*certificate[^.;\n]{0,60}|"
        r"(?:valid|mandatory|desirable)\s+(?:gate|net|ccc|typing|computer|nielit|stcw|iso|ccna|aws)\b[^.;\n]{0,50})",
        re.IGNORECASE,
    )

    for line in lines:
        if len(line) > 220:
            continue
        if re.search(r"\b(caste|income|domicile|birth|character|medical|experience)\s+certificate", line, re.IGNORECASE):
            continue
        match = cert_pattern.search(line)
        if match:
            cleaned = re.sub(r"\s+", " ", match.group(0)).strip(" .:-")
            if len(cleaned) > 6 and cleaned.lower() not in [s.lower() for s in cert_snippets]:
                cert_snippets.append(cleaned)
        if len(cert_snippets) >= 2:
            break

    cert_summary = "; ".join(cert_snippets) if cert_snippets else "None mentioned"
    return experience_summary[:120], cert_summary[:120]


def format_summary_message(jobs: list[dict], is_html: bool = True) -> str:
    today_str = datetime.now(IST).strftime("%d %b %Y")
    header = (
        f"📋 <b>FreeJobAlert New Jobs ({today_str})</b>\n"
        f"Found <b>{len(jobs)}</b> new matching job(s):\n"
        f"{'─' * 28}\n"
        if is_html
        else f"📋 *FreeJobAlert New Jobs ({today_str})*\nFound *{len(jobs)}* new matching job(s):\n{'─' * 28}\n"
    )

    blocks = [header]
    for idx, job in enumerate(jobs, 1):
        org = html.escape(job["Organization"]) if is_html else job["Organization"]
        post = html.escape(job["Post Name"]) if is_html else job["Post Name"]
        qual = html.escape(job["Matched Criteria"]) if is_html else job["Matched Criteria"]
        age = html.escape(job["Age Status"]) if is_html else job["Age Status"]
        last_date = html.escape(job["Last Date"]) if is_html else job["Last Date"]
        exp = html.escape(job["Experience"]) if is_html else job["Experience"]
        cert = html.escape(job["Certifications"]) if is_html else job["Certifications"]
        link = job["Link"]

        if is_html:
            block = (
                f"<b>{idx}. {org}</b> — {post}\n"
                f"🎓 <b>Qual:</b> {qual} ({age})\n"
                f"💼 <b>Exp:</b> {exp}\n"
                f"📜 <b>Certs:</b> {cert}\n"
                f"⏳ <b>Last Date:</b> <code>{last_date}</code> | <a href=\"{link}\">Apply / Details</a>\n"
            )
        else:
            block = (
                f"*{idx}. {org}* — {post}\n"
                f"🎓 *Qual:* {qual} ({age})\n"
                f"💼 *Exp:* {exp}\n"
                f"📜 *Certs:* {cert}\n"
                f"⏳ *Last Date:* {last_date}\n"
                f"🔗 {link}\n"
            )
        blocks.append(block)

    return "\n".join(blocks)


def send_telegram_alert(jobs: list[dict]):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[SKIP] Telegram secrets missing.")
        return

    full_text = format_summary_message(jobs, is_html=True)
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"

    chunks, current_chunk = [], ""
    for line in full_text.split("\n\n"):
        if len(current_chunk) + len(line) + 2 > 3900:
            chunks.append(current_chunk)
            current_chunk = line
        else:
            current_chunk = f"{current_chunk}\n\n{line}".strip()
    if current_chunk:
        chunks.append(current_chunk)

    for chunk in chunks:
        resp = requests.post(
            url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": chunk,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        if resp.ok:
            print("[OK] Telegram alert sent.")
        else:
            print(f"[ERROR] Telegram failed: {resp.text}")


def send_whatsapp_alert(jobs: list[dict]):
    if not TWILIO_ACCOUNT_SID or not TWILIO_AUTH_TOKEN:
        print("[SKIP] Twilio WhatsApp secrets missing.")
        return

    full_text = format_summary_message(jobs, is_html=False)
    url = f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_ACCOUNT_SID}/Messages.json"

    chunks, current_chunk = [], ""
    for line in full_text.split("\n\n"):
        if len(current_chunk) + len(line) + 2 > 1500:
            chunks.append(current_chunk)
            current_chunk = line
        else:
            current_chunk = f"{current_chunk}\n\n{line}".strip()
    if current_chunk:
        chunks.append(current_chunk)

    for chunk in chunks:
        resp = requests.post(
            url,
            auth=(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN),
            data={
                "From": TWILIO_FROM_WHATSAPP,
                "To": YOUR_WHATSAPP_NUMBER,
                "Body": chunk,
            },
            timeout=15,
        )
        if resp.ok:
            print("[OK] WhatsApp alert sent.")
        else:
            print(f"[ERROR] WhatsApp failed: {resp.text}")


def scrape_jobs():
    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    print(f"[{now_ist}] Checking FreeJobAlert...")

    seen_urls = load_seen_urls()
    soup = fetch_soup(BASE_URL)
    if not soup:
        return

    new_matched_jobs = []
    processed_this_run = set()

    for table in soup.find_all("table"):
        for row in table.find_all("tr"):
            cols = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
            if len(cols) < 6:
                continue

            if "post date" in cols[0].lower() or "recruitment board" in cols[1].lower():
                continue

            post_date, board, post_name, qualification, advt_no, last_date = cols[:6]

            link_tag = row.find("a", href=True)
            detail_url = urljoin(BASE_URL, link_tag["href"]) if link_tag else ""
            if not detail_url or detail_url in processed_this_run:
                continue
            processed_this_run.add(detail_url)

            # Skip already alerted/checked URLs from previous days
            if detail_url in seen_urls:
                continue

            if not any(kw in qualification.lower() for kw in TABLE_QUAL_KEYWORDS):
                seen_urls.add(detail_url)
                continue

            time.sleep(0.8)
            detail_soup = fetch_soup(detail_url)
            if not detail_soup:
                continue

            # Mark URL as seen so we don't re-fetch it tomorrow
            seen_urls.add(detail_url)

            article = detail_soup.find("article") or detail_soup.body
            detail_text = article.get_text("\n", strip=True) if article else ""

            qual_ok, matched_reason = matches_qualification(qualification, detail_text)
            if not qual_ok:
                continue

            age_ok, age_note = check_age_limit(detail_text)
            if not age_ok:
                continue

            exp_info, cert_info = extract_prerequisites(detail_text)

            new_matched_jobs.append(
                {
                    "Post Date": post_date,
                    "Organization": board,
                    "Post Name": post_name,
                    "Matched Criteria": matched_reason,
                    "Age Status": age_note,
                    "Experience": exp_info,
                    "Certifications": cert_info,
                    "Last Date": last_date,
                    "Link": detail_url,
                }
            )

    save_seen_urls(seen_urls)

    if not new_matched_jobs:
        print("No brand-new matching jobs found today. Skipping alert.")
        return

    print(f"Found {len(new_matched_jobs)} new matching job(s). Sending alert...")
    if ALERT_CHANNEL in ("telegram", "both"):
        send_telegram_alert(new_matched_jobs)
    if ALERT_CHANNEL in ("whatsapp", "both"):
        send_whatsapp_alert(new_matched_jobs)


if __name__ == "__main__":
    scrape_jobs()
