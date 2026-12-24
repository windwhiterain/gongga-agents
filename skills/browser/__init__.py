"""Drive a resident browser through stateful Python objects.

    import browser

    b = browser.start()             # our own Edge; browser.attach() for the user's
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

A Browser is a CDP port and whose process it is; a Tab is one tab's CDP target
id. The objects hold the handles, so two tabs live side by side with no hidden
"current tab". The lifecycle verbs (start, attach, close, stop, status, doctor)
stay plain functions beside them.

A command call carries JSON, so a function that answers with an object is
refused there and named as something to use in PTC (`run_code`), where the
answer stays the object itself.
"""

import json
import os
import shutil
import socket
import subprocess

#: Where the driver and the lifecycle script sit: this package's own directory.
HERE = os.path.dirname(os.path.abspath(__file__))
HOME_DIR = os.environ.get(
    "BROWSER_HOME", os.path.join(os.path.expanduser("~"), ".agents", "browser")
)
PORT_FILE = os.path.join(HOME_DIR, "port")
MODE_FILE = os.path.join(HOME_DIR, "mode")


class Refused(RuntimeError):
    """The browser or its driver refused, said in one line."""


def _uv(script, arguments):
    """Run browse.py under uv, captured, and answer its JSON line.

    # Invariant

    The child's stdout is captured, never inherited: inside the PTC kernel fd 1
    is the protocol stream, and a driver's output leaking there would corrupt
    the frame. Only the last JSON line is the answer; a refusal is its stderr.
    """
    uv = shutil.which("uv")
    if uv is None:
        raise Refused("no uv on PATH; install it from https://docs.astral.sh/uv/")
    done = subprocess.run(
        [uv, "run", "--quiet", os.path.join(HERE, script), *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if done.returncode != 0:
        raise Refused(
            done.stderr.strip()
            or done.stdout.strip()
            or f"{script} exited {done.returncode}"
        )
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    try:
        return json.loads(lines[-1])
    except (IndexError, ValueError):
        raise Refused(f"{script} printed no JSON: {done.stdout[:200]!r}") from None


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


def _recorded():
    """The (port, mode) start/attach recorded, or None."""
    try:
        with open(PORT_FILE, encoding="utf-8") as handle:
            port = int(handle.read().strip())
    except (OSError, ValueError):
        return None
    try:
        with open(MODE_FILE, encoding="utf-8") as handle:
            mode = handle.read().strip() or "own"
    except OSError:
        mode = "own"
    return port, mode


def _listening(port):
    try:
        with socket.create_connection(("127.0.0.1", port), 1):
            return True
    except OSError:
        return False


def start():
    """Start the browser this skill owns (or find one already up) and answer it."""
    _lifecycle("start")
    recorded = _recorded()
    if recorded is None:
        raise Refused("start answered and no port was recorded")
    return Browser(*recorded)


def attach(port=None):
    """Drive the browser the user is already running, with its consent."""
    _lifecycle("attach", port)
    recorded = _recorded()
    if recorded is None:
        raise Refused("attach answered and no port was recorded")
    return Browser(*recorded)


def status():
    """Whether a browser is up, on which port, and whether it is ours."""
    recorded = _recorded()
    if recorded is None:
        return {"up": False, "port": None, "mode": None}
    port, mode = recorded
    return {"up": _listening(port), "port": port, "mode": mode}


def doctor():
    """Whether this machine can be driven at all: a browser, uv, a port where one is due."""
    return _lifecycle("doctor")


def stop():
    """Stop the browser this skill started; one it merely attached to is left alone."""
    return _lifecycle("stop")


def close(profile=None):
    """Close a browser this skill did not start, the way a person does."""
    return _lifecycle("close", profile)


class Browser:
    """A browser, by the CDP port it answers on and whose process it is."""

    def __init__(self, port, mode="own"):
        self.port = port
        self.mode = mode

    def __repr__(self):
        return f"Browser(port={self.port}, mode={self.mode!r})"

    def _call(self, *words):
        return _uv("browse.py", ["--port", str(self.port), *words])

    def open(self, url):
        """Open a url in a new tab and answer that Tab."""
        return Tab(self, self._call("open", url))

    def tabs(self):
        """Every open tab, each a Tab."""
        return [Tab(self, row) for row in self._call("tabs")["tabs"]]

    def tab(self, url):
        """The first tab whose url contains `url`."""
        for tab in self.tabs():
            if url in tab.url:
                return tab
        raise Refused(f"no tab whose url contains {url!r}")

    def cookies(self, domain=None):
        """The cookies this browser holds, all of them or only `domain`'s."""
        return self._call("cookies", *([domain] if domain else []))["cookies"]

    def sniff(self, domain=None, out_path=None):
        """Copy this browser's cookies to a jar file; reading only, nothing is cleared."""
        words = (
            ["sniff"]
            + (["--domain", domain] if domain else [])
            + (["--out", out_path] if out_path else [])
        )
        return self._call(*words)["path"]

    def seed(self, source=None):
        """Put a jar file's cookies into this browser; the answer is how many."""
        return self._call("seed", *(["--from", source] if source else []))["count"]

    def stop(self):
        """Stop the browser this skill started; one attached is left alone."""
        return stop()

    def close(self, profile=None):
        """Close a browser this skill did not start, the way a person does."""
        return close(profile)


class Tab:
    """One browser tab, by its CDP target id; `url` and `title` are as of the last call."""

    def __init__(self, browser, answer):
        self._browser = browser
        self._target = answer["target"]
        self.url = answer.get("url", "")
        self.title = answer.get("title", "")
        self.changed = False
        self.changes = {}

    def __repr__(self):
        return f"Tab(url={self.url!r}, title={self.title!r})"

    def _call(self, *words):
        answer = self._browser._call("--target", self._target, *words)
        self.url = answer.get("url", self.url)
        self.title = answer.get("title", self.title)
        return answer

    def goto(self, url):
        """Navigate this tab to a url; the tab stays the same object."""
        self._call("goto", url)
        return self

    def text(self):
        """The visible text of the tab."""
        return self._call("text")["text"]

    def html(self, out_path=None):
        """The raw html of the tab, written to a file; the answer is the path."""
        return self._call("html", *(["--out", out_path] if out_path else []))["path"]

    def snapshot(self, box=False):
        """The compact accessibility tree: [{role, name?, ref?, children?, box?}, ...].

        Every interactive node carries a durable `ref` that stays valid while
        that DOM node lives in this tab. With `box=True` each ref entry also
        carries `box` in viewport CSS pixels.
        """
        return self._call("snapshot", *(["--box"] if box else []))["tree"]

    def find(self, text=None):
        """Snapshot nodes containing `text` (all interactive nodes when omitted).

        Each item is `{"ref", "role", "name", "text", "context"}` plus `"href"` on links.
        """
        return self._call("find", *([text] if text is not None else []))["matches"]

    def click(self, target):
        """Click a ref from snapshot/find or a css selector; returns self, with `changed` and `changes` set."""
        answer = self._call("click", target)
        self.changed = answer.get("changed", False)
        self.changes = answer.get("changes", {})
        return self

    def type(self, target, text):
        """Fill a ref from snapshot/find or a css selector with `text`; returns self with `changed`/`changes`."""
        answer = self._call("type", target, text)
        self.changed = answer.get("changed", False)
        self.changes = answer.get("changes", {})
        return self

    def press(self, key):
        """Press one key: `Enter`, `Control+L`, ..."""
        self._call("press", key)
        return self

    def shot(self, scale=1.0):
        """A screenshot of the tab; the answer is the image path."""
        return self._call("shot", "--scale", str(scale))["image"]
