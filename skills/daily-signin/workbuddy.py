"""WorkBuddy: the daily credits check-in, from the desktop session file.

# The session file

`%LOCALAPPDATA%\\CodeBuddyExtension\\Data\\Public\\auth\\workbuddy-desktop.info` is the
client's own session: `account.uid` is the identity the request carries, `auth.domain` the
host to ask, and `auth.accessToken` the bearer token.

# The token is an envelope

Since 2026-09 the client writes `auth.accessToken` as `{"$wbEncrypted": 1, "envelope": ...}`
-- base64 over `{keyId, suite, nonce, authTag, ciphertext}`. The AES-256-GCM key is
`sha256(secret)`, where the secret is the client's at-rest key: the native storage module
holds it, and the only way to ask for it is the client's own Electron runtime, started as
node. `WORKBUDDY_AT_REST_SECRET` states it by hand for the case where the client is gone.

The additional authenticated data is framed the way the client frames it, and `keyId` is
`sha256(key)` truncated to sixteen hex characters, so a wrong secret is rejected before
anything is decrypted rather than after.

# The endpoints

`/v2/billing/meter/checkin-activity-status` reports the panel -- `active`,
`today_checked_in`, `streak_days`, `total_credits` -- and `/v2/billing/meter/daily-checkin`
claims it. A repeat claim answers null, or 400 with `code 10001`, which is the idempotent
"already claimed" and not a failure.
"""

import base64
import hashlib
import json
import os
import subprocess
import urllib.error
import urllib.request

import aes

#: The file the client writes, relative to a platform's data directory.
AUTH_RELATIVE = os.path.join("CodeBuddyExtension", "Data", "Public", "auth", "workbuddy-desktop.info")
ENVELOPE_MARK = "$wbEncrypted"
AAD_PREFIX = b"WB-AAD\x00"
AAD_FRAME_FIELD = b"\x02"
ENVELOPE_SUITE = 1

STATUS_PATH = "/v2/billing/meter/checkin-activity-status"
CLAIM_PATH = "/v2/billing/meter/daily-checkin"
DEFAULT_ENDPOINT = "https://www.workbuddy.cn"

#: Asks the client's native storage module for the at-rest key it keeps in memory.
PROBE_SCRIPT = (
    'const binding=process._linkedBinding("electron_browser_workbuddy_storage");'
    'const raw=(binding.loggerGet&&binding.loggerGet())||{};'
    'let state={};try{state=typeof raw==="string"?JSON.parse(raw):raw}catch(error){}'
    'process.stdout.write(JSON.stringify({secret:state.atRestSecretKey||""}));'
)
ALREADY_CODE = 10001


def auth_file():
    """The session file the client wrote, or the first path this platform would use."""
    override = os.environ.get("WORKBUDDY_AUTH_FILE")
    home = os.path.expanduser("~")
    local = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
    candidates = [override] if override else [
        os.path.join(local, AUTH_RELATIVE),
        os.path.join(home, "Library", "Application Support", AUTH_RELATIVE),
        os.path.join(home, ".config", AUTH_RELATIVE),
        os.path.join(home, ".workbuddy", "auth", "workbuddy-desktop.info"),
    ]
    for path in candidates:
        try:
            with open(path, "rb") as handle:
                handle.read(1)
            return path
        except OSError:
            continue
    raise LookupError(
        "no WorkBuddy session: sign in to the desktop client once "
        f"(looked in: {', '.join(candidates)})")


def session():
    """The session file as the client wrote it."""
    with open(auth_file(), "r", encoding="utf-8") as handle:
        return json.load(handle)


def _length_prefixed(data):
    return len(data).to_bytes(4, "big") + data


def _field_aad(key_id):
    """The AAD the client builds for a field envelope: framing, suite and key id."""
    return (AAD_PREFIX + b"\x01" + _length_prefixed(b"WBEV1") + _length_prefixed(b"sym-v1")
            + ENVELOPE_SUITE.to_bytes(4, "big") + _length_prefixed(key_id.encode("ascii"))
            + AAD_FRAME_FIELD + b"\x00" + b"\x00")


