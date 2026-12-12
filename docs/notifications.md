# Notifications

- **Users** get an in-app notification list with an unread badge, delivered live
  over a WebSocket, plus push and email for the same events.
- **Admins** get a live feed of the loop request queue: the badge count and a
  message whenever a new loop or stems request comes in.

## Loop request status: every channel

When an admin moves a request to `in_progress`, `fulfilled` or `declined`
(`PATCH /api/v1/admin/loop-requests/{id}`), the requester is told three ways:

| channel | how |
|---|---|
| In-app | a `notifications` row, committed with the status change, then sent live to the user's open sockets |
| Push | Celery `send_notification_push`, which pushes that row's title and body through OneSignal to every signed-in device |
| Email | Celery `send_loop_request_status_email` (unchanged) |

Moving back to `new`, re-setting the same status, or only editing
`admin_response` sends nothing. Every real move is its own notification, so
`in_progress` and then `fulfilled` gives two. If the admin wrote an
`admin_response`, it replaces the standard closing line in all three channels.

The in-app and push copy:

| status | title | body |
|---|---|---|
| in_progress | We're working on your {loop/stems} request | "{song}" by {artist}: we've started on it. We'll let you know when it's ready. |
| fulfilled | Your {loop/stems} request is ready | "{song}" by {artist} is now in Kida. Open the app to hear it. |
| declined | About your {loop/stems} request | "{song}" by {artist} isn't one we can make. Send us another anytime. |

The `data` on the notification and on the push payload is
`{type: "loop_request_status", loop_request_id, status, request_type}`; the
push adds `notification_id` so a tap can mark it read.

A `fulfilled` notice also carries `loop_id` when the admin attached the loop
that answers the request (`PATCH /api/v1/admin/loop-requests/{id}` with
`{"status": "fulfilled", "loop_id": "..."}`). The app opens that loop's detail
page (`GET /api/v1/loops/{loop_id}`) on tap; without `loop_id`, open the
request as before. The same `loop_id` is on each item of
`GET /api/v1/loop-requests`. Attaching or changing the loop after the request
is already fulfilled updates the stored in-app notice but sends no new push.

The fulfilled **email** button follows the same link. With a loop attached it
reads "Open the loop" and points at `{APP_DEEP_LINK_URL}/loops/{loop_id}`
(e.g. `https://kida.litcode.com.ng/loops/3f6c…`); without one it stays
"Open Kida" and points at `APP_DEEP_LINK_URL` itself. It is an https URL on
purpose. On a phone with the app installed, iOS (Universal Links) and Android
(App Links) open it in the app, once the domain serves
`/.well-known/apple-app-site-association` and `/.well-known/assetlinks.json`
covering `/loops/*`. Everywhere else, including desktop, it opens the website at
that path, which should try the desktop app's `kida://loops/{loop_id}` scheme and
otherwise offer the download.

## When a requester deletes a request

`DELETE /api/v1/loop-requests/{id}` (the requester's own, any status) also
removes the in-app notifications about that request and sends
`notifications.count` to the requester's sockets. If the request was still
`new`, admin sockets get a fresh `loop_requests.count`. The row is kept with
`deleted_at` set, so it still counts against the month's free allowance.

## User endpoints

All require the usual Bearer token.

| method | path | what |
|---|---|---|
| GET | `/api/v1/notifications?page&page_size&unread_only` | newest first; returns `total`, `unread_count`, `items` |
| GET | `/api/v1/notifications/unread-count` | `{unread_count}` |
| POST | `/api/v1/notifications/{id}/read` | marks one read; safe to repeat; 404 if not yours |
| POST | `/api/v1/notifications/read-all` | `{marked, unread_count: 0}` |

Each item: `{id, type, title, body, data, read, read_at, created_at}`.

## User WebSocket

```
wss://<api host>/api/v1/notifications/ws?token=<access token>
```

| type | data | when |
|---|---|---|
| `notifications.count` | `{unread_count}` | on connect; when anything is marked read (on any device); in answer to `refresh` |
| `notification.created` | `{unread_count, notification}` | a new notification for this user |
| `pong` | `{}` | in answer to `ping` |

Ping, refresh and the close codes work as on the admin socket below (no 4403:
any signed-in user may connect).

# Admin notifications WebSocket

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

Events go through Redis pub/sub (`litmusic:events:loop_requests` for the
admin feed, `litmusic:events:notifications:<user id>` per user), so a
request served by one replica reaches dashboards connected to another. The
count is not carried in the event: each socket recounts after it receives one,
so it never shows a stale total when two changes land at once. Publishing is
best effort. If Redis is down, the submission or status change still succeeds
(and the in-app row is still saved), and the socket catches up on the next
event or reconnect.
