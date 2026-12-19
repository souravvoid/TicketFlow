# WebSocket events

## 1. Endpoint

`GET /ws/shows/{show_id}/seats` — upgraded to a WebSocket by
`app/websocket/seats.py`.

- An invalid UUID is closed with code `4400`.
- A show that does not exist is closed with code `4404`.
- On accept, the client receives one `seat.snapshot` message containing every
  seat and its current status.
- After that, clients receive seat events. The client may send the text `ping`
  and receives `{"event": "pong", ...}`.

## 2. Message shapes

```json
{"event": "seat.snapshot", "show_id": "uuid", "seats": [...]}
{"event": "seat.held", "event_id": "hex", "show_id": "uuid", "seat_id": "A1", "expires_at": "..."}
{"event": "seat.released", ...}
{"event": "seat.confirmed", ...}
{"event": "seat.expired", ...}
```

`event_id` is generated in `EventService.publish()`. The connection manager
keeps a bounded `OrderedDict` of the last 200 event IDs per show and drops
duplicates.

## 3. Event flow

```text
service state change
  -> EventService.publish()
     -> Redis PUBLISH show:{show_id}:events   (cross-instance)
     -> local broadcaster callback            (same process, immediate)
  -> ConnectionManager.broadcast()
     -> ws.send_json(event) to each room member
```

Each show with at least one subscriber gets one Redis pub/sub task per
process. The task is cancelled when the last client for that show disconnects.

## 4. Why events are hints

WebSocket messages are not the source of truth. A client that reconnects gets
a fresh snapshot from PostgreSQL and Redis. A missed event is therefore
recoverable by reconnecting. The app never blocks a booking on a failed
`send_json`; a dead socket is removed from the room and the failure is logged.

## 5. Verified behaviour

`tests/integration/test_websocket.py` passes: it connects, reads the snapshot,
creates a hold through the HTTP API and then receives `seat.held` for the same
seat. It uses FastAPI's `TestClient` and a separate engine because `TestClient`
runs the app on its own event loop.

## 6. Not verified / gaps

- Reconnection after an unexpected disconnect is not covered by a test; the
  code path exists (new connection receives a snapshot).
- Stale-event dedupe is per process and bounded to 200 IDs. A client that
  reconnects gets a fresh snapshot, so this is acceptable for the MVP.
- Multi-worker delivery works through Redis pub/sub, but the local broadcaster
  and dedupe sets are per process. No multi-worker test exists.
- There is no authentication on the WebSocket endpoint; any client can watch
  any show.
