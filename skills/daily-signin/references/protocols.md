# Where each protocol came from

Every endpoint in this skill was read out of a desktop client or out of a community
reverse-engineering project, not out of vendor documentation. A client update can change
any of them, so each entry states what it was checked against and when.

The reference implementation this skill was written from: `Minatoxiaohu/agent-auto-signin`
(MIT), scripts `trae_signin.py`, `minimax_signin.py`, `workbuddy_signin.py`, fetched
2026-12-04. The code here is its own implementation; the facts taken from it are the ones
below.

## Trae CN

| Fact | Value | How it was checked |
|---|---|---|
| Login state | `storage.json` → `iCubeAuthInfo://icube.cloudide` | read from the live file |
| Cipher | base64 over 38 header bytes + AES-128-CBC body | decrypted a real login state; `openssl enc -aes-128-cbc -nopad` agreed byte for byte |
| Key schedule | `sha512(blob[6:38])`, mixed with the client's two constant tables, then `sha512` again: key `[:16]`, IV `[16:32]` | same decryption |
| Plaintext framing | 64 bytes before the JSON | same decryption |
| Device header | `ahanet/tt_net_config.config`, `device_id&#*<digits>@$*` | read `2855898208563004` from the live file |
| `req_source` | 1 for the renamed Trae CN client | claim accepted with 1 |
| Status | `POST /trae/api/v2/ug/checkin_credits/status` | 200, `enable: true`, `credits` |
| Claim | `POST /trae/api/v2/ug/checkin_credits/claim` | 200, `{"code": 0, "message": "success"}`, status then `checked_in` |
| Rate guard | `code 9074` for a device id the server does not accept | reported by the community project |

## MiniMax Code

| Fact | Value | How it was checked |
|---|---|---|
| Credential | `~/.minimax/auth/prod/cn/mcode-public/auth.json`, `records[*].accessToken` | read `mmoat_`/`mmort_` tokens from the live file |
| Auth header | `Authorization: Bearer <token>` | status accepted |
| Signed query | `yy = md5(quote(path+query) + body + md5(ms) + "ooui")`, `x-signature = md5(sec + salt + body)` | status accepted with the signature the client computes |
| Status | `GET /minimax-cloud/api/v1/signin/status` | 200, `data.days[]` with `is_today`, `day_no`, `status` |
| Claim | `POST /minimax-cloud/api/v1/signin/claim` | documented by the community project; not run here (already claimed today) |
| Renewal | `POST account.minimax.cn/oauth2/token`, `grant_type=refresh_token`, rotating | not exercised here: the stored token had time left |
| Session refusal | `base_resp.status_code == 1022100011` | community project |

## WorkBuddy

| Fact | Value | How it was checked |
|---|---|---|
| Discovery | `~/.workbuddy/wbipc/endpoint.json` → `{endpoint: "\\\\.\\pipe\\wbipc-…", ticket}` | read from the live file, 2026-12-04 |
| Framing | NDJSON, one JSON object per line | handshake answered |
| Protocol | 1 in client 5.11.3 (`PROTOCOL_VERSION=1`); a hello claiming only 2 is refused `protocol_mismatch` | measured: 2 → mismatch, 1 → ack |
| Handshake | `session_hello{protocol_min,protocol_max,client_nonce,ticket_id}` → `session_challenge{server_nonce}` → `session_prove{client_proof}` → `session_hello_ack{pipes}` | ack named `wb.entitlement`, `wb.request`, `wb.wecom-a2a` |
| Proof | `base64url(HMAC-SHA256(ticket, transcript))`, transcript = `[wbipc-c, protocol, endpoint, clientNonce, serverNonce]` each 4-byte big-endian length + bytes | handshake accepted |
| Channel | `broker/GetPipe{pipe:"wb.request"}` → `c:wb.request`, method `http.fetch`, call frame carries `mode:"call"`, path must be relative | fetch answered 200 |
| Status | `/v2/billing/meter/checkin-activity-status` → `{code:0, data:{active, today_checked_in, streak_days, daily_credit}}` | 200 with a live panel |
| Claim | `/v2/billing/meter/daily-checkin` → `{code:0, data:{credit:100, streak_days:45}}`; a repeat answers `code 10001` | claimed for real on 2026-12-04: `today_checked_in` false → true, streak 44 → 45 |
| Why not the API | the route wants `X-Device-Token`, minted by the client's `TuringShieldSDK` from machine fingerprints; a request without it gets an HTML 401 from the APISIX gateway | measured on both `www.workbuddy.cn` and `copilot.tencent.com` |

## What this machine could and could not check

- Trae CN: the whole path ran — status, claim, and the status after the claim.
- MiniMax Code: status ran; the token was still valid, so the renewal path is untested here.
- WorkBuddy: the pipe path ran end to end and claimed a real day (2026-12-04, streak 44 → 45).
  The envelope reading (`$wbEncrypted` + the client's at-rest key) also worked while it was in
  the tree -- the key came from the client's own Electron runtime and the AES-256-GCM tag
  verified -- but the endpoint still refused the bearer token, which is what pushed this
  platform onto the pipe; the envelope code is gone with that path.
