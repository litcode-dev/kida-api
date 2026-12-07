# Admin notifications WebSocket

A live feed for the admin dashboard: the loop request badge count and a message
whenever a new loop or stems request comes in.

## Connecting

```
wss://<api host>/api/v1/admin/notifications/ws?token=<access token>
```

Browsers cannot put an `Authorization` header on a WebSocket, so pass the
access token in `token`. Other clients may send `Authorization: Bearer <token>`
instead. Only `admin` and `super_admin` accounts may connect.

```js
const ws = new WebSocket(`${WS_BASE}/api/v1/admin/notifications/ws?token=${accessToken}`);

ws.onmessage = (e) => {
  const { type, data } = JSON.parse(e.data);
  if (type === "loop_requests.count") setBadge(data.new_count);
  if (type === "loop_requests.created") {
    setBadge(data.new_count);
    toast(data.message);              // 'Ada requested stems for "Ye" by Burna Boy'
    prependToQueue(data.loop_request); // same shape as GET /admin/loop-requests items
  }
};

ws.onclose = (e) => {
  if (e.code === 4401) refreshTokenThenReconnect();
  else if (e.code !== 4403) reconnectWithBackoff();
};

setInterval(() => ws.readyState === WebSocket.OPEN && ws.send("ping"), 30_000);
```

## Server → client

Every frame is JSON: `{"type": ..., "data": {...}}`.

| type | data | when |
|---|---|---|
| `loop_requests.count` | `{new_count}` | on connect; when an admin moves a request to another status; in answer to `refresh` |
| `loop_requests.created` | `{new_count, message, loop_request}` | a user submitted a request |
| `pong` | `{}` | in answer to `ping` |

`new_count` is the number of requests whose status is `new` — the same total as
`GET /api/v1/admin/loop-requests?status=new`.

## Client → server

`ping` or `refresh`, as plain text or `{"type": "ping"}`. Anything else is ignored.

## Close codes

| code | meaning | client should |
|---|---|---|
| 4401 | missing, invalid or expired token, or suspended account. Also sent when an open socket's token expires | refresh the token and reconnect |
| 4403 | not an admin | stop |
| 1011 | Redis or the database failed mid-socket | reconnect with backoff |

## How it works

Events go through Redis pub/sub (`litmusic:events:loop_requests`), so a
request served by one replica reaches dashboards connected to another. The
count is not carried in the event: each socket recounts after it receives one,
so it never shows a stale total when two changes land at once. Publishing is
best effort. If Redis is down, the submission or status change still succeeds,
and the dashboard catches up on the next event or reconnect.
