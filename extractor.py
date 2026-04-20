import pymupdf
import pdfplumber
import pandas as pd
import re
import logging
from datetime import datetime

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# -------------------- DATE HANDLING --------------------

DATE_FORMATS = [
    "%d/%m/%Y", "%d/%m/%y",
    "%d-%m-%Y", "%d-%m-%y",
    "%d %b %Y", "%d %b %y",
    "%d-%b-%Y", "%d-%b-%y",
    "%d/%b/%Y", "%d/%b/%y",
    "%m/%d/%Y", "%m/%d/%y",
]

DATE_PATTERN = re.compile(
    r'\b(\d{1,2}[\/\-]\d{1,2}[\/\-]\d{2,4}'
    r'|\d{1,2}[\/\-][A-Za-z]{3}[\/\-]\d{2,4}'
    r'|\d{1,2}\s[A-Za-z]{3}\s\d{4})\b'
)

AMOUNT_PATTERN = re.compile(r'\b[\d,]+\.\d{2}\b')


def normalize_date(date_str):
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(date_str.strip(), fmt).strftime("%d/%m/%Y")
        except ValueError:
            continue
    return date_str.strip()


# -------------------- PDF EXTRACTION --------------------

def extract_text_from_pdf(path):
    pages_text = []

    try:
        with pdfplumber.open(path) as pdf:
            for page in pdf.pages:
                t = page.extract_text(layout=True, x_tolerance=3, y_tolerance=3)
                if t:
                    pages_text.append(t)
    except Exception as e:
        logger.warning("pdfplumber failed: %s — trying pymupdf", e)

    full_text = "\n".join(pages_text).strip()

    if len(full_text) < 50:
        try:
            doc = pymupdf.open(path)
            for page in doc:
                pages_text.append(page.get_text())
            doc.close()
            full_text = "\n".join(pages_text).strip()
        except Exception as e:
            logger.error("pymupdf also failed: %s", e)

    return full_text


def extract_tables_from_pdf(path):
    rows = []
    try:
        with pdfplumber.open(path) as pdf:
            for page in pdf.pages:
                tables = page.extract_tables()
                for table in tables:
                    for row in table:
                        if row:
                            rows.append([cell.strip() if cell else "" for cell in row])
    except Exception as e:
        logger.warning("Table extraction failed: %s", e)
    return rows


# -------------------- FILTERING --------------------

SKIP_PHRASES = [
    "statement of account", "account statement", "account no", "account number",
    "branch", "ifsc", "micr", "opening balance", "closing balance",
    "page no", "page:", "www.", "http", "customer id", "cust id",
    "registered office", "gstin", "gstn", "joint holder", "nomination",
]

HEADER_TOKENS = {
    "date", "narration", "description", "particulars", "details",
    "chq", "ref", "cheque", "deposit", "credit", "withdrawal",
    "debit", "balance", "amount", "transaction",
}


def should_skip_line(line):
    low = line.lower().strip()
    if not low or len(low) < 4:
        return True
    if any(phrase in low for phrase in SKIP_PHRASES):
        return True
    if re.match(r'^[\-=_*\s]+$', line):
        return True

    tokens = [t.lower().strip("/:|-.,") for t in line.split() if t.strip()]
    if tokens and len(tokens) <= 8:
        kw_count = sum(1 for t in tokens if t in HEADER_TOKENS)
        if kw_count / len(tokens) >= 0.5:
            return True
    return False


# -------------------- CLEAN NARRATION (UPDATED) --------------------

