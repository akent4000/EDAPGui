# Exact visually displayed zero total (diagnostic candidate)

An explicit separately reviewed local calibration contains a full native
buy-dialog total-row ROI, exact RGB/BGR raster digest, profile identifier
and complete connected glyph topology. No game-specific digest, profile,
images or account data are shipped.

The candidate requires the caller's independent current profile and
buy-total dialog context, exact shape/dtype, exact complete row bytes and
four distinct glyph components including their holes. Any pixel change
in the reviewed row, extra digit, occlusion, blank, dim or glare refuses.
This is not OCR substitution, quantity read or permission to navigate or
submit. All action/permit flags remain false. Profile, current context,
freshness, price, quantity, journal and transaction proofs remain separate.

In private held-out review, three real zero displays from two visits
matched bit for bit; six positive totals and two other screen negatives
were rejected. Median 0.058 ms / p95 0.549 ms on 220 in-memory samples,
excluding capture and decode. Exact raster comparison deliberately
refuses layout changes. No live integration of the diagnostic.

Tests: `python -B -m unittest -q test_zero_total_visual_synthetic`.
Only generated test images are distributed.
