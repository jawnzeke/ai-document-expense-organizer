from pathlib import Path
import csv
import json

import main as m
from main import (
    extract_expense_data,
    extract_pdf_text,
    find_duplicate_expense,
    is_duplicate_expense,
    needs_review,
    read_documents,
    validate_expense_data,
    write_results,
)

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
# values for the other fields to isolate the field under test — otherwise
# it would trivially pass on "missing required fields" without actually
# exercising the validation rule it's named for.
#
# V4 note: the schema grew again with category/confidence (required) and
# currency/invoice_number/description (optional). valid_data() deliberately
# omits the three optional fields, so the existing
# test_validate_accepts_valid_data below now also doubles as proof that a
# response missing them is still valid.

def valid_data(**overrides):
    data = {
        "document_type": "invoice",
        "vendor": "ABC Supplies",
        "date": "2026-08-18",
        "amount": 1847.29,
        "category": "Software",
        "confidence": 0.95,
    }
    data.update(overrides)
    return data


def test_validate_accepts_valid_data():
    # Also demonstrates: a response missing the optional fields
    # (currency/invoice_number/description) is still valid.
    assert validate_expense_data(valid_data()) is None


def test_validate_accepts_complete_v4_expense():
    complete = valid_data(currency="USD", invoice_number="INV-1001", description="Cloud hosting")
    assert validate_expense_data(complete) is None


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


def test_validate_rejects_invalid_category():
    assert validate_expense_data(valid_data(category="Snacks")) is not None
    assert validate_expense_data(valid_data(category=None)) is not None


def test_validate_rejects_invalid_confidence():
    assert validate_expense_data(valid_data(confidence="high")) is not None
    assert validate_expense_data(valid_data(confidence=None)) is not None
    assert validate_expense_data(valid_data(confidence=1.5)) is not None
    assert validate_expense_data(valid_data(confidence=-0.1)) is not None


# --- needs_review (V4 Phase 3) ---
#
# A confidence in this range is already *valid* (validate_expense_data
# accepts it) - needs_review() is a separate, later classification of
# "trust this outright" vs "flag it for a human to check."

def test_needs_review_true_for_low_confidence():
    assert needs_review(0.3) is True


def test_needs_review_false_for_high_confidence():
    assert needs_review(0.95) is False


def test_needs_review_false_at_threshold_boundary():
    # Exactly at the threshold counts as acceptable, not low - < not <=.
    assert needs_review(m.REVIEW_CONFIDENCE_THRESHOLD) is False
    assert needs_review(m.REVIEW_CONFIDENCE_THRESHOLD - 0.01) is True


# --- is_duplicate_expense / find_duplicate_expense (V4 Phase 4) ---
#
# This is a second, independent duplicate-detection layer on top of the
# existing filename-based (V2) and Gmail-ID-based (V3) checks - it catches
# the same real-world expense arriving under two different filenames.
# Matching is deliberately exact, not fuzzy: vendor/date/amount always
# have to match, and invoice_number is only used to further narrow the
# match when *both* sides have one - which is what lets two genuinely
# different expenses that happen to share vendor/date/amount be told
# apart when they have different invoice numbers.

def expense(**overrides):
    data = {"vendor": "ABC Supplies", "date": "2026-08-18", "amount": 1847.29, "invoice_number": None}
    data.update(overrides)
    return data


def test_is_duplicate_expense_true_for_identical_vendor_date_amount():
    assert is_duplicate_expense(expense(), expense()) is True


def test_is_duplicate_expense_false_for_different_vendor():
    assert is_duplicate_expense(expense(), expense(vendor="XYZ Services")) is False


def test_is_duplicate_expense_false_for_different_date():
    assert is_duplicate_expense(expense(), expense(date="2026-08-19")) is False


def test_is_duplicate_expense_false_for_different_amount():
    assert is_duplicate_expense(expense(), expense(amount=99.99)) is False


def test_is_duplicate_expense_vendor_match_is_case_and_whitespace_insensitive():
    assert is_duplicate_expense(expense(), expense(vendor="  abc supplies  ")) is True


def test_is_duplicate_expense_true_when_invoice_numbers_match():
    a = expense(invoice_number="INV-1001")
    b = expense(invoice_number="inv-1001")  # case-insensitive
    assert is_duplicate_expense(a, b) is True


def test_is_duplicate_expense_false_when_invoice_numbers_differ():
    # Same vendor/date/amount, but different invoice numbers - the spec's
    # "legitimate similar-but-different expenses" case: two real, distinct
    # expenses that happen to share vendor/date/amount must NOT be
    # incorrectly discarded as duplicates.
    a = expense(invoice_number="INV-1001")
    b = expense(invoice_number="INV-1002")
    assert is_duplicate_expense(a, b) is False


def test_is_duplicate_expense_falls_back_to_vendor_date_amount_when_invoice_number_missing_on_one_side():
    a = expense(invoice_number="INV-1001")
    b = expense(invoice_number=None)
    assert is_duplicate_expense(a, b) is True


