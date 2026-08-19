"""AI Document Expense Organizer entry point (built out phase by phase)."""

import csv
import json
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types
from pypdf import PdfReader

INBOX_DIR = Path("data/inbox")
OUTPUT_PATH = Path("data/output/expenses.csv")

DOCUMENT_TYPES = ("invoice", "receipt", "statement", "other")

# V4: a controlled category list, same spirit as DOCUMENT_TYPES - Gemini
# must pick one of these, never invent its own.
CATEGORIES = (
    "Software",
    "Office Supplies",
    "Fuel",
    "Travel",
    "Meals",
    "Utilities",
    "Equipment",
    "Materials",
    "Professional Services",
    "Other",
)

# V4 Phase 3: a confidence below this is still valid data (it's already
# in the 0.0-1.0 range checked by validate_expense_data), but not trusted
# enough to accept silently - it gets written to the CSV flagged for
# human review instead of being treated the same as a high-confidence
# result. This is distinct from an *invalid* confidence (non-numeric or
# outside 0.0-1.0), which is rejected outright and never written at all.
REVIEW_CONFIDENCE_THRESHOLD = 0.7

EXTRACTION_PROMPT = (
    "Extract the following fields from this document:\n"
    "- document_type: one of \"invoice\", \"receipt\", \"statement\", or \"other\"\n"
    "- vendor: the company or person who issued the document\n"
    "- date: the document's date, in YYYY-MM-DD format\n"
    "- amount: the total dollar amount, as a number\n"
    "- currency: the 3-letter currency code (e.g. \"USD\", \"EUR\"). If not stated, assume \"USD\".\n"
    "- invoice_number: the invoice or receipt number, if present, otherwise null\n"
    "- description: a short, few-word description of what the expense was for, otherwise null\n"
    f"- category: one of {', '.join(CATEGORIES)} - choose the closest match, or \"Other\" if none fit\n"
    "- confidence: a number from 0.0 to 1.0 for how confident you are in this extraction overall\n\n"
    "Respond with only JSON in the form "
    '{{"document_type": "invoice", "vendor": "...", "date": "YYYY-MM-DD", "amount": 0.00, '
    '"currency": "USD", "invoice_number": "...", "description": "...", "category": "Software", '
    '"confidence": 0.9}}. '
    "If a required value cannot be found, use null for that field. If the document doesn't "
    'clearly match invoice, receipt, or statement, use "other" for document_type.\n\n'
    "Document:\n{text}"
)


def extract_pdf_text(path: Path) -> str:
    """Extract text from a text-based PDF by concatenating each page's text."""
    reader = PdfReader(str(path))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def read_documents(inbox_dir: Path = INBOX_DIR) -> list[dict]:
    """Read all .txt and .pdf files in inbox_dir, returning a common shape:
    filename/text/type/error, regardless of the original file format.

    A file that can't be read or has no extractable text is still included
    in the result with an "error" message instead of raising, so one bad
    file doesn't stop the rest from being processed.
    """
    documents = []
    paths = sorted(list(inbox_dir.glob("*.txt")) + list(inbox_dir.glob("*.pdf")), key=lambda p: p.name)

    for path in paths:
        doc_type = "PDF" if path.suffix.lower() == ".pdf" else "TXT"
        try:
            text = extract_pdf_text(path) if doc_type == "PDF" else path.read_text(encoding="utf-8")
        except Exception as exc:
            documents.append({"filename": path.name, "text": None, "type": doc_type, "error": f"Could not read file: {exc}"})
            continue

        if not text or not text.strip():
            documents.append({"filename": path.name, "text": None, "type": doc_type, "error": "No extractable text found in file"})
            continue

        documents.append({"filename": path.name, "text": text, "type": doc_type, "error": None})

    return documents


