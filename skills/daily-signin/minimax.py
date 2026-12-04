"""MiniMax Code: the daily sign-in, from the OAuth credential the client keeps.

# The credential

`~/.minimax/auth/<environment>/<region>/mcode-public/auth.json` holds
`{"schemaVersion": 1, "records": {"<service>\\0<account>": {...}}}`, one record per
signed-in account, each with an opaque `mmoat_` access token (about an hour of life) and an
`mmort_` refresh token. The record also states its own `clientId`, `scopes` and `audience`,
so the renewal request is written from the record rather than from a constant this file
would have to keep in step with the client.

# The renewal, and why it is written back

Refresh tokens rotate: the server issues a new one on every renewal and retires the old
one at once. A renewal that is not written back therefore signs the desktop client out on
its next read, so the two files the client checks -- `auth.json` and the `auth-state.json`
beside it -- are written under the credential's own lock, credential first, and both carry
the same `generation`.

# The request

The service wants a signed query, not a bare bearer token: `yy` is an MD5 over the
percent-encoded path and query, the body and a nonce; `x-signature` is an MD5 over the
second-resolution timestamp, a fixed salt and the body. Both are reproduced here as the
client computes them; the response's `base_resp.status_code` is the verdict, not the HTTP
status.
"""

import glob
import hashlib
import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

API_BASE = "https://agent.minimax.cn"
TOKEN_ENDPOINT = "https://account.minimax.cn/oauth2/token"
CREDENTIAL_GLOB = os.path.join(".minimax", "auth", "*", "*", "*", "auth.json")
STATUS_PATH = "/minimax-cloud/api/v1/signin/status"
CLAIM_PATH = "/minimax-cloud/api/v1/signin/claim"
SIGNATURE_SALT = "I*7Cf%%WZ#S&%1RlZJ&C2"
NONCE_SUFFIX = "ooui"

#: The desktop client's version string, which the signed query states. An environment
#: override exists for the day the service starts refusing an old one.
DESKTOP_VERSION = os.environ.get("MINIMAX_DESKTOP_VERSION", "3.1.19")

#: `base_resp.status_code` meaning the session, not the allowance, is the problem.
SESSION_EXPIRED_CODE = 1022100011
#: `data.days[].status`: 2 can be claimed today, 3 is already claimed.
CLAIMABLE = 2
CLAIMED = 3
#: `data.claim_result`: 1 claimed now, 2 was claimed already (idempotent).
CLAIM_RESULT_NEW = 1
CLAIM_RESULT_ALREADY = 2


def credential_files():
    """Every auth.json the client has written, most recently valid first."""
    override = os.environ.get("MINIMAX_AUTH_FILE")
    if override:
        return [override]
    home = os.path.expanduser("~")
    return sorted(glob.glob(os.path.join(home, CREDENTIAL_GLOB)))


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def credential():
    """The record with the longest-lived access token, with the file it came from."""
    best = None
    for path in credential_files():
        document = _read_json(path)
        if not isinstance(document, dict):
            continue
        records = document.get("records")
        if not isinstance(records, dict):
            continue
        for name, record in records.items():
            if not isinstance(record, dict) or not record.get("accessToken"):
                continue
            expiry = record.get("expiresAtMs") or 0
            if best is None or expiry > best["expiresAtMs"]:
                best = dict(record, name=name, path=path)
    if best is None:
        raise LookupError(
            "no MiniMax Code credential: sign in to the desktop client once "
            f"(looked for {CREDENTIAL_GLOB} under the home directory)")
    return best


def _write_json_atomically(path, payload):
    """Replace the file in one step, so a reader sees the old bytes or the new ones."""
    directory = os.path.dirname(path)
    handle, temporary = tempfile.mkstemp(dir=directory, prefix=".auth-", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


class _CredentialLock:
    """The client's own lock file, held for the length of one renewal.

    # Contract

    The lock is the file beside the credential, locked with the platform's own advisory
    call: the desktop client renews through the same file, and two renewals racing would
    retire each other's refresh token.
    """

    def __init__(self, path):
        self.path = path
        self.handle = None

    def __enter__(self):
        self.handle = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX)
        except OSError:
            self.handle.close()
            self.handle = None
        return self

    def __exit__(self, *_exception):
        if self.handle is None:
            return False
        try:
            if os.name == "nt":
                import msvcrt

                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        finally:
            self.handle.close()
            self.handle = None
        return False


