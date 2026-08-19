import base64

import pytest

import gmail_client as gc


# --- fakes: duck-type just the Gmail API chain the code actually calls ---

class FakeExecutable:
    """Wraps a canned response so .execute() works like the real API."""

    def __init__(self, data):
        self._data = data

    def execute(self):
        return self._data


class FakeAttachmentsResource:
    def __init__(self, attachments_by_key=None):
        self._attachments_by_key = attachments_by_key or {}

    def get(self, userId, messageId, id):
        assert userId == "me"
        raw_bytes = self._attachments_by_key[(messageId, id)]
        encoded = base64.urlsafe_b64encode(raw_bytes).decode()
        return FakeExecutable({"size": len(raw_bytes), "data": encoded})


class FakeMessagesResource:
    def __init__(self, list_response=None, messages_by_id=None, attachments_by_key=None):
        self._list_response = list_response or {}
        self._messages_by_id = messages_by_id or {}
        self._attachments = FakeAttachmentsResource(attachments_by_key)

    def list(self, userId, q=None, maxResults=None):
        assert userId == "me"
        self.last_query = q
        return FakeExecutable(self._list_response)

    def get(self, userId, id, format=None):
        assert userId == "me"
        return FakeExecutable(self._messages_by_id[id])

    def attachments(self):
        return self._attachments


class FakeUsersResource:
    def __init__(self, profile=None, list_response=None, messages_by_id=None, attachments_by_key=None):
        self._profile = profile or {}
        self._messages = FakeMessagesResource(list_response, messages_by_id, attachments_by_key)

    def getProfile(self, userId):
        assert userId == "me"
        return FakeExecutable(self._profile)

    def messages(self):
        return self._messages


class FakeGmailService:
    def __init__(self, profile=None, list_response=None, messages_by_id=None, attachments_by_key=None):
        self._users = FakeUsersResource(profile, list_response, messages_by_id, attachments_by_key)

    def users(self):
        return self._users


# --- get_account_summary / get_gmail_service (Phase 1) ---

def test_get_account_summary_returns_email_and_message_count():
    fake_service = FakeGmailService(profile={"emailAddress": "test@example.com", "messagesTotal": 42})

    summary = gc.get_account_summary(fake_service)

    assert summary == {"email_address": "test@example.com", "messages_total": 42}


def test_get_gmail_service_raises_clear_error_without_credentials(tmp_path):
    missing_credentials = tmp_path / "credentials.json"
    missing_token = tmp_path / "token.json"

    with pytest.raises(FileNotFoundError):
        gc.get_gmail_service(credentials_path=missing_credentials, token_path=missing_token)


# --- email discovery (Phase 2) ---
#
# Real Gmail messages are commonly nested (e.g. a multipart/alternative
# body alongside separate attachment parts), so the fake message below
# mirrors that shape rather than a flat parts list.

MESSAGE_WITH_MIXED_ATTACHMENTS = {
    "id": "msg1",
    "internalDate": "0",  # 1970-01-01 00:00:00 UTC - easy to assert on
    "payload": {
        "headers": [
            {"name": "From", "value": "billing@example.com"},
            {"name": "Subject", "value": "Invoice #48291"},
        ],
        "parts": [
            {
                "mimeType": "multipart/alternative",
                "filename": "",
                "parts": [
                    {"mimeType": "text/plain", "filename": "", "body": {"size": 10}},
                    {"mimeType": "text/html", "filename": "", "body": {"size": 20}},
                ],
            },
            {
                "mimeType": "application/pdf",
                "filename": "invoice_48291.pdf",
                "body": {"attachmentId": "att-pdf-1", "size": 12345},
            },
            {
                "mimeType": "text/plain",
                "filename": "notes.txt",
                "body": {"attachmentId": "att-txt-1", "size": 500},
            },
            {
                "mimeType": "image/jpeg",
                "filename": "photo.jpg",
                "body": {"attachmentId": "att-jpg-1", "size": 99999},
            },
        ],
    },
}

MESSAGE_WITH_ONLY_UNSUPPORTED_ATTACHMENT = {
    "id": "msg2",
    "internalDate": "0",
    "payload": {
        "headers": [
            {"name": "From", "value": "someone@example.com"},
            {"name": "Subject", "value": "My resume"},
        ],
        "parts": [
            {
                "mimeType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "filename": "resume.docx",
                "body": {"attachmentId": "att-docx-1"},
            }
        ],
    },
}


def test_find_supported_attachments_filters_and_collects_metadata():
    service = FakeGmailService(
        list_response={"messages": [{"id": "msg1"}, {"id": "msg2"}]},
        messages_by_id={"msg1": MESSAGE_WITH_MIXED_ATTACHMENTS, "msg2": MESSAGE_WITH_ONLY_UNSUPPORTED_ATTACHMENT},
    )

    found = gc.find_supported_attachments(service)

    # Only the .pdf and .txt attachments from msg1 - the .jpg is ignored,
    # and msg2 (docx only) contributes nothing at all.
    assert len(found) == 2
    filenames = {entry["filename"] for entry in found}
    assert filenames == {"invoice_48291.pdf", "notes.txt"}

    pdf_entry = next(e for e in found if e["filename"] == "invoice_48291.pdf")
    assert pdf_entry["message_id"] == "msg1"
    assert pdf_entry["attachment_id"] == "att-pdf-1"
    assert pdf_entry["email_sender"] == "billing@example.com"
    assert pdf_entry["email_subject"] == "Invoice #48291"
    assert pdf_entry["email_received_at"] == "1970-01-01 00:00:00 UTC"


