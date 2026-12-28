# Bounded visual-only settling after a quantity adjustment

This standalone observer never issues input, authorizes a transaction, or reuses the settle frames as proof. Only after an independently controlled adjustment, read a maximum of three separately timestamped game-client frames, requiring two consecutive exact full-modal body matches at least 120 ms apart. Verify current profile, foreground window, journal, market quote, status/cargo and quantity focus each time. Total budget 2 s includes preflight, reads and comparisons; any failure stops without a new full OCR sample. A blocking callback may overrun but no follow-up occurs. After stability, discard the entire settle context and perform a new complete cached visual sample with new frames and unchanged final-age check. Serialized with sample/reset operations.

On previously stored game pixels with simulated OS/context/clock and actual encode/decode, five same-body pairs matched at median 0.722 s; five changed-to-stable three-frame cases matched at median 1.545 s. These are not live timings. Actual first live attempt was stopped before capture by a separate authentic filesystem timestamp discrepancy; no adjustment or transaction was made. Do not treat stability as a quantity/durable trade permit.

Synthetic tests: 13/13. Run python -B -m unittest test_settle from the repository root.