def _renew(record):
    """Redeem the refresh token, then write the grant back the way the client does."""
    path = record["path"]
    state_path = os.path.join(os.path.dirname(path), "auth-state.json")
    with _CredentialLock(os.path.join(os.path.dirname(path), "auth.lock")):
        current = credential()
        if current["expiresAtMs"] > time.time() * 1000 + 60_000:
            return current
        form = {
            "grant_type": "refresh_token",
            "refresh_token": current["refreshToken"],
            "client_id": current.get("clientId") or "mcode-public",
        }
        if current.get("scopes"):
            form["scope"] = " ".join(current["scopes"]) if isinstance(current["scopes"], list) \
                else str(current["scopes"])
        if current.get("audience"):
            form["audience"] = current["audience"]
        request = urllib.request.Request(
            TOKEN_ENDPOINT,
            data=urllib.parse.urlencode(form).encode(),
            headers={"Accept": "application/json",
                     "Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(request) as response:
                grant = json.loads(response.read().decode("utf-8", "replace"))
        except (urllib.error.URLError, ValueError) as error:
            raise RuntimeError(f"the MiniMax renewal was refused: {error}") from error
        access, refresh = grant.get("access_token"), grant.get("refresh_token")
        if not access or not refresh:
            raise RuntimeError(f"the MiniMax renewal answered no grant: {json.dumps(grant)[:160]}")

        state = _read_json(state_path) or {}
        document = _read_json(path) or {}
        records = document.get("records") or {}
        generation = max(int(state.get("generation") or 0),
                         int(current.get("generation") or 0)) + 1
        expires_at = int(time.time() * 1000) + int(grant.get("expires_in") or 3600) * 1000
        for name, entry in records.items():
            if isinstance(entry, dict) and entry.get("refreshToken") == current["refreshToken"]:
                entry["accessToken"] = access
                entry["refreshToken"] = refresh
                entry["expiresAtMs"] = expires_at
                entry["generation"] = generation
                break
        _write_json_atomically(path, document)
        state["status"] = "authenticated"
        state["generation"] = generation
        if current.get("scopes"):
            state["scopes"] = current["scopes"]
        if current.get("audience"):
            state["audience"] = current["audience"]
        state["clientId"] = current.get("clientId") or "mcode-public"
        state["storeKind"] = "file"
        state.pop("refresh", None)
        _write_json_atomically(state_path, state)
        return credential()


def access_token():
    """A token with time left on it, renewed first when the stored one has run out."""
    record = credential()
    if record["expiresAtMs"] > time.time() * 1000 + 60_000:
        return record
    return _renew(record)


def user_id():
    """The desktop client's own user id, or `0` when no configuration states one."""
    for relative in (os.path.join("MiniMax", "config.json"),
                     os.path.join("MiniMax", "users.json")):
        document = _read_json(os.path.join(os.environ.get("APPDATA", ""), relative))
        if isinstance(document, dict):
            stated = (document.get("user") or {}).get("realUserID")
            if stated:
                return str(stated)
    return "0"


def signed_request(path, token, method="GET", body=""):
    """One signed call, answering `(status, payload)`; `status` is -1 when nothing answered."""
    milliseconds = int(time.time() * 1000)
    seconds = milliseconds // 1000
    query = urllib.parse.urlencode([
        ("device_platform", "web"), ("biz_id", "3"), ("app_id", "3001"),
        ("version_code", "22201"), ("unix", str(milliseconds)), ("timezone_offset", "28800"),
        ("is_desktop", "1"), ("desktop_version", DESKTOP_VERSION),
        ("sys_language", "zh"), ("lang", "zh"), ("uuid", "null"), ("device_id", "48372915"),
        ("os_name", "Windows"), ("browser_name", "Chrome"), ("browser_language", "zh-CN"),
        ("browser_platform", "Win32"), ("user_id", user_id()), ("op_ticket", "undefined"),
        ("screen_width", "1920"), ("screen_height", "1080"), ("client", "desktop"),
        ("unix", str(milliseconds)), ("token", token),
    ])
    full = f"{path}?{query}"
    nonce = hashlib.md5(str(milliseconds).encode()).hexdigest()
    yy = hashlib.md5(f"{urllib.parse.quote(full)}{body}{nonce}{NONCE_SUFFIX}".encode()).hexdigest()
    signature = hashlib.md5(f"{seconds}{SIGNATURE_SALT}{body}".encode()).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "x-timestamp": str(seconds),
        "x-signature": signature,
        "yy": yy,
        "Origin": API_BASE,
        "Referer": API_BASE + "/",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": ("MiniMaxAgent Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       f"MiniMax/{DESKTOP_VERSION} Chrome/148.0.7778.280 Safari/537.36"),
        "Authorization": "Bearer " + token,
    }
    request = urllib.request.Request(
        API_BASE + full, data=body.encode() if method == "POST" else None,
        headers=headers, method=method)
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read().decode("utf-8", "replace"))
        except ValueError:
            return error.code, {}
    except OSError as error:
        return -1, {"error": str(error)}


