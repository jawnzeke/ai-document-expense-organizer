from pathlib import Path
import csv
import json

import main as m
from main import extract_expense_data, extract_pdf_text, read_documents, validate_expense_data, write_results

FIXTURES_DIR = Path(__file__).parent / "fixtures"


class FakeResponse:
    def __init__(self, text):
        self.text = text


class FakeModels:
    def __init__(self, response_text):
        self._response_text = response_text

    def generate_content(self, model, contents, config=None):
        return FakeResponse(self._response_text)


class FakeClient:
    def __init__(self, response_text):
        self.models = FakeModels(response_text)


# --- read_documents ---
#
# V2 note: fixtures/ now also contains PDF fixtures, including one
# (blank_scanned.pdf) that's deliberately unreadable-as-text. The original
# version of this test asserted every fixture had no error, which no longer
# holds now that an intentionally-invalid fixture lives alongside the valid
# ones. Narrowed it to just the known-good TXT fixtures instead.

def test_read_documents_reads_fixture_files():
    documents = read_documents(FIXTURES_DIR)
    by_name = {doc["filename"]: doc for doc in documents}

    for filename in ("simple_invoice.txt", "receipt.txt"):
        assert by_name[filename]["error"] is None
        assert by_name[filename]["text"]
        assert by_name[filename]["type"] == "TXT"


def test_read_documents_reports_unreadable_file(tmp_path):
    bad_file = tmp_path / "bad.txt"
    bad_file.write_bytes(b"\xff\xfe\x00\x81not valid utf-8")

    documents = read_documents(tmp_path)

    assert len(documents) == 1
    assert documents[0]["filename"] == "bad.txt"
    assert documents[0]["text"] is None
    assert documents[0]["error"] is not None


# --- PDF support (V2) ---

def test_extract_pdf_text_matches_known_content():
    text = extract_pdf_text(FIXTURES_DIR / "simple_invoice.pdf")

    assert "ABC Supplies" in text
    assert "1,847.29" in text


def test_read_documents_reads_pdf_fixtures():
    documents = read_documents(FIXTURES_DIR)
    by_name = {doc["filename"]: doc for doc in documents}

    for filename in ("simple_invoice.pdf", "messy_invoice.pdf", "receipt.pdf", "statement.pdf"):
        assert by_name[filename]["type"] == "PDF"
        assert by_name[filename]["error"] is None
        assert by_name[filename]["text"]


def test_read_documents_flags_pdf_with_no_extractable_text():
    documents = read_documents(FIXTURES_DIR)
    by_name = {doc["filename"]: doc for doc in documents}

    blank = by_name["blank_scanned.pdf"]
    assert blank["type"] == "PDF"
    assert blank["text"] is None
    assert blank["error"] == "No extractable text found in file"


def test_read_documents_handles_txt_and_pdf_together():
    documents = read_documents(FIXTURES_DIR)
    types_by_name = {doc["filename"]: doc["type"] for doc in documents}

    assert types_by_name["simple_invoice.txt"] == "TXT"
    assert types_by_name["simple_invoice.pdf"] == "PDF"


# --- validate_expense_data ---
#
# V2 note: the schema grew from {date, amount} to {document_type, vendor,
# date, amount}, so every "rejects invalid X" test below now supplies valid
# values for the other three fields to isolate the field under test —
# otherwise it would trivially pass on "missing required fields" without
# actually exercising the validation rule it's named for.

def valid_data(**overrides):
    data = {"document_type": "invoice", "vendor": "ABC Supplies", "date": "2026-08-18", "amount": 1847.29}
    data.update(overrides)
    return data


def test_validate_accepts_valid_data():
    assert validate_expense_data(valid_data()) is None


def test_validate_rejects_none():
    assert validate_expense_data(None) is not None


def test_validate_rejects_missing_fields():
    assert validate_expense_data({"date": "2026-08-18"}) is not None


def test_validate_rejects_invalid_document_type():
    assert validate_expense_data(valid_data(document_type="banana")) is not None


def test_validate_rejects_missing_vendor():
    assert validate_expense_data(valid_data(vendor="")) is not None
    assert validate_expense_data(valid_data(vendor=None)) is not None


def test_validate_rejects_invalid_date():
    assert validate_expense_data(valid_data(date="not-a-date")) is not None


def test_validate_rejects_null_date():
    assert validate_expense_data(valid_data(date=None)) is not None


def test_validate_rejects_non_numeric_amount():
    assert validate_expense_data(valid_data(amount="a lot")) is not None


def test_validate_rejects_null_amount():
    assert validate_expense_data(valid_data(amount=None)) is not None


# --- extract_expense_data ---

def test_extract_parses_valid_json_response():
    client = FakeClient('{"date": "2026-08-18", "amount": 1847.29}')

    result = extract_expense_data("some document text", client)

    assert result == {"date": "2026-08-18", "amount": 1847.29}


def test_extract_returns_none_for_unparsable_response():
    client = FakeClient("not valid json")

    result = extract_expense_data("some document text", client)

    assert result is None


def test_extract_response_contains_v2_schema_fields():
    canned = {"document_type": "invoice", "vendor": "ABC Supplies", "date": "2026-08-18", "amount": 1847.29}
    client = FakeClient(json.dumps(canned))

    result = extract_expense_data("some document text", client)

    assert set(result.keys()) == {"document_type", "vendor", "date", "amount"}
    assert result == canned


