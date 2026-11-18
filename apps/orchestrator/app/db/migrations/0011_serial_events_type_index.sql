-- 0011_serial_events_type_index.sql — index telemetry history reads.
--
-- The history endpoint filters by event type (usb/ble telemetry) and a time
-- window, then buckets in Python. A composite index keeps that scan bounded
-- even when the seven-day retention has accumulated millions of rows.

CREATE INDEX IF NOT EXISTS idx_serial_events_type_created
    ON serial_events(event_type, created_at);
