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
| Session file | `CodeBuddyExtension/Data/Public/auth/workbuddy-desktop.info` | read from the live file |
| Envelope | `{"$wbEncrypted": 1, "envelope": base64({keyId, suite, nonce, authTag, ciphertext})}` | read the envelope off the live file |
| Key | `sha256(secret)`, `keyId = sha256(key).hexdigest()[:16]` | community project; not verified here, the client runtime is absent |
| AAD | `"WB-AAD\x00" + 0x01 + lp("WBEV1") + lp("sym-v1") + suite + lp(keyId) + 0x02 + 0x00 + 0x00` | community project |
| At-rest secret | `process._linkedBinding("electron_browser_workbuddy_storage").loggerGet().atRestSecretKey` through the client's own Electron runtime | community project |
| Endpoint | `{auth.domain}/v2/billing/meter/checkin-activity-status` and `/daily-checkin` | read `www.workbuddy.cn` from the live session; the calls were not made, the token could not be opened |

## What this machine could and could not check

- Trae CN: the whole path ran — status, claim, and the status after the claim.
- MiniMax Code: status ran; the token was still valid, so the renewal path is untested here.
- WorkBuddy: no client runtime installed, so the at-rest key cannot be unwrapped and the
  claim was never attempted. The decryption path is written from the community project and
  will need a machine with WorkBuddy installed to confirm it.