def _registered_installations():
    """Install directories the uninstall record names, on Windows.

    # Contract

    The client's own installer is what records where it put itself, so the record is read
    rather than a set of directories guessed: WorkBuddy installs under a directory this
    file cannot name in advance (`C:\\SoftWare\\WorkBuddy` on this machine, not under
    `Program Files`), and a guess that misses reports `NO_AUTH` about a client that is
    installed and signed in.
    """
    try:
        import winreg
    except ImportError:
        return []
    locations = []
    prefixes = (r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall")
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for prefix in prefixes:
            try:
                root = winreg.OpenKey(hive, prefix)
            except OSError:
                continue
            with root:
                for index in range(winreg.QueryInfoKey(root)[0]):
                    try:
                        entry_name = winreg.EnumKey(root, index)
                    except OSError:
                        break
                    try:
                        with winreg.OpenKey(root, entry_name) as entry:
                            display = str(winreg.QueryValueEx(entry, "DisplayName")[0])
                            if "workbuddy" not in display.lower():
                                continue
                            location = ""
                            for field in ("InstallLocation", "DisplayIcon"):
                                try:
                                    value = str(winreg.QueryValueEx(entry, field)[0])
                                except OSError:
                                    continue
                                if field == "DisplayIcon":
                                    value = value.split(",")[0]
                                location = value
                                break
                            if location:
                                locations.append(location)
                    except OSError:
                        continue
    return locations


def install_directories():
    """Every directory worth looking in for the client, the recorded ones first."""
    found = []
    override = os.environ.get("WORKBUDDY_APP_PATH")
    if override:
        found.append(override)
    if os.name == "nt":
        for location in _registered_installations():
            found.extend((location, os.path.dirname(location)))
        for base in (os.environ.get("ProgramFiles") or r"C:\Program Files",
                     os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)",
                     os.environ.get("LOCALAPPDATA") or ""):
            if base:
                found.append(os.path.join(base, "WorkBuddy"))
                found.append(os.path.join(base, "Programs", "WorkBuddy"))
    else:
        home = os.path.expanduser("~")
        found.extend(("/Applications/WorkBuddy.app",
                      os.path.join(home, "Applications", "WorkBuddy.app")))
    return found


def _client_binaries():
    """The client's Electron runtime, at any directory an installation could be in."""
    names = ("WorkBuddy.exe", "Electron.exe") if os.name == "nt" else ("WorkBuddy", "Electron")
    for root in install_directories():
        for name in names:
            for relative in ("", os.path.join("Contents", "MacOS"), "current"):
                path = os.path.join(root, relative, name) if relative else os.path.join(root, name)
                if os.path.isfile(path):
                    yield path


def at_rest_secret():
    """The client's at-rest key, from the environment or from the client's own runtime."""
    override = os.environ.get("WORKBUDDY_AT_REST_SECRET")
    if override:
        return override.strip(), "environment"
    environment = dict(os.environ, ELECTRON_RUN_AS_NODE="1")
    for binary in _client_binaries():
        try:
            finished = subprocess.run([binary, "-e", PROBE_SCRIPT], capture_output=True,
                                      env=environment)
        except OSError:
            continue
        try:
            answer = json.loads(finished.stdout.decode("utf-8", "replace").strip() or "{}")
        except ValueError:
            continue
        secret = (answer.get("secret") or "").strip()
        if secret:
            return secret, f"client runtime at {binary}"
    raise LookupError(
        "the WorkBuddy token is encrypted and its at-rest key is held by the client's own "
        "runtime, which this machine does not have installed: install and sign in to "
        "WorkBuddy once, or state WORKBUDDY_AT_REST_SECRET")


def _candidate_keys(secret):
    """The AES keys a stated secret can mean: its SHA-256, and itself when it is 32 bytes."""
    yield hashlib.sha256(secret.encode("utf-8")).digest()
    try:
        raw = base64.b64decode(secret, validate=True)
    except ValueError:
        return
    if len(raw) == 32:
        yield raw


