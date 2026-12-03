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
    """Returns True only if the URL belongs to freejobalert.com or its subdomains."""
    try:
        host = urlparse(url).netloc.lower()
        return host == "freejobalert.com" or host.endswith(".freejobalert.com")
    except Exception:
        return False


def extract_fja_hosted_pdfs_text(detail_soup: BeautifulSoup, page_url: str) -> str:
    """
    Finds any PDF links hosted on freejobalert.com (e.g. img.freejobalert.com)
    within the job post and extracts text from up to the first 6 pages.
    """
    fja_pdf_urls = []
    for a in detail_soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"].strip())
        if href.lower().endswith(".pdf") and is_freejobalert_domain(href):
            if href not in fja_pdf_urls:
                fja_pdf_urls.append(href)

    extracted_chunks = []
    for pdf_url in fja_pdf_urls[:2]:  # Cap at 2 PDFs per post to keep runtime fast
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
            print(f"[WARN] Could not parse FreeJobAlert PDF {pdf_url}: {e}")

    return "\n".join(extracted_chunks)


def parse_fja_detail_page(detail_soup: BeautifulSoup, page_url: str) -> dict:
    """
    Extracts structured key-value rows from FreeJobAlert's HTML tables,
    article text, and any PDFs hosted on freejobalert.com.
    """
    article = detail_soup.find("article") or detail_soup.body
    html_text = article.get_text("\n", strip=True) if article else ""

    kv_fields = {}
    if article:
        for table in article.find_all("table"):
            for row in table.find_all("tr"):
                cells = [re.sub(r"\s+", " ", c.get_text(" ", strip=True)) for c in row.find_all(["td", "th"])]
                if len(cells) == 2 and cells[0] and cells[1]:
                    key = cells[0].lower().strip(" :.-")
                    kv_fields[key] = cells[1]

    fja_pdf_text = extract_fja_hosted_pdfs_text(detail_soup, page_url)
    full_text = f"{html_text}\n{fja_pdf_text}".strip()

    return {
        "full_text": full_text,
        "kv_fields": kv_fields,
    }


def check_qualification(table_qual: str, parsed_page: dict) -> tuple[bool, str]:
    """
    Matches:
    - B.Tech / B.E / M.Tech / M.E in Electronics / Communication / ECE
    - OR Any Degree / Any Graduate
    """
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


def check_age_at_least
