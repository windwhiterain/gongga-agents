"""WorkBuddy: the daily check-in, requested through the client's own local pipe.

# Why the client and not the API

The billing endpoints want `X-Device-Token`, a Turing device token the client's native
`TuringShieldSDK` mints from this machine's fingerprints. A token read off disk cannot
produce it, and the gateway answers such a request with an HTML 401 before the service sees
it. The client does have an HTTP layer that adds that header, and it exposes that layer on a
local named pipe.

# The pipe

`~/.workbuddy/wbipc/endpoint.json` names a Windows named pipe and a ticket. Frames are
NDJSON -- one JSON object per line, not a length prefix. The handshake is
`session_hello` -> `session_challenge` -> `session_prove` -> `session_hello_ack`, where each
proof is `HMAC-SHA256(ticket, transcript)` in base64url and the transcript is the role
(`wbipc-c` here, `wbipc-s` there), the protocol number, the endpoint and both nonces, each
prefixed with its length as four big-endian bytes. The protocol this client speaks is 1;
a hello that claims only a higher one is answered `protocol_mismatch`.

After the handshake, `broker/GetPipe` grants `c:wb.request`, whose one method is
`http.fetch`. Its `path` must be relative: the pipe is locked to the product's own domain,
which is also why nothing here is a general-purpose proxy.

# The endpoints

`/v2/billing/meter/checkin-activity-status` reports the panel -- `active`,
`today_checked_in`, `streak_days`, `daily_credit` -- and `/v2/billing/meter/daily-checkin`
claims it, answering `{"credit": 100, "streak_days": 45}`. A second claim the same day
answers `code 10001` instead, which is the idempotent "already claimed".
"""

import base64
import hashlib
import hmac
import io
import json
import os
import secrets
import subprocess
import time

STATUS_PATH = "/v2/billing/meter/checkin-activity-status"
CLAIM_PATH = "/v2/billing/meter/daily-checkin"
PROTOCOL = 1
DISCOVERY = os.path.join(".workbuddy", "wbipc", "endpoint.json")
ALREADY_CODE = 10001
#: How long a freshly started client is dialled before the run gives up on it. This is a
#: readiness wait, not a budget: the pipe either answers or the run says it did not.
DIAL_SECONDS = 30


def discovery_path():
    return os.path.join(os.path.expanduser("~"), DISCOVERY)


def client_executable():
    """The client's own program, which is the only thing that can mint the device token."""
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
    """Start the client in the background.

    # Contract

    Detached, so the daily run ends whether or not the client does. A client already
    running is left alone: two instances would fight over the same session file.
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


def _registered_installations():
    """Install directories the uninstall record names, on Windows.

    # Contract

    The client's own installer records where it put itself, so the record is read rather
    than a set of directories guessed: WorkBuddy installs under a directory this file
    cannot name in advance (`C:\\SoftWare\\WorkBuddy` on this machine, not under
    `Program Files`), and a guess that misses reports a missing client that is there.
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
                                location = value.split(",")[0] if field == "DisplayIcon" else value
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


def _transcript(role, endpoint, client_nonce, server_nonce):
    """The bytes both sides sign: role, protocol, endpoint and both nonces, length-prefixed."""
    parts = (("wbipc-s" if role == "server" else "wbipc-c"), str(PROTOCOL), endpoint,
             client_nonce, server_nonce)
    joined = b""
    for part in parts:
        data = part.encode("utf-8")
        joined += len(data).to_bytes(4, "big") + data
    return joined