def test_find_duplicate_expense_returns_matching_row():
    existing_rows = [expense(vendor="Other Co"), expense(invoice_number="INV-1001")]
    match = find_duplicate_expense(expense(invoice_number="INV-1001"), existing_rows)
    assert match == existing_rows[1]


def test_find_duplicate_expense_returns_none_when_no_match():
    existing_rows = [expense(vendor="Other Co")]
    assert find_duplicate_expense(expense(), existing_rows) is None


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
# V3 note: the schema grew from 5 columns to 8
# (email_sender/email_subject/email_received_at, added in Phase 4 for
# Gmail-sourced documents).
# V4 note: the schema grew again, first to 13 columns
# (currency/invoice_number/description/category/confidence between amount
# and the email_* columns, Phase 1), then to 14 with review_status
# (Phase 3). write_results() uses row.get(column, "") so a result dict
# without some keys - e.g. a plain V2/V3 document, or a row read back from
# a CSV written before this change - still writes fine, just with blank
# values for the columns it doesn't have. The test below covers both
# cases: one full row with everything, one minimal row.

CSV_HEADER = [
    "filename", "document_type", "vendor", "date", "amount",
    "currency", "invoice_number", "description", "category", "confidence", "review_status",
    "email_sender", "email_subject", "email_received_at",
]


def test_write_results_creates_expected_csv(tmp_path):
    output_path = tmp_path / "output" / "expenses.csv"
    results = [
        {
            "filename": "invoice_001.txt",
            "document_type": "invoice",
            "vendor": "ABC Supplies",
            "date": "2026-08-18",
            "amount": 1847.29,
            "currency": "USD",
            "invoice_number": "INV-1001",
            "description": "Cloud hosting",
            "category": "Software",
            "confidence": 0.95,
            "review_status": "ok",
            "email_sender": "billing@example.com",
            "email_subject": "Invoice #1",
            "email_received_at": "2026-08-18 09:00:00 UTC",
        },
        {
            # Only the original V1 fields - simulates a minimal/plain
            # document with no V4 or V3 extras at all.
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

    assert rows[0] == CSV_HEADER
    assert rows[1] == [
        "invoice_001.txt", "invoice", "ABC Supplies", "2026-08-18", "1847.29",
        "USD", "INV-1001", "Cloud hosting", "Software", "0.95", "ok",
        "billing@example.com", "Invoice #1", "2026-08-18 09:00:00 UTC",
    ]
    assert rows[2] == [
        "receipt_001.txt", "receipt", "Joe's Hardware", "2026-08-16", "42.5",
        "", "", "", "", "", "",
        "", "", "",
    ]


def test_write_results_handles_empty_list(tmp_path):
    output_path = tmp_path / "expenses.csv"

    write_results([], output_path)

    with output_path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))

    assert rows == [CSV_HEADER]


# --- main() integration (duplicate protection, error handling) ---
#
# main() takes optional inbox_dir/output_path/client parameters (defaulting
# to the real ones used at runtime) specifically so it can be driven here
# against tmp_path with a fake client, instead of touching data/ or the
# live Gemini API.

