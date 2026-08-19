# AI Document Expense Organizer

A command-line tool that pulls business documents — from a Gmail inbox or
just dropped in by hand — extracts structured expense data from each one
using the Gemini API, validates the result, and appends everything that
passes validation to a CSV file.

## Why this exists

This is a portfolio project built to practice combining an LLM API with
plain Python, growing in four stages: reading files in more than one
format and prompting a model for structured output (V1/V2), automating
where the documents come from in the first place (V3), and then making
the extracted data itself richer and more trustworthy — more fields, a
controlled category list, a confidence-based review flag, and smarter
duplicate detection (V4) — all without rewriting the document-processing
logic that was already working. It's intentionally small in scope — see
[Limitations](#current-limitations) below.

**Note on provider:** the original spec for this project called for the
Claude API. Partway through development it was switched to the **Gemini
API** (`google-genai` SDK) instead — the workflow and code structure are
the same either way, just pointed at a different model provider.

## V1 → V2 → V3 → V4

- **V1** read `.txt` files only and extracted just a date and amount.
- **V2** added text-based **PDF** support, a richer extraction schema
  (`document_type`, `vendor`, `date`, `amount`), and filename-based
  duplicate protection.
- **V3** added **automated Gmail intake**: it finds emails with supported
  attachments, downloads them into `data/inbox/`, and hands them to the
  *exact same, unmodified* V2 pipeline. V2's own document processing
  (extraction, validation, CSV writing) never changed to make this happen
  — V3 is purely about getting documents in front of it. Two small,
  intentional additions to `src/main.py` made this possible: an optional
  `email_metadata` parameter on `main()`, and three new CSV columns.
  Everything else in `main.py` is exactly as V2 left it.
- **V4** made the extracted data itself richer and more trustworthy,
  without changing how documents get into the pipeline (Gmail intake and
  manual drop-in both still work exactly as V3 left them): five new
  fields (`currency`, `invoice_number`, `description`, `category`,
  `confidence`), a controlled category list, a `review_status` flag for
  low-confidence results instead of trusting every extraction equally,
  and a second, content-based duplicate check (vendor + date + amount +
  invoice number) on top of V2/V3's filename- and Gmail-ID-based checks.

## How the workflow works

```text
       Gmail inbox                      data/inbox/ (drop files by hand)
    (emails w/ .txt/.pdf                            |
     attachments)                                   |
            |                                        |
            v                                        |
   src/fetch_email.py                                |
   finds + downloads new                             |
   attachments into ---------> data/inbox/ <---------+
   data/inbox/                       |
                                      v
                     Python reads each .txt/.pdf file
                     (PDF text extracted with pypdf)
                                      |
                                      v
    Gemini extracts {document_type, vendor, date, amount, currency,
       invoice_number, description, category, confidence}
                                      |
                                      v
                          Python validates the result
                                      |
                                      v
                    Already in the CSV (by filename)? -> skip
                                      |
                                      v
              Same vendor+date+amount(+invoice #) already in CSV? -> skip
                                      |
                                      v
                Valid, new results -> appended to data/output/expenses.csv
                (+ email sender/subject/received-at, if it came from Gmail)
                (+ review_status: "ok" or "needs_review", if confidence < 0.7)
```

Each document is processed independently. If one document fails (bad
extraction, invalid data, an unreadable file, or a failed download), it's
reported and the rest of the batch still runs.

## Supported document types

The model classifies each document into one of a fixed set:

- `invoice`
- `receipt`
- `statement`
- `other` (used when a document doesn't clearly match the first three)

## Extracted fields

Required (a document missing any of these fails validation):

- `document_type` — one of the four types above
- `vendor` — the company or person who issued the document
- `date` — normalized to `YYYY-MM-DD`
- `amount` — a numeric dollar amount
- `category` — one of a controlled list (V4): `Software`, `Office Supplies`,
  `Fuel`, `Travel`, `Meals`, `Utilities`, `Equipment`, `Materials`,
  `Professional Services`, `Other`. The model must pick one of these — it
  can't invent its own category.
- `confidence` — a number from 0.0 to 1.0 for how confident the model is in
  the extraction overall (V4)

Optional (may be blank in the CSV if the document doesn't state them):

- `currency` — a 3-letter code (e.g. `USD`); assumed `USD` if not stated
- `invoice_number` — the invoice/receipt number, if present
- `description` — a short summary of what the expense was for

## Confidence & review status (V4)

A `confidence` value is required and validated (must be a number from 0.0
to 1.0 — anything else fails validation and isn't written to the CSV at
all). Among *valid* confidence scores, one below `0.7` isn't trusted
outright: the result is still written to the CSV, but its `review_status`
column is set to `needs_review` instead of `ok`, and the console output
flags it with `⚠` and a short explanation instead of `✓`. This is
deliberately not silent — a low-confidence extraction is a real result you
may want to double-check, not an error to hide or a value to quietly
accept as ground truth. There's no automated workflow around the flag yet
(no notifications, no separate review queue) — you just filter/sort the
CSV by `review_status` yourself.

The model's output is never trusted blindly — every required field is
validated before a result is written to the CSV. Line items, tax
breakdowns, addresses, account numbers, and similar details are
intentionally **not** extracted; that's out of scope for this version.

## PDF support and limitations

Text-based PDFs only — PDFs where the text can be selected and copied,
which is how most invoices and receipts generated by software (billing
systems, POS systems, etc.) are produced.

**Scanned or image-only PDFs are not supported.** Extracting text from a
scanned document requires OCR, which is out of scope for this project. If
a PDF has no extractable text, it's reported as a failed document
(`No extractable text found in file`) rather than silently skipped or
guessed at.

## Email metadata (V3)

A document downloaded from Gmail gets three extra columns attached to its
CSV row: `email_sender`, `email_subject`, `email_received_at`. A document
processed the V2 way — dropped into `data/inbox/` by hand — just gets
blank values for those columns; the CSV schema is the same either way.

## Duplicate handling

There are three independent layers of duplicate protection, at different
points in the pipeline:

1. **CSV/filename-based (V2):** the output CSV accumulates across runs
   (it does *not* get overwritten each time). Before processing a file,
   its filename is checked against what's already in `expenses.csv`. If
   it's already there, the file is skipped entirely — no extra Gemini API
   call is made — and reported as `⚠ Already processed — skipped`. This
   is filename-based, not content-based: renaming a file causes it to be
   reprocessed, and a *failed* document is retried on the next run (since
   it was never written, it isn't a duplicate yet).
2. **Gmail message/attachment-ID-based (V3):** separately, `fetch_email`
   tracks which Gmail attachments it has already downloaded, in a small
   local `gmail_state.json` file (not a database, per the project's own
   constraints). If the same email is still sitting in the inbox on a
   later run, its attachment is recognized and skipped *before* it's even
   downloaded — this is the correct layer to prevent wasted Gmail/Gemini
   calls, since two unrelated Gmail attachments could coincidentally share
   a filename, which the CSV-layer check alone couldn't distinguish.
3. **Expense-identity-based (V4):** the two layers above only catch a
   duplicate *file* — they don't catch the same real-world expense
   arriving under two different filenames (e.g. downloaded twice with
   different names, or the same receipt saved twice by hand). After a
   successful extraction, its `vendor` + `date` + `amount` are compared
   against every row already in the CSV (from this run or a previous
   one). A match is reported as `⚠ Duplicate expense — skipped (matches
   <filename>)` and not written. Matching is **exact, not fuzzy** — trivial
   case/whitespace differences in vendor name are ignored, but nothing
   more approximate than that. If **both** the new and existing record
   have an `invoice_number`, it must also match; this is what correctly
   keeps two *legitimately different* expenses that happen to share
   vendor/date/amount (e.g. two separate purchases from the same vendor on
   the same day for the same total) from being wrongly discarded.

## Requirements

- Python 3.10+
- A Gemini API key ([ai.google.dev](https://ai.google.dev/gemini-api/docs/api-key))
- (Optional, for Gmail intake) A Google account and a few minutes in
  Google Cloud Console — see [Gmail Setup](#gmail-setup-v3) below.

## Installation

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

## Environment variable setup

1. Copy `.env.example` to `.env`.
2. Add your Gemini API key:
   ```
   GEMINI_API_KEY=your_real_key_here
   ```

`.env` is excluded from version control by `.gitignore` — never commit a
real API key.

## How to run it

**Option A — manual (V1/V2 style):**

1. Put one or more `.txt` or `.pdf` documents into `data/inbox/`.
2. Run:
   ```
   python -m src.main
   ```
3. Check `data/output/expenses.csv` for the results.

**Option B — from Gmail (V3):** after completing [Gmail Setup](#gmail-setup-v3):

```
python -m src.fetch_email
```

This finds emails with supported attachments, downloads the new ones into
`data/inbox/`, then runs the exact same processing as Option A — the two
options end up going through identical code from that point on.

## Gmail Setup (V3)

V3 uses the official Gmail API with a read-only OAuth scope (it only ever
reads messages and downloads attachments — never sends, deletes, labels,
or modifies anything).

1. In [Google Cloud Console](https://console.cloud.google.com/), create a
   project (or use an existing one).
2. Enable the **Gmail API** for that project (APIs & Services → Enable
   APIs and Services → search "Gmail API" → Enable). If you skip this,
   the app fails with a `403 accessNotConfigured` error the first time it
   tries to talk to Gmail — that's exactly what this step fixes.
3. Under **APIs & Services → Credentials**, create an **OAuth client ID**
   of type **Desktop app**.
4. Download the resulting JSON file, rename it to `credentials.json`, and
   place it in the project root (next to `README.md`). This file
   identifies the application, not your account — it is not a secret by
   itself, but should still never be committed (`.gitignore` already
   excludes it).
5. Run the connection check:
   ```
   python -m src.gmail_client
   ```
   The first time you run this (or `fetch_email`), a browser window opens
   asking you to sign in and grant read-only access. After you approve,
   the resulting token is cached in `token.json` (also gitignored) and
   reused automatically on later runs — you shouldn't need to sign in
   again unless you delete that file or revoke access.
6. On success, it prints your Gmail address and total message count.

If `credentials.json` is missing, the command fails immediately with a
clear error pointing back to this section, rather than a confusing
low-level traceback.

**Heads up before your first real `fetch_email` run:** by default it
searches for *any* recent email with a `.pdf`/`.txt` attachment
(`has:attachment`, most recent 25), not just a specific test email — if
your inbox already has other emails with attachments, those get pulled in
and processed (and spend Gemini quota) too. For a controlled first test,
narrow the search to something distinctive, e.g.:
```
python -c "import sys; sys.path.insert(0,'src'); from fetch_email import fetch_and_process; fetch_and_process(query='subject:\"my test subject\"')"
```

## Example input

`data/inbox/invoice_001.pdf` (text-based PDF), containing:

```text
ABC Supplies
Invoice #1001
Invoice dated August 18, 2026.
Total due: $1,847.29.
```

## Example output

Console (`python -m src.fetch_email`):

```text
Checking Gmail...

Found 1 email(s) with supported attachment(s).

Email:
  From: billing@example.com
  Subject: Invoice #1001

  Attachment: invoice_001.pdf
  ✓ Downloaded

Found 1 document(s).

Processing: invoice_001.pdf
  Type: PDF
  Extracting text...
  Sending to Gemini...
  ✓ Invoice | ABC Supplies | 2026-08-18 | $1847.29

Complete.
1 processed successfully.
0 need(s) review.
0 duplicate expense(s) detected.
0 skipped.
0 failed.

Results saved to: data\output\expenses.csv
```

Running it again with the same email still in the inbox skips both the
re-download and the reprocessing:

```text
Checking Gmail...

Found 1 email(s) with supported attachment(s).
1 already downloaded in a previous run - skipping.

Found 0 document(s).

Complete.
0 processed successfully.
0 need(s) review.
0 duplicate expense(s) detected.
0 skipped.
0 failed.
```

`data/output/expenses.csv`:

```csv
filename,document_type,vendor,date,amount,currency,invoice_number,description,category,confidence,review_status,email_sender,email_subject,email_received_at
invoice_001.pdf,invoice,ABC Supplies,2026-08-18,1847.29,USD,1001,Cloud hosting,Software,0.95,ok,billing@example.com,Invoice #1001,2026-08-18 09:00:00 UTC
```

A document processed the manual way (`python -m src.main`, no Gmail
involved) produces the same CSV shape, just with the email_* columns
blank. `currency`/`invoice_number`/`description` are optional too — a
document that doesn't state them gets blank values there as well.

## How to run tests

```
pytest
```

60 tests, all fully mocked — **no real Gmail connection, no real Gemini
API calls, no network access, and no quota spent** to run the suite.
Covers:

- Reading TXT and PDF documents (including an unreadable file and a PDF
  with no extractable text).
- Validation of every extracted field, including the V4 fields (a
  complete expense, missing optional fields, invalid category, invalid
  confidence) alongside the original document type/vendor/date/amount
  cases.
- The review-status distinction (V4): high-confidence results marked
  `ok`, low-but-valid confidence marked `needs_review` and still written
  to the CSV, invalid confidence rejected outright.
- Expense-identity duplicate detection (V4): a true duplicate under a
  different filename is skipped (including across two separate runs), and
  legitimate similar-but-different expenses (same vendor/date/amount,
  different invoice numbers) are correctly kept, not discarded.
- JSON parsing of model responses, using a fake Gemini client.
- CSV output, including the V3 email-metadata columns and their
  blank-when-absent default.
- `main()`-level integration checks: duplicate protection across two
  runs, and one failing document not stopping the rest of the batch.
- Gmail message/attachment discovery, filtering to supported attachment
  types, and metadata collection — using a fake Gmail service.
- Attachment download (including a failed download not stopping the
  rest).
- Gmail-side duplicate protection (`gmail_state.json`), including a
  two-run integration test that asserts, via call counters, that a
  second run makes **zero** additional Gmail or Gemini calls for an
  already-seen attachment.
- A full mocked integration test of the entire chain: fake Gmail message
  → download → `data/inbox/` → fake Gemini → CSV row with both the
  extracted fields and the email metadata.

Mock documents (TXT and PDF) used in tests and for manual demonstration
live in `tests/fixtures/`. A larger, separate 30-document dataset for
*manual* testing (not used by the automated tests) lives in
`data/test_dataset/`, with an `EXPECTED_RESULTS.csv` describing the
intended outcome for each one.

## Current limitations

- PDF support is text-based only — scanned/image-only PDFs are not
  supported (no OCR).
- Extracts nine fields (document type, vendor, date, amount, currency,
  invoice number, description, category, confidence). No line items, tax
  breakdowns, addresses, or account numbers.
- Document type is limited to `invoice`, `receipt`, `statement`, `other`;
  category is limited to the 10-value controlled list.
- A low-confidence result is flagged (`review_status=needs_review`) but
  nothing happens automatically beyond that — no notifications, no
  separate review queue, no way to mark it reviewed. You check the CSV.
- Three duplicate-protection layers exist (filename, Gmail message/
  attachment ID, expense identity), but all three use **exact** matching,
  not fuzzy/similarity matching. A genuinely different expense that
  happens to collide on vendor+date+amount+invoice-number (rare, but
  possible) would be incorrectly treated as a duplicate; conversely, a
  vendor name with a typo or reformatting between two documents (e.g.
  "ABC Supplies" vs "A.B.C. Supplies Inc.") would *not* be caught, since
  that's a values judgment call, not exact-matching's job.
- Gmail is the only supported email provider (no Outlook, IMAP, etc.),
  using a simple `has:attachment` search — no AI email classification.
- No database — output is a single CSV file.
- No web UI, no background service, no scheduled/automatic checking —
  `fetch_email` has to be run manually each time you want to check Gmail.
- Not production-ready: this is a learning/portfolio project.
- The free tier of the Gemini API has a low daily request quota (as low
  as 20 requests/day on `gemini-3.6-flash` at time of writing). Processing
  a larger batch of documents may hit that limit — the tool reports the
  failure per document rather than crashing, but you may need to wait or
  upgrade your plan to process everything.
- If two different Gmail attachments happen to share the same filename,
  the second download overwrites the first in `data/inbox/` (no
  collision handling).

## Before publishing this repo publicly

`data/inbox/` is a real working directory, not just test fixtures — if
you've run `fetch_email` against your own Gmail, it may contain real
personal or business documents, and `data/output/expenses.csv` may
contain real extracted data from them. Both are meant to hold your actual
files, so **neither is something the project cleans up for you** — check
`data/inbox/` and reset `data/output/expenses.csv` to just its header row
before committing, if you don't want that data in version control. (The
CSV is already gitignored by default; `data/inbox/`'s contents are not,
since that's genuinely where you're meant to put real files to process.)

## Future possibilities

- OCR support for scanned/image PDFs.
- Extract additional fields (line items, tax breakdowns, addresses).
- An actual review workflow around `review_status=needs_review` results
  (notifications, a way to mark something reviewed) instead of just a
  CSV column to filter by.
- Smarter (but still deliberately non-aggressive) duplicate matching —
  e.g. fuzzy vendor-name matching — without risking false positives on
  legitimately different expenses.
- A simple web UI.
- Scheduled/background checking instead of manual `fetch_email` runs.
- Additional email providers (Outlook, IMAP).

## Project structure

```text
ai-document-expense-organizer/
├── README.md
├── PROJECT_PLAN.md
├── requirements.txt
├── .gitignore
├── .env.example
├── credentials.json   # you create this (Gmail Setup) - gitignored
├── token.json         # created automatically on first Gmail auth - gitignored
├── gmail_state.json   # created automatically to track downloaded attachments - gitignored
│
├── src/
│   ├── main.py           # V1/V2/V4: reading, extraction, validation, dedup, CSV
│   ├── gmail_client.py   # V3: Gmail auth, message/attachment discovery, download, dedup
│   └── fetch_email.py    # V3: the only file that wires gmail_client.py + main.py together
│
├── data/
│   ├── inbox/         # documents to process land here (.txt or .pdf) - by hand or via Gmail
│   ├── output/        # expenses.csv is written/appended here
│   └── test_dataset/  # 30-document manual test set + EXPECTED_RESULTS.csv (not used by pytest)
│
└── tests/
    ├── conftest.py
    ├── test_main.py          # V1/V2/V4: pipeline, validation, review status, dedup
    ├── test_gmail_client.py  # V3 Gmail layer - uses a fake Gmail service, no real Gmail needed
    ├── test_fetch_email.py   # V3 full-chain integration, fully mocked
    └── fixtures/  # mock TXT and PDF documents used in tests/manual demos
```