def _proof(ticket, role, endpoint, client_nonce, server_nonce):
    message = _transcript(role, endpoint, client_nonce, server_nonce)
    digest = hmac.new(ticket.encode("utf-8"), message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


class _Pipe:
    """One authenticated session with the client's broker."""

    def __init__(self, endpoint, ticket):
        self.endpoint = endpoint
        self.ticket = ticket
        self.raw = io.FileIO(endpoint, "r+b")
        self.reader = io.BufferedReader(self.raw)
        self.counter = 0
        self.channel = ""

    def send(self, frame):
        self.raw.write((json.dumps(frame) + "\n").encode("utf-8"))

    def receive(self):
        line = self.reader.readline()
        if not line:
            raise RuntimeError("the WorkBuddy pipe closed before answering")
        return json.loads(line.decode("utf-8", "replace"))

    def handshake(self):
        client_nonce = base64.urlsafe_b64encode(secrets.token_bytes(16)).decode("ascii").rstrip("=")
        self.send({"type": "session_hello", "protocol_min": PROTOCOL, "protocol_max": PROTOCOL,
                   "client_nonce": client_nonce,
                   "ticket_id": hashlib.sha256(self.ticket.encode("utf-8")).hexdigest()[:16]})
        challenge = self.receive()
        if challenge.get("type") != "session_challenge":
            raise RuntimeError(f"the WorkBuddy pipe refused the greeting: "
                               f"{challenge.get('code') or challenge}")
        self.send({"type": "session_prove",
                   "client_proof": _proof(self.ticket, "client", self.endpoint,
                                          client_nonce, challenge.get("server_nonce", ""))})
        ack = self.receive()
        if ack.get("type") != "session_hello_ack":
            raise RuntimeError(f"the WorkBuddy pipe refused the proof: "
                               f"{ack.get('code') or ack}")
        self.send({"jsonrpc": "2.0", "id": self._next(), "method": "broker/GetPipe",
                   "params": {"pipe": "wb.request"}})
        granted = self.receive().get("result") or {}
        self.channel = granted.get("channel") or ""
        if not self.channel:
            raise RuntimeError(f"the WorkBuddy pipe granted no http.fetch channel: {granted}")
        return self

    def fetch(self, path, method="POST", body="{}"):
        """Ask the client to make one request inside its own domain."""
        self.send({"jsonrpc": "2.0", "id": self._next(), "mode": "call",
                   "method": f"{self.channel}/http.fetch",
                   "params": {"path": path, "method": method,
                              "headers": {"content-type": "application/json"}, "body": body}})
        answer = self.receive()
        result = answer.get("result") or answer
        if answer.get("error"):
            raise RuntimeError(f"the WorkBuddy pipe refused {path}: {answer['error']}")
        text = base64.b64decode(result.get("body_b64") or "").decode("utf-8", "replace")
        try:
            return result.get("status"), json.loads(text) if text else None
        except ValueError:
            raise RuntimeError(f"the WorkBuddy pipe answered {path} with no JSON: {text[:160]}")

    def _next(self):
        self.counter += 1
        return self.counter

    def close(self):
        try:
            self.reader.close()
        except OSError:
            pass


def connect():
    """A pipe session, starting the client first when nothing is listening."""
    path = discovery_path()
    if not _dial(path):
        launch()
        if not _dial(path):
            raise LookupError(
                f"the WorkBuddy client did not open {path} after being started; "
                "sign in to it once, then run this again")
    with open(path, encoding="utf-8") as handle:
        found = json.load(handle)
    return _Pipe(found["endpoint"], found["ticket"]).handshake()


def _dial(path):
    """Wait until the pipe answers, then say so; a client that never answers is `False`."""
    deadline = time.monotonic() + DIAL_SECONDS
    while True:
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as handle:
                    found = json.load(handle)
                probe = io.FileIO(found["endpoint"], "r+b")
                probe.close()
                return True
            except (OSError, ValueError, KeyError):
                pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)


def status():
    """What today's check-in stands at, without claiming anything."""
    return _check(claim_today=False)


def claim():
    """Claim today's credits once, when the panel says they are unclaimed."""
    return _check(claim_today=True)


def _facts(panel):
    panel = panel if isinstance(panel, dict) else {}
    return {"streak_days": panel.get("streak_days"), "credits": panel.get("daily_credit")}


def _check(claim_today):
    try:
        pipe = connect()
    except (LookupError, RuntimeError, OSError) as error:
        return 1, {"result": "NO_AUTH", "report": str(error)}
    try:
        code, answer = pipe.fetch(STATUS_PATH)
        if code != 200 or not isinstance(answer, dict):
            return 1, {"result": "ERROR", "report": f"workbuddy status answered HTTP {code}"}
        if answer.get("code") not in (0, None):
            return 1, {"result": "ERROR",
                       "report": f"workbuddy status refused: {answer.get('msg') or answer.get('code')}"}
        panel = answer.get("data") or {}
        if panel.get("active") is False:
            return 0, {"result": "INACTIVE", "report": "the WorkBuddy check-in activity is not open"}
        facts = _facts(panel)
        if panel.get("today_checked_in"):
            return 0, dict({"result": "ALREADY",
                            "report": f"already claimed today (streak {panel.get('streak_days')})"}, **facts)
        if not claim_today:
            return 0, dict({"result": "PENDING",
                            "report": f"{panel.get('daily_credit')} credits unclaimed "
                                      f"(streak {panel.get('streak_days')})"}, **facts)

        code, answer = pipe.fetch(CLAIM_PATH)
        if code != 200 or not isinstance(answer, dict):
            return 1, {"result": "ERROR", "report": f"workbuddy claim answered HTTP {code}"}
        result = answer.get("data") or {}
        if answer.get("code") == 0 and result.get("credit") is not None:
            return 0, dict({"result": "CLAIMED",
                            "report": f"claimed {result.get('credit')} credits "
                                      f"(streak {result.get('streak_days')})"},
                           **{"streak_days": result.get("streak_days"),
                              "credits": result.get("credit")})
        if answer.get("code") == ALREADY_CODE:
            return 0, dict({"result": "ALREADY", "report": "already claimed today"}, **facts)
        return 1, {"result": "ERROR",
                   "report": f"claim failed: {answer.get('msg') or json.dumps(answer)[:160]}"}
    finally:
        pipe.close()
