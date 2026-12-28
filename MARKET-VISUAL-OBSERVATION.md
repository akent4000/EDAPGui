# Read-only market display measurements

Two independent explicit game-client-only captures, unchanged complete modal content, direct uncached station reread and exact current quote/profile/dock/journal/account checks. ObservationSession retains an initialized local OCR model but never caches recognition output. Neither observer gives a transaction, navigation, input or submission permit, and neither claims an authoritative pending registry.

The strict visual observer still requires fresh Status.json and refuses if it is too old. The separate semantic visual observer addresses a read-only measurement issue: the game can keep the authentic post-dock Status.json unchanged while the player opens a fresh market. It requires the complete raw snapshots and their original mtimes to be unchanged, authentic status post-dock, nonreordered cargo, exact current market event/quote and independent current displayed station, price, cargo, balance, quantity/focus. It explicitly reports actual status age and full_fresh_state=false; no State or Plan is produced and no executable trade validation is relaxed. An old display cannot authorize a trade.

Supervised live diagnostic: two warm observations of a zero-quantity Gold dialog on a docked Type-9 matched actual live market data. Total times 4.784 and 4.451 seconds, final authentic frame ages 0.971 and 0.987 seconds; initial OCR 2.491 and 2.303 seconds; latest station OCR 0.271 and 0.263 seconds. The actual status was 180-185 seconds old and explicitly tagged older_stable_not_fresh. Both samples returned visual match only, no registry authority or trade proof. A prior strict observation refused the old status before capture. No transaction or departure, no game images or private calibration included. Model cold startup separately measured about 23 seconds; reuse initialized OCR to avoid this overhead.

Run from the repository root with the usual test environment:

    python -B -m unittest test_visual_observation test_semantic_observation

These are synthetic tests of separate read-only adapters. No live capture is performed by tests.

Visual-only timing note: Status.json event times have whole-second representation and actual independently measured file mtimes can precede that timestamp by a small fraction of a second. One live refusal observed -0.1902 s for Status and +0.0269 s for Cargo. The reason is not independently established. The semantic display observer explicitly permits at most 0.5 s negative Status/Cargo mtime offset, reports both signed offsets, and never modifies timestamps. Exact raw event epochs must be post-dock, nonreordered and not future; raw snapshots and mtimes must remain unchanged, current Market event/mtime and freshness are not relaxed. Executable validation remains unchanged and this tolerance grants no trade proof.