def decrypt_envelope(envelope):
    """The plaintext a `$wbEncrypted` envelope carries, with its tag verified."""
    fields = json.loads(base64.b64decode(envelope))
    key_id = fields["keyId"]
    nonce = base64.b64decode(fields["nonce"])
    tag = base64.b64decode(fields["authTag"])
    ciphertext = base64.b64decode(fields["ciphertext"])
    secret, source = at_rest_secret()
    additional = _field_aad(key_id)
    for key in _candidate_keys(secret):
        if hashlib.sha256(key).hexdigest()[:16] != key_id:
            continue
        try:
            return aes.gcm_decrypt(key, nonce, ciphertext, tag, additional)
        except ValueError:
            continue
    raise RuntimeError(
        f"the at-rest key from the {source} does not open the session envelope "
        f"(key id {key_id}): the client may have rotated its key")


def token_of(document):
    """The bearer token, whether the client wrote it plainly or as an envelope."""
    token = (document.get("auth") or {}).get("accessToken")
    if isinstance(token, str):
        return token
    if isinstance(token, dict) and token.get(ENVELOPE_MARK):
        envelope = token.get("envelope")
        if not envelope:
            raise RuntimeError("the session states an envelope but carries none")
        return decrypt_envelope(envelope)
    raise RuntimeError("the session carries no access token: sign in to WorkBuddy once")


def endpoint_of(document):
    """The host to ask: the session's own domain when it names one."""
    domain = ((document.get("auth") or {}).get("domain") or "").strip()
    if not domain:
        return DEFAULT_ENDPOINT
    return domain if domain.startswith("http") else f"https://{domain}"


def headers_of(document, token):
    """The headers the client sends: its bearer token and the identity it belongs to."""
    account = document.get("account") or {}
    built = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    for name, field in (("X-User-Id", "uid"), ("X-Unique-User-Id", "uniqueUserId")):
        value = account.get(field)
        if value:
            built[name] = str(value)
    return built


def post(url, built_headers, payload=None):
    """One POST, answering `(status, payload, explained)`.

    # Invariant

    The call goes out with no proxy. This is a domestic endpoint and the environment's
    proxy is configured for foreign hosts; routing it through one makes whether the
    service answered depend on a setting that has nothing to do with the service.
    """
    body = json.dumps(payload if payload is not None else {}).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers=built_headers, method="POST")
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with direct.open(request) as response:
            text = response.read().decode("utf-8", "replace").strip()
            return response.status, _parsed(text), True
    except urllib.error.HTTPError as error:
        text = error.read().decode("utf-8", "replace").strip()
        parsed = _parsed(text)
        return error.code, parsed, parsed is not None
    except OSError as error:
        return -1, {"error": str(error)}, True


def _parsed(text):
    """The answer as JSON, or `None` when the answer was not JSON."""
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def status():
    """What today's check-in stands at, without claiming anything."""
    return _check(claim_today=False)


def claim():
    """Claim today's credits once, when the panel says they are unclaimed."""
    return _check(claim_today=True)


def client_executable():
    """The client's own program, which is the only thing that can claim for itself."""
    for path in _client_binaries():
        return path
    raise LookupError(
        "the WorkBuddy client is not installed, and it is the only thing that can mint the "
        "check-in's device token: install it and sign in once")


def running():
    """Whether the client is already up, asked of the process table."""
    name = os.path.basename(client_executable())
    if os.name == "nt":
        finished = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {name}", "/NH"],
                                  capture_output=True, text=True)
        return name.lower() in (finished.stdout or "").lower()
    finished = subprocess.run(["pgrep", "-f", name], capture_output=True, text=True)
    return finished.returncode == 0


