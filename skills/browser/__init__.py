"""Drive a resident browser through stateful Python objects over its device daemon.

    import browser

    b = browser.start()             # our own Edge, driven by the browser:own device daemon
    t = b.open("https://example.com")
    t.text()                        # the page's visible text, a str
    t.snapshot()                    # accessibility tree with ref ids on interactive nodes
    t.find("价格")                   # matching nodes: [{"ref", "role", "name", "context", ...}]
    t.click(ref_or_css)             # click by ref or css selector; t.changed / t.changes record effect
    t.type(ref_or_css, "文字")       # fill by ref or css selector
    t.shot()                        # a screenshot path
    b.tabs()                        # every open tab, each a Tab
    b.tab("login.live.com")         # the first tab whose url contains the text
    b.cookies("example.com")        # what the browser holds
    b.stop()

The browser is owned by an independent device daemon (device identity
``browser:own``), not by this client: closing a facade connection leaves the
daemon and its browser running. A Browser is one daemon client connection; a
Tab is one CDP target id. The objects hold the handles, so two tabs live side
by side with no hidden "current tab".

A command call carries JSON, so a function that answers with an object is
refused there and named as something to use in PTC (`run_code`), where the
answer stays the object itself.
"""

import asyncio
import json
import os
import shutil
import subprocess
import threading

from gongga_device.errors import DeviceError
from gongga_device.manager import submit_close
from gongga_device.client import SyncDeviceClient, wait_closed
from gongga_device.registry import paths_for, public_record, read_record, record_live

#: Where the lifecycle script sits: this package's own directory.
HERE = os.path.dirname(os.path.abspath(__file__))
HOME_DIR = os.environ.get(
    "BROWSER_HOME", os.path.join(os.path.expanduser("~"), ".agents", "browser")
)
DEVICE = "browser:own"
ADAPTER_SPEC = "skills.browser.adapter:BrowserAdapter"

WRITE_METHODS = frozenset({"open", "goto", "click", "type", "press", "seed"})


class Refused(RuntimeError):
    """The browser or its daemon refused, said in one line."""