VALID_RESPONSE = json.dumps(
    {
        "document_type": "invoice",
        "vendor": "ABC Supplies",
        "date": "2026-08-18",
        "amount": 1847.29,
        "category": "Software",
        "confidence": 0.95,
    }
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
    data/inbox/ by hand) just gets blank email columns, same as plain V2.

    V4 note: the two documents must be *different* expenses (distinct
    vendor/amount below), not just different filenames - otherwise
    Phase 4's expense-identity duplicate detection would correctly treat
    the second as a duplicate of the first and skip it entirely, which
    would break this test's actual point (email metadata is per-filename)."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    output_path = tmp_path / "expenses.csv"
    (inbox / "from_disk.txt").write_text(
        "Invoice from XYZ Services dated August 16, 2026 for $99.99.", encoding="utf-8"
    )
    (inbox / "from_email.txt").write_text(
        "Invoice from ABC Supplies dated August 18, 2026 for $1,847.29.", encoding="utf-8"
    )
    email_metadata = {
        "from_email.txt": {
            "email_sender": "billing@example.com",
            "email_subject": "Invoice #1",
            "email_received_at": "2026-08-18 09:00:00 UTC",
        }
    }
    # read_documents() sorts alphabetically, so from_disk.txt is sent first.
    responses = [
        json.dumps(
            {
                "document_type": "invoice", "vendor": "XYZ Services", "date": "2026-08-16",
                "amount": 99.99, "category": "Other", "confidence": 0.9,
            }
        ),
        VALID_RESPONSE,
    ]

    class SequentialModels:
        def generate_content(self, model, contents, config=None):
            return FakeResponse(responses.pop(0))

    class SequentialClient:
        def __init__(self):
            self.models = SequentialModels()

    m.main(
        inbox_dir=inbox,
        output_path=output_path,
        client=SequentialClient(),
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


# --- main() + confidence/review_status (V4 Phase 3) ---
#
# A low-confidence result is still valid data (validate_expense_data
# already accepts it - see test_validate_rejects_invalid_confidence above
# for the genuinely-invalid case) but shouldn't be trusted the same as a
# high-confidence one. It's still written to the CSV - just flagged.

def test_main_marks_low_confidence_as_needs_review(tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    output_path = tmp_path / "expenses.csv"
    (inbox / "doc.txt").write_text("Invoice from ABC Supplies dated August 18, 2026 for $1,847.29.", encoding="utf-8")
    low_confidence_response = json.dumps(
        {
            "document_type": "invoice",
            "vendor": "ABC Supplies",
            "date": "2026-08-18",
            "amount": 1847.29,
            "category": "Software",
            "confidence": 0.4,
        }
    )

    m.main(inbox_dir=inbox, output_path=output_path, client=FakeClient(low_confidence_response))

    with output_path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    # still written - low confidence isn't rejected, just flagged
    assert len(rows) == 1
    assert rows[0]["review_status"] == "needs_review"


def test_main_marks_high_confidence_as_ok(tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    output_path = tmp_path / "expenses.csv"
    (inbox / "doc.txt").write_text("Invoice from ABC Supplies dated August 18, 2026 for $1,847.29.", encoding="utf-8")

    m.main(inbox_dir=inbox, output_path=output_path, client=FakeClient(VALID_RESPONSE))

    with output_path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    assert rows[0]["review_status"] == "ok"


# --- main() + expense-identity duplicate detection (V4 Phase 4) ---

def test_main_skips_true_duplicate_expense_under_a_different_filename(tmp_path):
    """The same real-world expense, saved under two different filenames
    (e.g. downloaded twice with different names) - filename-based dedup
    alone wouldn't catch this since the filenames differ; expense-identity
    dedup should."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    output_path = tmp_path / "expenses.csv"
    (inbox / "invoice_copy_1.txt").write_text(
        "Invoice from ABC Supplies dated August 18, 2026 for $1,847.29.", encoding="utf-8"
    )
    (inbox / "invoice_copy_2.txt").write_text(
        "Invoice from ABC Supplies dated August 18, 2026 for $1,847.29.", encoding="utf-8"
    )

    m.main(inbox_dir=inbox, output_path=output_path, client=FakeClient(VALID_RESPONSE))

    with output_path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    assert len(rows) == 1
    assert rows[0]["filename"] == "invoice_copy_1.txt"  # processed first, alphabetically


def test_main_keeps_legitimate_similar_but_different_expenses(tmp_path):
    """Two real, distinct expenses that happen to share vendor/date/amount
    but have different invoice numbers must both be kept - this is the
    spec's explicit "avoid discarding legitimate expenses" scenario."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    output_path = tmp_path / "expenses.csv"
    (inbox / "receipt_a.txt").write_text("Receipt A", encoding="utf-8")
    (inbox / "receipt_b.txt").write_text("Receipt B", encoding="utf-8")

    responses = [
        json.dumps(
            {
                "document_type": "receipt", "vendor": "ABC Supplies", "date": "2026-08-18", "amount": 50.00,
                "invoice_number": "INV-1001", "category": "Office Supplies", "confidence": 0.9,
            }
        ),
        json.dumps(
            {
                "document_type": "receipt", "vendor": "ABC Supplies", "date": "2026-08-18", "amount": 50.00,
                "invoice_number": "INV-1002", "category": "Office Supplies", "confidence": 0.9,
            }
        ),
    ]

    class SequentialModels:
        def generate_content(self, model, contents, config=None):
            return FakeResponse(responses.pop(0))

    class SequentialClient:
        def __init__(self):
            self.models = SequentialModels()

    m.main(inbox_dir=inbox, output_path=output_path, client=SequentialClient())

    with output_path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    assert len(rows) == 2
    assert {row["invoice_number"] for row in rows} == {"INV-1001", "INV-1002"}


def test_main_detects_duplicate_against_existing_csv_across_separate_runs(tmp_path):
    """The duplicate check must also catch a match against rows already
    written on a *previous* run, not just within the same batch."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    output_path = tmp_path / "expenses.csv"
    (inbox / "invoice_001.txt").write_text(
        "Invoice from ABC Supplies dated August 18, 2026 for $1,847.29.", encoding="utf-8"
    )

    m.main(inbox_dir=inbox, output_path=output_path, client=FakeClient(VALID_RESPONSE))

    # A different file, same underlying expense, arrives on a later run.
    (inbox / "invoice_001_copy.txt").write_text(
        "Invoice from ABC Supplies dated August 18, 2026 for $1,847.29.", encoding="utf-8"
    )
    m.main(inbox_dir=inbox, output_path=output_path, client=FakeClient(VALID_RESPONSE))

    with output_path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    assert len(rows) == 1