def status():
    """What today's sign-in stands at, without claiming anything."""
    return _check(claim_today=False)


def claim():
    """Claim today's points once, when the panel says they are unclaimed."""
    return _check(claim_today=True)


def _check(claim_today):
    try:
        record = access_token()
    except (LookupError, RuntimeError) as error:
        return 1, {"result": "NO_AUTH", "report": str(error)}

    code, answer = signed_request(STATUS_PATH, record["accessToken"])
    if code == -1:
        return 1, {"result": "NETWORK", "report": f"minimax signin unreachable: {answer.get('error', '')}"}
    verdict = (answer.get("base_resp") or {}).get("status_code") if isinstance(answer, dict) else None
    if verdict == SESSION_EXPIRED_CODE or code in (401, 403):
        return 1, {"result": "NO_SESSION",
                   "report": "the MiniMax session was refused: open the client and sign in again"}
    data = answer.get("data") if isinstance(answer, dict) else None
    if (verdict not in (0, None)) or not isinstance(data, dict):
        return 1, {"result": "ERROR",
                   "report": f"minimax status answered {(answer.get('base_resp') or {}).get('status_msg') or verdict}"
                             f" (HTTP {code})"}

    today = next((day for day in data.get("days") or [] if day.get("is_today")), None)
    if today is None:
        return 0, {"result": "INACTIVE", "report": "the sign-in panel has no entry for today"}
    streak = today.get("day_no")
    streak_text = f"day {streak} of the cycle" if streak else "7-day cycle"
    facts = {"day_no": streak, "points": today.get("points")}
    if today.get("status") == CLAIMED:
        return 0, dict({"result": "ALREADY", "report": f"already signed in today ({streak_text})"}, **facts)
    if today.get("status") != CLAIMABLE:
        return 0, dict({"result": "INACTIVE", "report": f"not claimable today ({streak_text})"}, **facts)
    if not claim_today:
        return 0, dict({"result": "PENDING",
                        "report": f"{today.get('points')} points unclaimed ({streak_text})"}, **facts)

    code, answer = signed_request(CLAIM_PATH, record["accessToken"], method="POST", body="{}")
    if code == -1:
        return 1, {"result": "NETWORK", "report": f"minimax claim unreachable: {answer.get('error', '')}"}
    verdict = (answer.get("base_resp") or {}).get("status_code") if isinstance(answer, dict) else None
    if verdict == SESSION_EXPIRED_CODE or code in (401, 403):
        return 1, {"result": "NO_SESSION",
                   "report": "the MiniMax session was refused: open the client and sign in again"}
    claimed = (answer.get("data") or {}) if isinstance(answer, dict) else {}
    if claimed.get("claim_result") in (CLAIM_RESULT_NEW, CLAIM_RESULT_ALREADY):
        result = "CLAIMED" if claimed.get("claim_result") == CLAIM_RESULT_NEW else "ALREADY"
        verb = "claimed" if result == "CLAIMED" else "already claimed today"
        return 0, dict({"result": result,
                        "report": f"{verb} {claimed.get('points')} points ({streak_text})"},
                       **{"day_no": claimed.get("day_no") or streak, "points": claimed.get("points")})
    message = (answer.get("base_resp") or {}).get("status_msg") if isinstance(answer, dict) else None
    return 1, {"result": "ERROR",
               "report": f"claim failed: {message or json.dumps(answer, ensure_ascii=False)[:160]} (HTTP {code})"}
