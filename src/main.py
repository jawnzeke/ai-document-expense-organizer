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

EXTRACTION_PROMPT = (
    "Extract the following fields from this document:\n"
    "- document_type: one of \"invoice\", \"receipt\", \"statement\", or \"other\"\n"
    "- vendor: the company or person who issued the document\n"
    "- date: the document's date, in YYYY-MM-DD format\n"
    "- amount: the total dollar amount, as a number\n\n"
    "Respond with only JSON in the form "
    '{{"document_type": "invoice", "vendor": "...", "date": "YYYY-MM-DD", "amount": 0.00}}. '
    "If a field cannot be found, use null for that field. If the document doesn't "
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
    """Ask Gemini to extract document_type, vendor, date, and amount as JSON."""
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
    """Return None if data is valid, otherwise a message describing why it isn't."""
    if data is None:
        return "Could not parse a response from the model"

    required_fields = ("document_type", "vendor", "date", "amount")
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

        print(f"  ✓ {data['document_type'].title()} | {data['vendor']} | {data['date']} | ${data['amount']:.2f}")
        meta = email_metadata.get(doc["filename"], {})
        new_results.append(
            {
                "filename": doc["filename"],
                "document_type": data["document_type"],
                "vendor": data["vendor"],
                "date": data["date"],
                "amount": data["amount"],
                "email_sender": meta.get("email_sender", ""),
                "email_subject": meta.get("email_subject", ""),
                "email_received_at": meta.get("email_received_at", ""),
            }
        )
        already_processed.add(doc["filename"])
        success_count += 1

    write_results(existing_results + new_results, output_path)

    print(f"\nComplete.")
    print(f"{success_count} processed successfully.")
    print(f"{skipped_count} skipped.")
    print(f"{failure_count} failed.")
    print(f"\nResults saved to: {output_path}")


if __name__ == "__main__":
    main()