def _lifecycle(verb, *rest):
    """Run one lifecycle verb: its text is the answer, a failure raises it."""
    bash = shutil.which("bash")
    if bash is None:
        raise Refused("no bash on PATH; the lifecycle script needs it")
    done = subprocess.run(
        [
            bash,
            os.path.join(HERE, "lifecycle.sh"),
            verb,
            *(str(word) for word in rest if word is not None),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    text = "\n".join(
        part.strip() for part in (done.stdout, done.stderr) if part.strip()
    )
    if done.returncode != 0:
        raise Refused(text or f"lifecycle {verb} exited {done.returncode}")
    return text


def _await(coro):
    """Run a coroutine to completion from any calling thread, loop or not."""
    box = {}

    def runner():
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:
            box["error"] = exc

    thread = threading.Thread(target=runner)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _refused_from(error):
    data = getattr(error, "data", None)
    if isinstance(data, dict) and data.get("holder") is not None:
        reason = data.get("reason", "lease_required")
        return Refused(f"{reason}: {error.message}; holder={json.dumps(data['holder'], ensure_ascii=False)}")
    return Refused(str(getattr(error, "message", error)))


def start():
    """Start (or attach to) the browser:own device daemon and answer a Browser."""
    browser = Browser(mode="own")
    browser._ensure_client()
    attached = browser._request_raw("attach", attach=True)
    state = attached.get("state") or {}
    browser.port = state.get("port")
    return browser


def attach(port=None):
    """Attach to the user's running browser (not wired to the device daemon yet)."""
    raise Refused(
        "attach mode is not wired to the browser device daemon yet; "
        "browser.start() drives this skill's own browser"
    )


def status():
    """Whether the browser:own daemon is up, its browser port, and daemon facts."""
    paths = paths_for(DEVICE)
    record = read_record(paths)
    live = record_live(record)
    up = bool(live and record.get("state") == "ready")
    port = None
    if up:
        try:
            with SyncDeviceClient.open(
                DEVICE, create=False, client_label="browser-status"
            ) as client:
                state = client.attach().get("state") or {}
                port = state.get("port")
        except DeviceError:
            port = None
    return {
        "up": up,
        "port": port,
        "mode": "own" if up else None,
        "device": DEVICE,
        "daemon": public_record(record) if live else None,
    }


def doctor():
    """Whether this machine can be driven at all: a browser, uv, bash."""
    return _lifecycle("doctor")


def stop():
    """Close the device daemon (stopping its owned browser) and clean up."""
    try:
        record = submit_close(DEVICE)
        if record.get("state") == "stopping":
            _await(wait_closed(DEVICE))
    except DeviceError as exc:
        raise _refused_from(exc) from None
    _lifecycle("stop")
    return "browser device daemon and its owned browser stopped"


def close(profile=None):
    """Close the device daemon and the browser it started."""
    return stop()


class Browser:
    """A browser client connection to the browser:own device daemon."""

    def __init__(self, port=None, mode="own"):
        self.port = port
        self.mode = mode
        self._client = None
        self._lease_token = None

    def __repr__(self):
        return f"Browser(port={self.port}, mode={self.mode!r})"

    def _ensure_client(self):
        if self._client is None:
            try:
                client = SyncDeviceClient.open(
                    DEVICE,
                    adapter=ADAPTER_SPEC,
                    client_label="browser-facade",
                    create=True,
                )
            except DeviceError as exc:
                raise _refused_from(exc) from None
            self._client = client
        return self._client

    def _request_raw(self, method, attach=False, params=None, lease_token=None):
        client = self._ensure_client()
        try:
            if attach:
                return client.attach()
            return client.request(method, params or {}, lease_token=lease_token)
        except DeviceError as exc:
            raise _refused_from(exc) from None

    def _request(self, method, params=None):
        return self._request_raw(method, params=params)

    def _write(self, method, params):
        self._ensure_client()
        if self._lease_token is None:
            result = self.acquire_lease()
            if not result.get("granted"):
                holder = result.get("holder")
                reason = result.get("reason", "lease_held")
                raise Refused(
                    f"{reason}: {result.get('message', 'lease refused')}; "
                    f"holder={json.dumps(holder, ensure_ascii=False)}"
                )
            self._lease_token = result.get("token") or self._client.lease_token
        return self._request_raw(
            method, params=params, lease_token=self._lease_token
        )

    def acquire_lease(self, metadata=None):
        """Acquire the single-writer lease on this connection; returns daemon facts."""
        client = self._ensure_client()
        try:
            result = client.acquire_lease(
                metadata or {"label": "browser-facade", "pid": os.getpid()}
            )
        except DeviceError as exc:
            raise _refused_from(exc) from None
        if result.get("granted"):
            self._lease_token = result["token"]
        return result

    def release_lease(self):
        """Release the write lease held by this connection."""
        if self._client is None:
            return {"released": False, "reason": "not_connected"}
        try:
            result = self._client.release_lease(self._lease_token)
        except DeviceError as exc:
            raise _refused_from(exc) from None
        self._lease_token = None
        return result

    def disconnect(self):
        """Close only this facade's daemon connection; the daemon keeps running."""
        if self._client is not None:
            self._client.close()
            self._client = None
        self._lease_token = None

    def open(self, url):
        """Open a url in a new tab and answer that Tab."""
        return Tab(self, self._write("open", {"url": url}))

    def tabs(self):
        """Every open tab, each a Tab."""
        return [Tab(self, row) for row in self._request("tabs")["tabs"]]

    def tab(self, url):
        """The first tab whose url contains `url`."""
        for tab in self.tabs():
            if url in tab.url:
                return tab
        raise Refused(f"no tab whose url contains {url!r}")

    def cookies(self, domain=None):
        """The cookies this browser holds, all of them or only `domain`'s."""
        return self._request("cookies", {"domain": domain})["cookies"]

    def sniff(self, domain=None, out_path=None):
        """Copy this browser's cookies to a jar file; reading only, nothing is cleared."""
        return self._request(
            "sniff", {"domain": domain, "out": out_path}
        )["path"]

    def seed(self, source=None):
        """Put a jar file's cookies into this browser; the answer is how many."""
        return self._write("seed", {"source": source})["count"]

    def stop(self):
        """Stop the device daemon and the browser it started."""
        self.disconnect()
        return stop()

    def close(self, profile=None):
        """Close the device daemon and the browser it started."""
        return self.stop()


class Tab:
    """One browser tab, by its CDP target id; `url` and `title` are as of the last call."""

    def __init__(self, browser, answer):
        self._browser = browser
        if isinstance(answer, str):
            self._target = answer
            self.url = ""
            self.title = ""
        else:
            self._target = answer["target"]
            self.url = answer.get("url", "")
            self.title = answer.get("title", "")
        self.changed = False
        self.changes = {}

    def __repr__(self):
        return f"Tab(url={self.url!r}, title={self.title!r})"

    def _call(self, method, params=None):
        params = dict(params or {})
        params["target"] = self._target
        if method in WRITE_METHODS:
            answer = self._browser._write(method, params)
        else:
            answer = self._browser._request(method, params)
        self.url = answer.get("url", self.url)
        self.title = answer.get("title", self.title)
        return answer

    def goto(self, url):
        """Navigate this tab to a url; the tab stays the same object."""
        self._call("goto", {"url": url})
        return self

    def text(self):
        """The visible text of the tab."""
        return self._call("text")["text"]

    def html(self, out_path=None):
        """The raw html of the tab, written to a file; the answer is the path."""
        return self._call("html", {"out": out_path})["path"]

    def snapshot(self, box=False):
        """The compact accessibility tree: [{role, name?, ref?, children?, box?}, ...].

        Every interactive node carries a durable `ref` that stays valid while
        that DOM node lives in this tab. With `box=True` each ref entry also
        carries `box` in viewport CSS pixels.
        """
        return self._call("snapshot", {"box": box})["tree"]

    def find(self, text=None):
        """Snapshot nodes containing `text` (all interactive nodes when omitted).

        Each item is `{"ref", "role", "name", "text", "context"}` plus `"href"` on links.
        """
        return self._call("find", {"text": text})["matches"]

    def click(self, target):
        """Click a ref from snapshot/find or a css selector; returns self, with `changed` and `changes` set."""
        answer = self._call("click", {"element": target})
        self.changed = answer.get("changed", False)
        self.changes = answer.get("changes", {})
        return self

    def type(self, target, text):
        """Fill a ref from snapshot/find or a css selector with `text`; returns self with `changed`/`changes`."""
        answer = self._call("type", {"element": target, "text": text})
        self.changed = answer.get("changed", False)
        self.changes = answer.get("changes", {})
        return self

    def press(self, key):
        """Press one key: `Enter`, `Control+L`, ..."""
        self._call("press", {"key": key})
        return self

    def shot(self, scale=1.0):
        """A screenshot of the tab; the answer is the image path."""
        return self._call("shot", {"scale": scale})["image"]
