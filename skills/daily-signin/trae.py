"""Trae CN: the daily credits check-in, from the login state the client already holds.

# The credential

`%APPDATA%\\Trae CN\\User\\globalStorage\\storage.json` holds `iCubeAuthInfo://icube.cloudide`:
base64 over a 38-byte header and an AES-128-CBC body whose key and IV are derived from a
SHA-512 of the header bytes mixed with the client's two constant tables. The plaintext
carries 64 bytes of its own framing before the JSON.

# The device header

`x-device-id` must be the numeric id the aha service registered for this installation,
read from `%APPDATA%\\Trae CN\\ahanet\\tt_net_config.config`. A UUID-shaped id is refused:
`claim` answers `9074`, which reads like rate limiting and is not.

# What the endpoints answer

`checkin_credits/status` states whether today is claimed, on this device or on the account;
`checked_in` and `did_checked_in` are both read, because either alone can be false while the
claim is already spent. `checkin_credits/claim` is idempotent: a repeat answers 200 with a
sentence saying so rather than an error code.
"""

import base64
import datetime
import hashlib
import json
import os
import platform
import re
import urllib.error
import urllib.request

import aes

#: The client's two constant tables, mixed by exclusive or into the key derivation.
TABLE_A = bytes([82, 9, 106, 213, 48, 54, 165, 56, 191, 64, 163, 158, 129, 243, 215, 251,
                 124, 227, 57, 130, 155, 47, 255, 135, 52, 142, 67, 68, 196, 222, 233, 203,
                 84, 123, 148, 50, 166, 194, 35, 61, 238, 76, 149, 11, 66, 250, 195, 78,
                 8, 46, 161, 102, 40, 217, 36, 178, 118, 91, 162, 73, 109, 139, 209, 37])
TABLE_B = bytes([31, 221, 168, 51, 136, 7, 199, 49, 177, 18, 16, 89, 39, 128, 236, 95,
                 96, 81, 127, 169, 25, 181, 74, 13, 45, 229, 122, 159, 147, 201, 156, 239,
                 160, 224, 59, 77, 174, 42, 245, 176, 200, 235, 187, 60, 131, 83, 153, 97,
                 23, 43, 4, 126, 186, 119, 214, 38, 225, 105, 20, 99, 85, 33, 12, 125])

#: The data directory names the client has used, the current spelling first.
DATA_NAMES = ("Trae CN", "Trae")
LOGIN_KEY = "iCubeAuthInfo://icube.cloudide"
STATUS_PATH = "/trae/api/v2/ug/checkin_credits/status"
CLAIM_PATH = "/trae/api/v2/ug/checkin_credits/claim"

#: `req_source` states which client is calling: 1 for the renamed Trae CN, 2 for the
#: SOLO-era spelling the server still accepts. Measured against the real client.
REQ_SOURCE = 1

ALREADY_PHRASES = ("已经签到", "已签到", "已领取")
RATE_LIMIT_CODE = 9074


def data_directory():
    """Where the client keeps this installation's data, or the first path it would use."""
    candidates = []
    roaming = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
    override = os.environ.get("TRAE_DATA_DIRECTORY")
    if override:
        return override, [override]
    for name in DATA_NAMES:
        candidates.append(os.path.join(roaming, name))
    for path in candidates:
        if os.path.isdir(path):
            return path, candidates
    return candidates[0], candidates


def login_state():
    """The decrypted login state, as the client stored it."""
    directory, candidates = data_directory()
    storage = os.path.join(directory, "User", "globalStorage", "storage.json")
    try:
        with open(storage, "r", encoding="utf-8") as handle:
            document = json.load(handle)
    except OSError:
        raise LookupError(
            f"no Trae login state at {storage}; sign in to the Trae CN client once "
            f"(looked in: {', '.join(candidates)})")
    encoded = document.get(LOGIN_KEY)
    if not encoded:
        raise LookupError(f"{storage} carries no {LOGIN_KEY}: the client is not signed in")
    body = base64.b64decode(encoded)
    digest = hashlib.sha512(body[6:38]).digest()
    mixed = bytes(left ^ right for left, right in zip(TABLE_A, TABLE_B))
    derived = hashlib.sha512(digest + mixed).digest()
    plaintext = aes.cbc_decrypt(derived[:16], derived[16:32], body[38:])
    state = json.loads(plaintext[64:].decode("utf-8", "replace"))
    if not state.get("token"):
        raise LookupError("the login state carries no token: sign in to the Trae CN client once")
    return state


def expiry_of(state):
    """The token's expiry as the state spells it, or `None` when it says nothing."""
    stamp = state.get("expiredAt")
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None


