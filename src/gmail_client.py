"""Gmail API access for V3 email intake (built out phase by phase).

This module only knows how to talk to Gmail -- it has no knowledge of
Gemini, document extraction, validation, or CSV output. See src/main.py
for the document-processing pipeline this eventually feeds into.
"""

import base64
import json
from datetime import datetime, timezone
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

# Read-only is intentional: V3 only ever needs to read messages and
# download attachments, never send, delete, label, or modify anything.
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]

CREDENTIALS_PATH = Path("credentials.json")
TOKEN_PATH = Path("token.json")

# Same formats V2 already knows how to process - nothing else is downloaded.
SUPPORTED_ATTACHMENT_EXTENSIONS = (".pdf", ".txt")

# Deliberately the same folder V2 already reads from - this module never
# imports main.py, it just drops files where main.py already looks.
INBOX_DIR = Path("data/inbox")

# Local JSON file tracking which Gmail message/attachment pairs have
# already been downloaded, so re-checking the inbox later doesn't
# re-download (and re-spend a Gemini call on) the same attachment. Plain
# JSON is enough here - explicitly no database, per the V3 spec.
STATE_PATH = Path("gmail_state.json")


def get_gmail_service(credentials_path: Path = CREDENTIALS_PATH, token_path: Path = TOKEN_PATH):
    """Authenticate with Gmail and return an API service object.

    On first run this opens a browser for the user to sign in and consent.
    The resulting token is cached in token_path and reused (and silently
    refreshed) on later runs, so the browser step normally only happens once.
    """
    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not credentials_path.exists():
                raise FileNotFoundError(
                    f"Gmail credentials not found at {credentials_path}. "
                    "See the 'Gmail Setup' section in README.md for how to "
                    "download credentials.json from Google Cloud Console."
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), SCOPES)
            creds = flow.run_local_server(port=0)

        token_path.write_text(creds.to_json(), encoding="utf-8")

    return build("gmail", "v1", credentials=creds)


def get_account_summary(service) -> dict:
    """Return basic info confirming the connection can access the inbox."""
    profile = service.users().getProfile(userId="me").execute()
    return {
        "email_address": profile.get("emailAddress"),
        "messages_total": profile.get("messagesTotal"),
    }


def iter_message_parts(payload: dict):
    """Yield every part in a (possibly nested) Gmail message payload.

    Gmail messages are often multipart-within-multipart (e.g. a
    text/plain + text/html body alongside one or more attachments), so
    this walks the tree instead of assuming a flat list.
    """
    for part in payload.get("parts") or []:
        yield part
        yield from iter_message_parts(part)


def get_header_value(headers: list[dict], name: str) -> str | None:
    """Look up a header (e.g. "From", "Subject") by name, case-insensitively."""
    for header in headers:
        if header.get("name", "").lower() == name.lower():
            return header.get("value")
    return None


def parse_received_at(internal_date_ms: str) -> str:
    """Convert Gmail's internalDate (epoch milliseconds, as a string) into
    a readable UTC timestamp string."""
    dt = datetime.fromtimestamp(int(internal_date_ms) / 1000, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC")


def find_supported_attachments(service, max_results: int = 25, query: str = "has:attachment") -> list[dict]:
    """Find Gmail messages with supported (.pdf/.txt) attachments.

    Nothing is downloaded here - this only identifies what's available and
    collects the metadata needed to download it later (Phase 3). Returns
    one entry per supported attachment (a message with two matching
    attachments produces two entries); unsupported attachments (e.g.
    .jpg, .docx) are ignored, and a message with no supported attachments
    contributes nothing even if Gmail's own search matched it.

    query uses Gmail's own search syntax and defaults to "has:attachment".
    Narrowing it (e.g. to a specific subject) is useful for a first live
    test, so it doesn't also pick up unrelated real emails in the inbox.
    """
    response = service.users().messages().list(userId="me", q=query, maxResults=max_results).execute()
    message_stubs = response.get("messages", [])

    found = []
    for stub in message_stubs:
        message = service.users().messages().get(userId="me", id=stub["id"], format="full").execute()
        payload = message.get("payload", {})
        headers = payload.get("headers", [])
        sender = get_header_value(headers, "From")
        subject = get_header_value(headers, "Subject")
        received_at = parse_received_at(message.get("internalDate", "0"))

        for part in iter_message_parts(payload):
            filename = part.get("filename") or ""
            if not filename.lower().endswith(SUPPORTED_ATTACHMENT_EXTENSIONS):
                continue
            attachment_id = part.get("body", {}).get("attachmentId")
            if not attachment_id:
                continue

            found.append(
                {
                    "message_id": stub["id"],
                    "attachment_id": attachment_id,
                    "filename": filename,
                    "email_sender": sender,
                    "email_subject": subject,
                    "email_received_at": received_at,
                }
            )

    return found


def download_attachment(service, message_id: str, attachment_id: str) -> bytes:
    """Fetch the raw bytes of one Gmail attachment."""
    attachment = (
        service.users().messages().attachments().get(userId="me", messageId=message_id, id=attachment_id).execute()
    )
    return base64.urlsafe_b64decode(attachment["data"])


def download_attachments(service, attachments: list[dict], inbox_dir: Path = INBOX_DIR) -> list[dict]:
    """Download each attachment found by find_supported_attachments() into
    inbox_dir, using the same filename Gmail reports.

    Returns the same entries, each with a "downloaded_path"/"error" added.
    This only writes files -- reading/extracting/validating them is left
    entirely to src/main.py's existing pipeline, unchanged.

    Note: if two different attachments share the same filename, the second
    download will overwrite the first (no collision handling yet).
    """
    inbox_dir.mkdir(parents=True, exist_ok=True)

    downloaded = []
    for entry in attachments:
        try:
            data = download_attachment(service, entry["message_id"], entry["attachment_id"])
        except Exception as exc:
            downloaded.append({**entry, "downloaded_path": None, "error": f"Could not download attachment: {exc}"})
            continue

        path = inbox_dir / entry["filename"]
        path.write_bytes(data)
        downloaded.append({**entry, "downloaded_path": str(path), "error": None})

    return downloaded


def make_attachment_key(message_id: str, attachment_id: str) -> str:
    """A single string identifying one specific Gmail attachment."""
    return f"{message_id}:{attachment_id}"


def load_processed_attachments(state_path: Path = STATE_PATH) -> set[str]:
    """Return the set of attachment keys downloaded in a previous run."""
    if not state_path.exists():
        return set()
    return set(json.loads(state_path.read_text(encoding="utf-8")))


def save_processed_attachments(processed_keys: set[str], state_path: Path = STATE_PATH) -> None:
    """Persist the set of processed attachment keys to a local JSON file."""
    state_path.write_text(json.dumps(sorted(processed_keys), indent=2), encoding="utf-8")


def filter_new_attachments(attachments: list[dict], processed_keys: set[str]) -> list[dict]:
    """Remove attachments whose message/attachment key is already processed."""
    return [
        entry
        for entry in attachments
        if make_attachment_key(entry["message_id"], entry["attachment_id"]) not in processed_keys
    ]


def main() -> None:
    service = get_gmail_service()
    summary = get_account_summary(service)
    print(f"Connected to Gmail as: {summary['email_address']}")
    print(f"Total messages in mailbox: {summary['messages_total']}")


if __name__ == "__main__":
    main()
