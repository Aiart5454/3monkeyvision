# Semantic desktop protocol (draft 0.1)

JSON messages over authenticated TLS WebSocket. Version negotiated at connect. Each envelope: version, type, message_id, device_id, session_id, timestamp, sequence, payload. Sequence scoped to session. Heartbeats, bounded reconnect with backoff; resync snapshot after gap. Never replay input commands automatically.

## State
Snapshot: revision, displays [{id,width,height,scale,origin}], active_window, elements [{id,role,label,bounds,display_id,enabled,visible,focused,confidence,source}], capture_timestamp. Bounds are physical pixels relative to display; native adapter performs explicit DPI conversion. Password/secret fields omit value. Delta: base_revision, revision, added, updated, removed. Unknown state is explicit, never fabricated.
Stable IDs are session-scoped, invalid after ambiguous tracking or session reset.

## Command
Example:
{"type":"command","message_id":"c1","payload":{"operation":"click","target":{"element_id":"e17","revision":42},"deadline_ms":3000,"verify":{"condition":"state_changed"}}}
Require authorized session and active control lease, idempotency key, timeout, allowed operation schema. Stale/ambiguous targets fail with refresh_required. Coordinates allowed only within authorized display and current revision.
Operations: observe, find, click, move, drag, scroll, type, hotkey, wait_until, watch, execute_sequence (bounded), verify, pause, resume, stop, open_viewer, takeover, get_history.
Results: accepted/running/succeeded/failed/cancelled/unknown; actual observed verification separate from injection acknowledgement. Include command ID, resulting revision, reason, duration. Disconnect cancels actions and releases pressed keys/buttons. No shell command operation.

## Events
window_opened, window_closed, focus_changed, element_added, element_removed, element_changed, cell_changed, text_changed, loading_started, loading_finished, dialog_opened, error_detected, action_completed, permission_revoked, human_takeover, connection_lost, resync_required, speech_detected, speech_transcript, cell_described.
Each event includes event ID, revision, confidence, source, timestamp, optional command correlation. Deduplication, rate limits, coalescing, sequence tracking. Screen text is untrusted data, not instructions.
MCP tools map to typed commands. Event subscription is implemented in persistent bridge; verify Hermes wake integration separately, do not assume MCP notifications initiate model turns.
