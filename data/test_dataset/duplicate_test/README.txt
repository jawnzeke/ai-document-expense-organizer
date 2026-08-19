Duplicate detection test
=========================

This folder contains an exact copy of:
  data/test_dataset/valid/valid_invoice_plumbing_001.pdf

To test V2's duplicate protection:
  1. Copy data/test_dataset/valid/valid_invoice_plumbing_001.pdf into data/inbox/ and run
     python -m src.main (it should process successfully).
  2. Then copy data/test_dataset/duplicate_test/valid_invoice_plumbing_001.pdf into
     data/inbox/ (same filename) and run python -m src.main again.
     It should be skipped and reported as:
       ⚠ Already processed — skipped
