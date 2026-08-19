"""V3 entry point: pull supported attachments from Gmail into data/inbox/,
then run the existing, unmodified V2 pipeline (src/main.py) on them.

This is the only module that imports both gmail_client.py and main.py --
neither of those ever import each other, so Gmail-specific code stays
completely decoupled from document processing, Gemini, validation, and
CSV output.
"""

import sys
from pathlib import Path

# Makes the plain "import gmail_client" / "import main" below resolve
# regardless of how this file is run. `python -m src.fetch_email` puts the
# project root on sys.path, not src/, so those bare imports fail without
# this - the same fix tests/conftest.py already applies for pytest.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from gmail_client import (
    INBOX_DIR,
    STATE_PATH,
    download_attachments,
    filter_new_attachments,
    find_supported_attachments,
    get_gmail_service,
    load_processed_attachments,
    make_attachment_key,
    save_processed_attachments,
)
from main import OUTPUT_PATH, main as process_inbox


def fetch_and_process(
    service=None,
    inbox_dir: Path = INBOX_DIR,
    output_path: Path = OUTPUT_PATH,
    client=None,
    state_path: Path = STATE_PATH,
    query: str = "has:attachment",
) -> None:
    if service is None:
        service = get_gmail_service()

    print("Checking Gmail...")
    found = find_supported_attachments(service, query=query)

    processed_keys = load_processed_attachments(state_path)
    new_attachments = filter_new_attachments(found, processed_keys)
    already_seen = len(found) - len(new_attachments)

    print(f"\nFound {len(found)} email(s) with supported attachment(s).")
    if already_seen:
        print(f"{already_seen} already downloaded in a previous run - skipping.")

    downloaded = download_attachments(service, new_attachments, inbox_dir=inbox_dir)

    # Only successfully-downloaded attachments get their email metadata
    # attached to the eventual CSV row, and only they get marked as
    # processed - a failed download should be retried on the next run,
    # not silently skipped forever.
    email_metadata = {}
    for entry in downloaded:
        print(f"\nEmail:")
        print(f"  From: {entry['email_sender']}")
        print(f"  Subject: {entry['email_subject']}")
        print(f"\n  Attachment: {entry['filename']}")
        if entry["error"]:
            print(f"  ✗ {entry['error']}")
        else:
            print("  ✓ Downloaded")
            email_metadata[entry["filename"]] = {
                "email_sender": entry["email_sender"],
                "email_subject": entry["email_subject"],
                "email_received_at": entry["email_received_at"],
            }
            processed_keys.add(make_attachment_key(entry["message_id"], entry["attachment_id"]))

    save_processed_attachments(processed_keys, state_path)

    print()
    process_inbox(inbox_dir=inbox_dir, output_path=output_path, client=client, email_metadata=email_metadata)


if __name__ == "__main__":
    fetch_and_process()
