"""Integration test for the Phase 3 flow:
Gmail -> attachment download -> data/inbox/ -> existing V2 processor.

Everything is mocked: a fake Gmail service (no network/credentials) and a
fake Gemini client (no API calls/quota), matching the spec's explicit
requirement that automated tests never touch live Gmail or Gemini.
"""

import base64
import csv
import json

import fetch_email as fe

# --- fakes: Gmail side (small local copy, mirrors tests/test_gmail_client.py) ---


class FakeExecutable:
    def __init__(self, data):
        self._data = data

    def execute(self):
        return self._data


class FakeAttachmentsResource:
    def __init__(self, attachments_by_key):
        self._attachments_by_key = attachments_by_key
        self.call_count = 0

    def get(self, userId, messageId, id):
        self.call_count += 1
        raw_bytes = self._attachments_by_key[(messageId, id)]
        encoded = base64.urlsafe_b64encode(raw_bytes).decode()
        return FakeExecutable({"size": len(raw_bytes), "data": encoded})


class FakeMessagesResource:
    def __init__(self, list_response, messages_by_id, attachments_by_key):
        self._list_response = list_response
        self._messages_by_id = messages_by_id
        self._attachments = FakeAttachmentsResource(attachments_by_key)

    def list(self, userId, q=None, maxResults=None):
        return FakeExecutable(self._list_response)

    def get(self, userId, id, format=None):
        return FakeExecutable(self._messages_by_id[id])

    def attachments(self):
        return self._attachments


class FakeUsersResource:
    def __init__(self, list_response, messages_by_id, attachments_by_key):
        self._messages = FakeMessagesResource(list_response, messages_by_id, attachments_by_key)

    def messages(self):
        return self._messages


class FakeGmailService:
    def __init__(self, list_response, messages_by_id, attachments_by_key):
        self._users = FakeUsersResource(list_response, messages_by_id, attachments_by_key)

    def users(self):
        return self._users


# --- fakes: Gemini side (same shape as tests/test_main.py's FakeClient) ---


class FakeGeminiResponse:
    def __init__(self, text):
        self.text = text


class FakeGeminiModels:
    def __init__(self, response_text):
        self._response_text = response_text
        self.call_count = 0

    def generate_content(self, model, contents, config=None):
        self.call_count += 1
        return FakeGeminiResponse(self._response_text)


class FakeGeminiClient:
    def __init__(self, response_text):
        self.models = FakeGeminiModels(response_text)


# V4: document_type/vendor/date/amount/category/confidence are all
# required by validate_expense_data() now, so the canned Gemini response
# has to include category/confidence or every "successful" extraction in
# this file would start failing validation.
VALID_GEMINI_RESPONSE = json.dumps(
    {
        "document_type": "invoice",
        "vendor": "ABC Supplies",
        "date": "2026-08-18",
        "amount": 1847.29,
        "category": "Software",
        "confidence": 0.95,
    }
)

MESSAGE_WITH_ONE_TXT_ATTACHMENT = {
    "id": "msg1",
    "internalDate": "0",
    "payload": {
        "headers": [
            {"name": "From", "value": "billing@example.com"},
            {"name": "Subject", "value": "Invoice #1"},
        ],
        "parts": [
            {"mimeType": "text/plain", "filename": "invoice.txt", "body": {"attachmentId": "att1", "size": 100}},
        ],
    },
}


def test_fetch_and_process_downloads_attachment_and_runs_v2_pipeline(tmp_path):
    inbox_dir = tmp_path / "inbox"
    output_path = tmp_path / "expenses.csv"
    state_path = tmp_path / "gmail_state.json"
    txt_bytes = b"Invoice from ABC Supplies dated August 18, 2026 for $1,847.29."

    service = FakeGmailService(
        list_response={"messages": [{"id": "msg1"}]},
        messages_by_id={"msg1": MESSAGE_WITH_ONE_TXT_ATTACHMENT},
        attachments_by_key={("msg1", "att1"): txt_bytes},
    )
    gemini_client = FakeGeminiClient(VALID_GEMINI_RESPONSE)

    fe.fetch_and_process(
        service=service, inbox_dir=inbox_dir, output_path=output_path, client=gemini_client, state_path=state_path
    )

    # the attachment was downloaded into the inbox with its Gmail filename
    assert (inbox_dir / "invoice.txt").read_bytes() == txt_bytes

    # ...and the existing, unmodified V2 pipeline actually processed it
    with output_path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    assert len(rows) == 1
    assert rows[0]["filename"] == "invoice.txt"
    assert rows[0]["vendor"] == "ABC Supplies"
    assert rows[0]["amount"] == "1847.29"

    # ...and (V4 Phase 1) the new expense fields made it into the CSV too
    assert rows[0]["category"] == "Software"
    assert rows[0]["confidence"] == "0.95"

    # ...and (V3 Phase 4) the email metadata rode along into the CSV row
    assert rows[0]["email_sender"] == "billing@example.com"
    assert rows[0]["email_subject"] == "Invoice #1"
    assert rows[0]["email_received_at"] == "1970-01-01 00:00:00 UTC"


def test_fetch_and_process_skips_already_downloaded_attachment_on_second_run(tmp_path):
    """Phase 5: the same email/attachment being found again on a later run
    (e.g. it's still sitting in the inbox) should not be re-downloaded,
    not be re-sent to Gemini, and not create a duplicate CSV row."""
    inbox_dir = tmp_path / "inbox"
    output_path = tmp_path / "expenses.csv"
    state_path = tmp_path / "gmail_state.json"
    txt_bytes = b"Invoice from ABC Supplies dated August 18, 2026 for $1,847.29."

    service = FakeGmailService(
        list_response={"messages": [{"id": "msg1"}]},
        messages_by_id={"msg1": MESSAGE_WITH_ONE_TXT_ATTACHMENT},
        attachments_by_key={("msg1", "att1"): txt_bytes},
    )
    gemini_client = FakeGeminiClient(VALID_GEMINI_RESPONSE)

    # Run 1: downloads and processes the attachment.
    fe.fetch_and_process(
        service=service, inbox_dir=inbox_dir, output_path=output_path, client=gemini_client, state_path=state_path
    )

    attachments_resource = service.users().messages().attachments()
    assert attachments_resource.call_count == 1
    assert gemini_client.models.call_count == 1

    # Run 2: Gmail still reports the same email/attachment (nothing
    # deleted it) - it should be recognized as already-downloaded and
    # skipped before any download or Gemini call happens.
    fe.fetch_and_process(
        service=service, inbox_dir=inbox_dir, output_path=output_path, client=gemini_client, state_path=state_path
    )

    assert attachments_resource.call_count == 1, "attachment should not have been re-downloaded"
    assert gemini_client.models.call_count == 1, "Gemini should not have been called again"

    with output_path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1, "no duplicate CSV record should have been created"