# --- write_results ---
#
# V3 note: the schema grew again, from 5 columns to 8
# (email_sender/email_subject/email_received_at, added in Phase 4 for
# Gmail-sourced documents). write_results() uses row.get(column, "") so a
# result dict without those keys - e.g. a plain V2 document processed by
# hand, or a row read back from a CSV written before this change - still
# writes fine, just with blank values for the new columns. The test below
# covers both cases: one full row with email metadata, one without.

def test_write_results_creates_expected_csv(tmp_path):
    output_path = tmp_path / "output" / "expenses.csv"
    results = [
        {
            "filename": "invoice_001.txt",
            "document_type": "invoice",
            "vendor": "ABC Supplies",
            "date": "2026-08-18",
            "amount": 1847.29,
            "email_sender": "billing@example.com",
            "email_subject": "Invoice #1",
            "email_received_at": "2026-08-18 09:00:00 UTC",
        },
        {
            # No email_* keys at all - simulates a plain V2 document.
            "filename": "receipt_001.txt",
            "document_type": "receipt",
            "vendor": "Joe's Hardware",
            "date": "2026-08-16",
            "amount": 42.5,
        },
    ]

    write_results(results, output_path)

    with output_path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))

    assert rows[0] == [
        "filename", "document_type", "vendor", "date", "amount",
        "email_sender", "email_subject", "email_received_at",
    ]
    assert rows[1] == [
        "invoice_001.txt", "invoice", "ABC Supplies", "2026-08-18", "1847.29",
        "billing@example.com", "Invoice #1", "2026-08-18 09:00:00 UTC",
    ]
    assert rows[2] == ["receipt_001.txt", "receipt", "Joe's Hardware", "2026-08-16", "42.5", "", "", ""]


def test_write_results_handles_empty_list(tmp_path):
    output_path = tmp_path / "expenses.csv"

    write_results([], output_path)

    with output_path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))

    assert rows == [[
        "filename", "document_type", "vendor", "date", "amount",
        "email_sender", "email_subject", "email_received_at",
    ]]


# --- main() integration (duplicate protection, error handling) ---
#
# main() takes optional inbox_dir/output_path/client parameters (defaulting
# to the real ones used at runtime) specifically so it can be driven here
# against tmp_path with a fake client, instead of touching data/ or the
# live Gemini API.

VALID_RESPONSE = json.dumps(
    {"document_type": "invoice", "vendor": "ABC Supplies", "date": "2026-08-18", "amount": 1847.29}
)


def test_main_skips_duplicate_on_second_run(tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    output_path = tmp_path / "expenses.csv"
    (inbox / "doc.txt").write_text("Invoice from ABC Supplies dated August 18, 2026 for $1,847.29.", encoding="utf-8")

    m.main(inbox_dir=inbox, output_path=output_path, client=FakeClient(VALID_RESPONSE))
    m.main(inbox_dir=inbox, output_path=output_path, client=FakeClient(VALID_RESPONSE))

    with output_path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    assert len(rows) == 1
    assert rows[0]["filename"] == "doc.txt"


def test_main_continues_after_one_document_raises(tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    output_path = tmp_path / "expenses.csv"
    (inbox / "bad.txt").write_text("TRIGGER_ERROR this one should blow up", encoding="utf-8")
    (inbox / "good.txt").write_text("Invoice from ABC Supplies dated August 18, 2026 for $1,847.29.", encoding="utf-8")

    class RaisingModels:
        def generate_content(self, model, contents, config=None):
            if "TRIGGER_ERROR" in contents:
                raise RuntimeError("simulated API failure")
            return FakeResponse(VALID_RESPONSE)

    class RaisingClient:
        def __init__(self):
            self.models = RaisingModels()

    m.main(inbox_dir=inbox, output_path=output_path, client=RaisingClient())

    with output_path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    assert len(rows) == 1
    assert rows[0]["filename"] == "good.txt"


def test_main_attaches_email_metadata_only_to_matching_filenames(tmp_path):
    """email_metadata (V3/Phase 4) is optional and keyed by filename - a
    document with a matching entry gets it attached to its CSV row; a
    document processed in the same run with no entry (e.g. dropped into
    data/inbox/ by hand) just gets blank email columns, same as plain V2."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    output_path = tmp_path / "expenses.csv"
    (inbox / "from_email.txt").write_text(
        "Invoice from ABC Supplies dated August 18, 2026 for $1,847.29.", encoding="utf-8"
    )
    (inbox / "from_disk.txt").write_text(
        "Invoice from ABC Supplies dated August 18, 2026 for $1,847.29.", encoding="utf-8"
    )
    email_metadata = {
        "from_email.txt": {
            "email_sender": "billing@example.com",
            "email_subject": "Invoice #1",
            "email_received_at": "2026-08-18 09:00:00 UTC",
        }
    }

    m.main(
        inbox_dir=inbox,
        output_path=output_path,
        client=FakeClient(VALID_RESPONSE),
        email_metadata=email_metadata,
    )

    with output_path.open(newline="", encoding="utf-8") as f:
        rows = {row["filename"]: row for row in csv.DictReader(f)}

    assert rows["from_email.txt"]["email_sender"] == "billing@example.com"
    assert rows["from_email.txt"]["email_subject"] == "Invoice #1"
    assert rows["from_email.txt"]["email_received_at"] == "2026-08-18 09:00:00 UTC"

    assert rows["from_disk.txt"]["email_sender"] == ""
    assert rows["from_disk.txt"]["email_subject"] == ""
    assert rows["from_disk.txt"]["email_received_at"] == ""