def extract_expense_data(text: str, client: genai.Client) -> dict | None:
    """Ask Gemini to extract the expense fields (see EXTRACTION_PROMPT) as JSON."""
    response = client.models.generate_content(
        model="gemini-3.6-flash",
        contents=EXTRACTION_PROMPT.format(text=text),
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    try:
        return json.loads(response.text)
    except json.JSONDecodeError:
        return None


def validate_expense_data(data: dict | None) -> str | None:
    """Return None if data is valid, otherwise a message describing why it isn't.

    document_type/vendor/date/amount/category/confidence are required.
    currency/invoice_number/description are optional (V4) - a document
    without them (e.g. a receipt with no invoice number) can still be
    valid; they're just written as blank in the CSV.
    """
    if data is None:
        return "Could not parse a response from the model"

    required_fields = ("document_type", "vendor", "date", "amount", "category", "confidence")
    if any(field not in data for field in required_fields):
        return "Response is missing required fields"

    document_type = data.get("document_type")
    if document_type not in DOCUMENT_TYPES:
        return f"Invalid document type: {document_type!r}"

    vendor = data.get("vendor")
    if not isinstance(vendor, str) or not vendor.strip():
        return "Could not extract a valid vendor"

    date_value = data.get("date")
    if not isinstance(date_value, str):
        return "Could not extract a valid date"
    try:
        datetime.strptime(date_value, "%Y-%m-%d")
    except ValueError:
        return "Could not extract a valid date"

    amount_value = data.get("amount")
    if isinstance(amount_value, bool) or not isinstance(amount_value, (int, float)):
        return "Could not extract a valid amount"

    category = data.get("category")
    if category not in CATEGORIES:
        return f"Invalid category: {category!r}"

    confidence = data.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        return "Could not extract a valid confidence score"
    if not (0.0 <= confidence <= 1.0):
        return f"Confidence out of range: {confidence!r}"

    return None


def needs_review(confidence: float) -> bool:
    """Whether a (already-valid) confidence score is low enough to flag
    the result for human review instead of accepting it outright."""
    return confidence < REVIEW_CONFIDENCE_THRESHOLD


def is_duplicate_expense(candidate: dict, existing: dict) -> bool:
    """Whether candidate and existing represent the same real-world
    expense (V4 Phase 4) - a second duplicate-detection layer on top of
    the existing filename-based (V2) and Gmail message/attachment-ID-based
    (V3) checks, which catches the same expense arriving under two
    different filenames (e.g. downloaded twice with different names).

    Matching is exact, not fuzzy, on purpose: vendor (case/whitespace
    normalized only) + date + amount must always match. If BOTH records
    have a non-empty invoice_number, it must match too - this is what
    lets two legitimately different expenses with the same vendor/date/
    amount but different invoice numbers be correctly told apart, instead
    of one being incorrectly discarded as a duplicate.
    """
    def vendor_of(row):
        return str(row.get("vendor", "")).strip().lower()

    def date_of(row):
        return str(row.get("date", "")).strip()

    def amount_of(row):
        return round(float(row.get("amount") or 0), 2)

    def invoice_number_of(row):
        return str(row.get("invoice_number") or "").strip().lower()

    if (vendor_of(candidate), date_of(candidate), amount_of(candidate)) != (
        vendor_of(existing),
        date_of(existing),
        amount_of(existing),
    ):
        return False

    candidate_invoice = invoice_number_of(candidate)
    existing_invoice = invoice_number_of(existing)
    if candidate_invoice and existing_invoice:
        return candidate_invoice == existing_invoice

    return True


def find_duplicate_expense(candidate: dict, existing_rows: list[dict]) -> dict | None:
    """Return the first row in existing_rows that's the same expense as
    candidate (per is_duplicate_expense), or None if there's no match."""
    for row in existing_rows:
        if is_duplicate_expense(candidate, row):
            return row
    return None


def read_existing_results(output_path: Path = OUTPUT_PATH) -> list[dict]:
    """Read previously written rows from the CSV, if it exists.

    Used for duplicate protection: filenames already in the CSV are skipped
    on later runs instead of being reprocessed and duplicated.
    """
    if not output_path.exists():
        return []
    with output_path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


CSV_COLUMNS = (
    "filename",
    "document_type",
    "vendor",
    "date",
    "amount",
    "currency",
    "invoice_number",
    "description",
    "category",
    "confidence",
    "review_status",
    "email_sender",
    "email_subject",
    "email_received_at",
)


def write_results(results: list[dict], output_path: Path = OUTPUT_PATH) -> None:
    """Write extraction results to a CSV file.

    The three email_* columns are V3 additions (Phase 4) for documents
    that came from Gmail. A result without them (e.g. a file dropped into
    data/inbox/ by hand, or a row read back from a CSV written before this
    change) just gets blank values for those columns - .get() is used
    throughout so both kinds of rows can be written by the same code.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_COLUMNS)
        for row in results:
            writer.writerow([row.get(column, "") for column in CSV_COLUMNS])


def main(
    inbox_dir: Path = INBOX_DIR,
    output_path: Path = OUTPUT_PATH,
    client: genai.Client | None = None,
    email_metadata: dict[str, dict] | None = None,
) -> None:
    """Process every document in inbox_dir.

    email_metadata is an optional {filename: {email_sender, email_subject,
    email_received_at}} mapping - src/fetch_email.py (V3) passes this in
    for documents downloaded from Gmail. Plain V2 usage (dropping files
    into data/inbox/ by hand) doesn't need it; those rows just get blank
    email columns in the CSV.
    """
    sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv()
    email_metadata = email_metadata or {}

    documents = read_documents(inbox_dir)
    print(f"Found {len(documents)} document(s).")

    existing_results = read_existing_results(output_path)
    already_processed = {row["filename"] for row in existing_results}

    if client is None:
        client = genai.Client()
    new_results = []
    success_count = 0
    needs_review_count = 0
    duplicate_expense_count = 0
    skipped_count = 0
    failure_count = 0

    for doc in documents:
        print(f"\nProcessing: {doc['filename']}")

        if doc["filename"] in already_processed:
            print("  ⚠ Already processed — skipped")
            skipped_count += 1
            continue

        print(f"  Type: {doc['type']}")
        if doc["type"] == "PDF":
            print("  Extracting text...")

        if doc["error"]:
            print(f"  ✗ {doc['error']}")
            failure_count += 1
            continue

        try:
            print("  Sending to Gemini...")
            data = extract_expense_data(doc["text"], client)
            error = validate_expense_data(data)
        except Exception as exc:
            error = f"Unexpected error: {exc}"

        if error:
            print(f"  ✗ {error}")
            failure_count += 1
            continue

        candidate = {"vendor": data["vendor"], "date": data["date"], "amount": data["amount"], "invoice_number": data.get("invoice_number")}
        duplicate_of = find_duplicate_expense(candidate, existing_results + new_results)
        if duplicate_of:
            print(f"  ⚠ Duplicate expense — skipped (matches {duplicate_of['filename']})")
            duplicate_expense_count += 1
            continue

        review = needs_review(data["confidence"])
        marker = "⚠" if review else "✓"
        print(f"  {marker} {data['document_type'].title()} | {data['vendor']} | {data['date']} | ${data['amount']:.2f}")
        if review:
            print(f"    Needs review — confidence {data['confidence']:.2f} is below {REVIEW_CONFIDENCE_THRESHOLD}")

        meta = email_metadata.get(doc["filename"], {})
        new_results.append(
            {
                "filename": doc["filename"],
                "document_type": data["document_type"],
                "vendor": data["vendor"],
                "date": data["date"],
                "amount": data["amount"],
                # currency/invoice_number/description are optional (V4) -
                # Gemini returns null for a value it couldn't find, so
                # "or \"\"" turns both a missing key and a null into a
                # blank CSV cell instead of the literal text "None".
                "currency": data.get("currency") or "",
                "invoice_number": data.get("invoice_number") or "",
                "description": data.get("description") or "",
                "category": data["category"],
                "confidence": data["confidence"],
                "review_status": "needs_review" if review else "ok",
                "email_sender": meta.get("email_sender", ""),
                "email_subject": meta.get("email_subject", ""),
                "email_received_at": meta.get("email_received_at", ""),
            }
        )
        already_processed.add(doc["filename"])
        success_count += 1
        if review:
            needs_review_count += 1

    write_results(existing_results + new_results, output_path)

    print(f"\nComplete.")
    print(f"{success_count} processed successfully.")
    print(f"{needs_review_count} need(s) review.")
    print(f"{duplicate_expense_count} duplicate expense(s) detected.")
    print(f"{skipped_count} skipped.")
    print(f"{failure_count} failed.")
    print(f"\nResults saved to: {output_path}")


if __name__ == "__main__":
    main()