def launch():
    """Start the client in the background, which is what makes a check-in possible.

    # Contract

    Detached, so the daily run ends whether or not the client does. A client already
    running is left alone: two instances would fight over the same session file, and the
    one already up will check in on its own.
    """
    executable = client_executable()
    if running():
        return {"started": False, "already_running": True, "path": executable, "pid": None}
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    process = subprocess.Popen([executable], cwd=os.path.dirname(executable),
                               creationflags=flags, close_fds=True,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
    return {"started": True, "already_running": False, "path": executable, "pid": process.pid}


def refusal(code, explained):
    """Why the billing endpoint said no, told apart by whether it spoke JSON.

    # Contract

    A gateway page is the client's own header the credential cannot supply: the check-in
    route asks for `X-Device-Token`, a Turing device token the running client's platform
    layer mints, so nothing read off disk can call it. A JSON answer is the service
    rejecting what was sent, which is a credential to replace.
    """
    if explained:
        return {"result": "NO_SESSION",
                "report": f"the WorkBuddy session was refused (HTTP {code})"}
    return {"result": "NO_AUTH", "needs_client": True,
            "report": ("the billing endpoint stopped the request before the service saw it: "
                       f"HTTP {code}, an HTML page rather than JSON. The check-in route asks for "
                       "`X-Device-Token`, which only the running WorkBuddy client mints")}


def hand_to_client():
    """Start the client and report that the claim is now its own to make.

    # Contract

    This run cannot confirm the claim: nothing but the client can read the check-in panel,
    and it has just been started rather than watched. The answer says exactly that instead
    of claiming a credit nobody has seen.
    """
    try:
        started = launch()
    except (LookupError, OSError) as error:
        return 1, {"result": "NO_AUTH", "report": str(error)}
    if started["already_running"]:
        return 0, {"result": "LAUNCHED",
                   "report": "the client is already running and claims on its own; this run cannot see it"}
    return 0, {"result": "LAUNCHED", "pid": started["pid"],
               "report": (f"started the client (pid {started['pid']}) to claim for itself; "
                          "this run cannot confirm the claim")}


def _facts(panel):
    panel = panel if isinstance(panel, dict) else {}
    return {"streak_days": panel.get("streak_days"), "total_credits": panel.get("total_credits")}


def _check(claim_today):
    try:
        document = session()
        token = token_of(document)
    except (LookupError, RuntimeError, ValueError, KeyError) as error:
        return 1, {"result": "NO_AUTH", "report": str(error)}
    endpoint = endpoint_of(document)
    built = headers_of(document, token)

    code, panel, explained = post(endpoint + STATUS_PATH, built)
    if code == -1:
        return 1, {"result": "NETWORK", "report": f"workbuddy status unreachable: {panel.get('error', '')}"}
    if code in (401, 403):
        answer = refusal(code, explained)
        return (1, answer) if not (claim_today and answer.get("needs_client")) else hand_to_client()
    if not 200 <= code < 300 or not isinstance(panel, dict):
        return 1, {"result": "ERROR", "report": f"workbuddy status answered HTTP {code}"}
    if panel.get("active") is False:
        return 0, {"result": "INACTIVE", "report": "the WorkBuddy check-in activity is not open"}
    facts = _facts(panel)
    if panel.get("today_checked_in") in (True, 1):
        return 0, dict({"result": "ALREADY", "report": "already claimed today"}, **facts)
    if not claim_today:
        return 0, dict({"result": "PENDING", "report": "not claimed today"}, **facts)

    code, answer, explained = post(endpoint + CLAIM_PATH, built)
    if code == -1:
        return 1, {"result": "NETWORK", "report": f"workbuddy claim unreachable: {answer.get('error', '')}"}
    if code in (401, 403):
        return 1, refusal(code, explained)
    credit = answer.get("credit") if isinstance(answer, dict) else None
    already = answer is None or (isinstance(answer, dict) and answer.get("code") == ALREADY_CODE)
    if already:
        return 0, dict({"result": "ALREADY", "report": "already claimed today"}, **facts)
    if credit is None:
        message = json.dumps(answer, ensure_ascii=False)[:160] if answer is not None else ""
        return 1, {"result": "ERROR", "report": f"claim failed: {message} (HTTP {code})"}
    return 0, dict({"result": "CLAIMED", "report": f"claimed {credit} credits"}, **facts)