def device_id():
    """The aha-registered numeric device id, the one value `claim` accepts."""
    directory, _candidates = data_directory()
    config = os.path.join(directory, "ahanet", "tt_net_config.config")
    try:
        with open(config, "r", encoding="utf-8", errors="ignore") as handle:
            content = handle.read()
    except OSError:
        return None
    match = re.search(r"device_id&#\*(\d{6,25})@\$\*", content)
    return match.group(1) if match else None


def app_version():
    """The client's own version, from its install or from `TRAE_APP_VERSION`."""
    override = os.environ.get("TRAE_APP_VERSION")
    if override:
        return override.strip()
    directory, _candidates = data_directory()
    for relative in ("product.json", os.path.join("resources", "app", "product.json")):
        try:
            with open(os.path.join(directory, "..", relative), "r", encoding="utf-8") as handle:
                version = json.load(handle).get("version")
            if version:
                return version
        except (OSError, ValueError):
            continue
    return None


def headers(state):
    """The headers the client sends, as far as this installation can state them."""
    region = state.get("userRegion")
    region_name = region.get("region", "CN") if isinstance(region, dict) else "CN"
    built = {
        "Authorization": f"Cloud-IDE-JWT {state['token']}",
        "X-User-Region": region_name,
        "Content-Type": "application/json",
        "x-device-type": platform.system() or "Windows",
    }
    numeric = device_id()
    if numeric:
        built["x-device-id"] = numeric
    version = app_version()
    if version:
        built["x-app-version"] = version
    return built


def post(url, built_headers, body):
    """One POST, answering `(status, payload)`; `status` is -1 when nothing answered."""
    request = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), headers=built_headers, method="POST")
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
    """What today's check-in stands at, without claiming anything."""
    return _check(claim_today=False)


def claim():
    """Claim today's credits once, when the status says they are unclaimed."""
    return _check(claim_today=True)


def _check(claim_today):
    try:
        state = login_state()
    except LookupError as error:
        return 1, {"result": "NO_AUTH", "report": str(error)}
    expiry = expiry_of(state)
    if expiry is not None and expiry < datetime.datetime.now(datetime.timezone.utc):
        return 1, {"result": "NO_SESSION",
                   "report": f"the Trae login state expired at {expiry.date()}: open the client once"}
    host = (state.get("host") or "https://api.trae.cn").rstrip("/")
    built = headers(state)
    body = {"req_source": REQ_SOURCE}

    code, answer = post(host + STATUS_PATH, built, body)
    if code == -1:
        return 1, {"result": "NETWORK", "report": f"trae status unreachable: {answer.get('error', '')}"}
    if code in (401, 403):
        return 1, {"result": "NO_SESSION", "report": f"the Trae login state was refused (HTTP {code})"}
    if code != 200 or not isinstance(answer, dict):
        return 1, {"result": "ERROR", "report": f"trae status answered HTTP {code}"}
    if not answer.get("enable"):
        return 0, {"result": "INACTIVE", "report": "the Trae check-in activity is not open"}

    credits = answer.get("credits")
    claimed_today = bool(answer.get("checked_in") or answer.get("did_checked_in"))
    facts = {"credits": credits, "device_id": built.get("x-device-id"),
             "app_version": built.get("x-app-version")}
    if claimed_today:
        return 0, dict({"result": "ALREADY", "report": f"already claimed today ({credits} credits)"}, **facts)
    if not claim_today:
        return 0, dict({"result": "PENDING", "report": f"not claimed today ({credits} credits)"}, **facts)

    code, answer = post(host + CLAIM_PATH, built, body)
    if code == -1:
        return 1, {"result": "NETWORK", "report": f"trae claim unreachable: {answer.get('error', '')}"}
    if code in (401, 403):
        return 1, {"result": "NO_SESSION", "report": f"the Trae login state was refused (HTTP {code})"}
    if isinstance(answer, dict) and answer.get("code") == 0:
        gained = (answer.get("data") or {}).get("credits") if isinstance(answer.get("data"), dict) else None
        after = gained if gained is not None else credits
        return 0, dict({"result": "CLAIMED", "report": f"claimed {gained or ''} credits ({after} now)".strip()},
                       **facts)
    message = ""
    if isinstance(answer, dict):
        message = answer.get("message") or json.dumps(answer, ensure_ascii=False)[:160]
    else:
        message = str(answer)
    if any(phrase in message for phrase in ALREADY_PHRASES):
        return 0, dict({"result": "ALREADY", "report": f"already claimed today ({message})"}, **facts)
    if isinstance(answer, dict) and answer.get("code") == RATE_LIMIT_CODE:
        return 1, dict({"result": "ERROR",
                        "report": f"refused by the server's rate guard: {message}"}, **facts)
    return 1, dict({"result": "ERROR", "report": f"claim failed: {message} (HTTP {code})"}, **facts)