def test_find_supported_attachments_returns_empty_list_when_nothing_supported():
    service = FakeGmailService(
        list_response={"messages": [{"id": "msg2"}]},
        messages_by_id={"msg2": MESSAGE_WITH_ONLY_UNSUPPORTED_ATTACHMENT},
    )

    found = gc.find_supported_attachments(service)

    assert found == []


def test_find_supported_attachments_uses_custom_query_when_given():
    """A caller can narrow the Gmail search (e.g. to a specific subject) -
    useful for a first live test so it doesn't also pick up unrelated real
    emails already sitting in the inbox."""
    service = FakeGmailService(list_response={"messages": []})

    gc.find_supported_attachments(service, query='subject:"V3 Test Invoice"')

    assert service.users().messages().last_query == 'subject:"V3 Test Invoice"'


def test_parse_received_at_converts_epoch_ms_to_readable_utc_string():
    assert gc.parse_received_at("0") == "1970-01-01 00:00:00 UTC"


def test_get_header_value_is_case_insensitive():
    headers = [{"name": "Subject", "value": "Hello"}]

    assert gc.get_header_value(headers, "subject") == "Hello"
    assert gc.get_header_value(headers, "MISSING") is None


# --- attachment download (Phase 3) ---

def test_download_attachment_decodes_base64_data():
    raw_bytes = b"Invoice from ABC Supplies dated August 18, 2026 for $1,847.29."
    service = FakeGmailService(attachments_by_key={("msg1", "att1"): raw_bytes})

    result = gc.download_attachment(service, message_id="msg1", attachment_id="att1")

    assert result == raw_bytes


def test_download_attachments_writes_files_into_inbox_dir(tmp_path):
    inbox_dir = tmp_path / "inbox"
    pdf_bytes = b"fake pdf content"
    txt_bytes = b"fake txt content"
    service = FakeGmailService(
        attachments_by_key={("msg1", "att-pdf"): pdf_bytes, ("msg1", "att-txt"): txt_bytes}
    )
    attachments = [
        {"message_id": "msg1", "attachment_id": "att-pdf", "filename": "invoice.pdf"},
        {"message_id": "msg1", "attachment_id": "att-txt", "filename": "notes.txt"},
    ]

    downloaded = gc.download_attachments(service, attachments, inbox_dir=inbox_dir)

    assert (inbox_dir / "invoice.pdf").read_bytes() == pdf_bytes
    assert (inbox_dir / "notes.txt").read_bytes() == txt_bytes
    assert all(entry["error"] is None for entry in downloaded)
    assert downloaded[0]["downloaded_path"] == str(inbox_dir / "invoice.pdf")


def test_download_attachments_continues_after_one_failure(tmp_path):
    inbox_dir = tmp_path / "inbox"
    good_bytes = b"this one works"
    service = FakeGmailService(attachments_by_key={("msg1", "att-good"): good_bytes})
    attachments = [
        {"message_id": "msg1", "attachment_id": "att-missing", "filename": "broken.txt"},
        {"message_id": "msg1", "attachment_id": "att-good", "filename": "fine.txt"},
    ]

    downloaded = gc.download_attachments(service, attachments, inbox_dir=inbox_dir)

    broken, fine = downloaded
    assert broken["error"] is not None
    assert broken["downloaded_path"] is None
    assert not (inbox_dir / "broken.txt").exists()

    assert fine["error"] is None
    assert (inbox_dir / "fine.txt").read_bytes() == good_bytes


# --- duplicate attachment protection (Phase 5) ---

def test_make_attachment_key_combines_message_and_attachment_id():
    assert gc.make_attachment_key("msg1", "att1") == "msg1:att1"


def test_load_processed_attachments_returns_empty_set_when_no_state_file(tmp_path):
    state_path = tmp_path / "gmail_state.json"

    assert gc.load_processed_attachments(state_path) == set()


def test_save_then_load_processed_attachments_round_trips(tmp_path):
    state_path = tmp_path / "gmail_state.json"
    keys = {"msg1:att1", "msg2:att2"}

    gc.save_processed_attachments(keys, state_path)

    assert gc.load_processed_attachments(state_path) == keys


def test_filter_new_attachments_removes_already_processed_entries():
    attachments = [
        {"message_id": "msg1", "attachment_id": "att1", "filename": "seen.txt"},
        {"message_id": "msg2", "attachment_id": "att2", "filename": "new.txt"},
    ]
    processed_keys = {"msg1:att1"}

    new_attachments = gc.filter_new_attachments(attachments, processed_keys)

    assert len(new_attachments) == 1
    assert new_attachments[0]["filename"] == "new.txt"