def clean_narration(remaining, amounts, chq_ref=""):
    narration = remaining

    # Remove labeled ref patterns (e.g. "REF NO 123456789012", "UTR/IMPS:ABC123")
    narration = re.sub(
        r'(?:chq\.?\s*(?:no\.?)?|cheque\s*no\.?|ref(?:erence)?\s*(?:no\.?)?'
        r'|utr\s*(?:no\.?)?|rrn\s*(?:no\.?)?|txn\s*(?:id)?'
        r'|trans(?:action)?\s*(?:id|no\.?)?'
        r'|imps\s*(?:ref)?|neft\s*(?:ref)?|rtgs\s*(?:ref)?)'
        r'[.\s#:/-]*[A-Z0-9]{6,22}',
        ' ',
        narration,
        flags=re.IGNORECASE
    )

    # Remove the exact extracted chq_ref value if it still appears in narration
    if chq_ref:
        narration = re.sub(r'\b' + re.escape(chq_ref) + r'\b', ' ', narration)

    # Remove any remaining standalone long numeric reference numbers (10–18 digits)
    narration = re.sub(r'\b\d{10,18}\b', ' ', narration)

    # Remove amount values
    for amt in amounts:
        narration = narration.replace(amt, " ", 1)

    narration = re.sub(r'[|]+', ' ', narration)
    narration = re.sub(r'\s{2,}', ' ', narration).strip(" -_/|")

    return narration[:150]


# -------------------- AMOUNT CLASSIFICATION --------------------

def classify_amounts(amounts, remaining_text):
    deposit = withdrawal = balance = ""

    cr = re.search(r'([\d,]+\.\d{2})\s*(?:CR|Cr)\b', remaining_text, re.IGNORECASE)
    dr = re.search(r'([\d,]+\.\d{2})\s*(?:DR|Dr)\b', remaining_text, re.IGNORECASE)

    if cr or dr:
        deposit = cr.group(1) if cr else ""
        withdrawal = dr.group(1) if dr else ""
        balance = amounts[-1] if amounts else ""
        return deposit, withdrawal, balance

    if len(amounts) >= 3:
        return amounts[0], amounts[1], amounts[2]

    if len(amounts) == 2:
        txn_amt, balance = amounts
        if re.search(r'\b(debit|dr|withdrawal|atm|paid|purchase)\b', remaining_text, re.IGNORECASE):
            withdrawal = txn_amt
        else:
            deposit = txn_amt
        return deposit, withdrawal, balance

    if len(amounts) == 1:
        balance = amounts[0]

    return deposit, withdrawal, balance


# -------------------- REF EXTRACTION --------------------

def extract_chq_ref(text):
    labeled = re.search(
        r'(?:chq|cheque|ref(?:erence)?|utr|rrn|txn(?:id)?|trans(?:action)?'
        r'|imps|neft|rtgs)[.\s#:/-]*([A-Z0-9]{6,22})',
        text, re.IGNORECASE
    )
    if labeled:
        return labeled.group(1).strip()

    numeric = re.search(r'\b(\d{10,18})\b', text)
    if numeric:
        return numeric.group(1)

    return ""


# -------------------- TEXT PARSER --------------------

def parse_transactions_from_text(text):
    lines = text.split("\n")
    data = []
    i = 0

    while i < len(lines):
        line = lines[i].strip()
        i += 1

        if should_skip_line(line):
            continue

        date_match = DATE_PATTERN.match(line)
        if not date_match:
            continue

        date_str = normalize_date(date_match.group(1))
        remaining = line[date_match.end():].strip()

        while i < len(lines):
            next_line = lines[i].strip()
            if not next_line:
                i += 1
                continue
            if DATE_PATTERN.match(next_line):
                break
            if should_skip_line(next_line):
                i += 1
                break
            remaining += " " + next_line
            i += 1

        amounts = AMOUNT_PATTERN.findall(remaining)
        chq_ref = extract_chq_ref(remaining)

        narration = clean_narration(remaining, amounts, chq_ref)
        deposit, withdrawal, balance = classify_amounts(amounts, remaining)

        data.append({
            "Date": date_str,
            "Narration": narration,
            "CHQ/Ref No": chq_ref,
            "Deposit": deposit,
            "Withdrawal": withdrawal,
            "Balance": balance,
        })

    return data



def parse_transactions(text):
    return parse_transactions_from_text(text)


def transactions_to_dataframe(data):
    if not data:
        return pd.DataFrame()

    df = pd.DataFrame(data)
    cols = ["Date", "Narration", "CHQ/Ref No", "Deposit", "Withdrawal", "Balance"]

    for col in cols:
        if col not in df:
            df[col] = ""

    return df[cols].reset_index(drop=True)