"""ResourceAdapter driving this skill's own browser over one persistent CDP connection."""

import asyncio
import contextlib
import json
import logging
import os
import shutil
import subprocess
import sys

from gongga_device.adapter import ResourceAdapter
from gongga_device.errors import DeviceError

from . import browse

LOGGER = logging.getLogger(__name__)
HERE = os.path.dirname(os.path.abspath(__file__))
BROWSE_SCRIPT = os.path.join(HERE, "browse.py")

WRITE_METHODS = frozenset({"open", "goto", "click", "type", "press", "seed"})
READ_METHODS = frozenset(
    {"text", "html", "find", "snapshot", "shot", "tabs", "cookies", "sniff"}
)


def _lifecycle_text(verb):
    bash = shutil.which("bash")
    if bash is None:
        raise DeviceError("no bash on PATH; the lifecycle script needs it")
    done = subprocess.run(
        [bash, os.path.join(HERE, "lifecycle.sh"), verb],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    text = "\n".join(
        part.strip() for part in (done.stdout, done.stderr) if part.strip()
    )
    if done.returncode != 0:
        raise DeviceError(
            text or f"lifecycle {verb} exited {done.returncode}", -32040
        )
    return text


def _ensure_playwright_site():
    """Put playwright's uv-resolved site-packages on sys.path for this Python ABI."""
    uv = shutil.which("uv")
    if uv is None:
        raise DeviceError("no uv on PATH; the browser driver needs uv")
    major_minor = f"{sys.version_info.major}.{sys.version_info.minor}"
    env = os.environ.copy()
    env["BROWSER_ENV_JSON"] = "1"
    done = subprocess.run(
        [
            uv,
            "run",
            "--quiet",
            "--no-project",
            "--python",
            major_minor,
            "--script",
            BROWSE_SCRIPT,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    if done.returncode != 0:
        raise DeviceError(
            "cannot resolve the browser driver environment: "
            + (done.stderr.strip() or done.stdout.strip()),
            -32040,
        )
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    try:
        info = json.loads(lines[-1])
    except (IndexError, ValueError) as exc:
        raise DeviceError(
            f"driver environment probe printed no JSON: {done.stdout[:200]!r}",
            -32040,
        ) from exc
    # Invariant: playwright imports greenlet's C extension, whose ABI is this exact Python minor version.
    if info.get("version") != major_minor or not info.get("site"):
        raise DeviceError(
            f"driver environment is Python {info.get('version')}, daemon runs {major_minor}",
            -32040,
        )
    for directory in reversed(info["site"]):
        if directory not in sys.path:
            sys.path.insert(0, directory)


class BrowserAdapter(ResourceAdapter):
    """Owns one resident own-mode browser and emits its CDP events."""

    def __init__(self):
        self.emit = None
        self.port = None
        self.pw = None
        self.browser = None
        self.browser_session = None
        self.pages = {}
        self.sessions = {}
        self.titles = {}
        self._page_ids = {}
        self._watching = set()
        self._tasks = set()
        self._closed = False

    async def start(self, emit):
        self.emit = emit
        await asyncio.to_thread(_lifecycle_text, "start")
        port = browse.port()
        if port is None:
            raise DeviceError("lifecycle start recorded no browser port", -32040)
        if browse.mode() != "own":
            raise DeviceError(
                "recorded browser is attached, not owned by this skill", -32040
            )
        await asyncio.to_thread(_ensure_playwright_site)
        from playwright.async_api import async_playwright

        self.pw = await async_playwright().start()
        try:
            self.browser = await browse.connect(self.pw, port)
        except SystemExit as exc:
            raise DeviceError(str(exc), -32040) from None
        self.port = port
        self.browser_session = await self.browser.new_browser_cdp_session()
        await self.browser_session.send(
            "Target.setDiscoverTargets", {"discover": True}
        )
        self.browser_session.on(
            "Target.targetDestroyed", self._target_destroyed_callback()
        )
        for context in self.browser.contexts:
            context.on(
                "page",
                lambda page: self._schedule(self._watch_page(page)),
            )
        await self._sync_pages()

    def _schedule(self, coroutine):
        task = asyncio.get_running_loop().create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _publish(self, event, payload):
        if self.emit is not None and not self._closed:
            with contextlib.suppress(Exception):
                await self.emit(event, payload)

    def _page_event_callback(self, event, target_id):
        def callback(data):
            payload = {"target": target_id}
            if isinstance(data, dict):
                payload.update(data)
            self._schedule(self._publish(event, payload))

        return callback

    def _target_destroyed_callback(self):
        def callback(data):
            payload = dict(data) if isinstance(data, dict) else {}
            target_id = payload.get("targetId")
            payload["target"] = target_id
            self._schedule(self._publish("target_destroyed", payload))
            if target_id in self.sessions:
                self._drop_target(target_id)

        return callback

    def _drop_target(self, target_id):
        page = self.pages.pop(target_id, None)
        self._page_ids.pop(id(page), None)
        session = self.sessions.pop(target_id, None)
        self.titles.pop(target_id, None)
        if session is not None:
            self._schedule(self._detach_quietly(session))

    async def _detach_quietly(self, session):
        with contextlib.suppress(Exception):
            await session.detach()

    async def _watch_page(self, page):
        if id(page) in self._page_ids:
            return self._page_ids[id(page)]
        if id(page) in self._watching or page.is_closed():
            return None
        self._watching.add(id(page))
        try:
            session = await page.context.new_cdp_session(page)
            try:
                target_id = (await session.send("Target.getTargetInfo"))[
                    "targetInfo"
                ]["targetId"]
                await session.send("Page.enable")
                title = await page.title()
            except Exception:
                await self._detach_quietly(session)
                raise
            session.on(
                "Page.javascriptDialogOpening",
                self._page_event_callback("dialog_opening", target_id),
            )
            session.on(
                "Page.loadEventFired",
                self._page_event_callback("load", target_id),
            )
            self.pages[target_id] = page
            self.sessions[target_id] = session
            self.titles[target_id] = title
            self._page_ids[id(page)] = target_id
            return target_id
        finally:
            self._watching.discard(id(page))

    async def _sync_pages(self):
        if self.browser is None:
            return
        for page in list(self.pages.values()):
            if page.is_closed():
                for target_id, cached in list(self.pages.items()):
                    if cached is page:
                        self._drop_target(target_id)
        watched = list(self.pages.values())
        for page in browse.all_pages(self.browser):
            if page.is_closed() or page in watched:
                continue
            target_id = await self._watch_page(page)
            watched.append(self.pages[target_id])

    def snapshot(self):
        tabs = []
        for target_id, page in self.pages.items():
            if page.is_closed():
                continue
            tabs.append(
                {
                    "target": target_id,
                    "url": page.url,
                    "title": self.titles.get(target_id, ""),
                }
            )
        return {"tabs": tabs, "port": self.port, "mode": "own"}

    def requires_lease(self, method, params):
        if method in WRITE_METHODS:
            return True
        if method in READ_METHODS:
            return False
        raise DeviceError(f"unknown browser method: {method}", -32601)

    async def handle(self, method, params, context):
        params = params or {}
        self.requires_lease(method, params)
        try:
            if method == "open":
                answer = await browse.do_open(
                    self.browser, params["url"], prepare=self._watch_page
                )
            else:
                answer = await browse.dispatch(self.browser, method, params)
            await self._sync_pages()
            if "target" in answer and "title" in answer:
                self.titles[answer["target"]] = answer["title"]
            for row in answer.get("tabs", []):
                if "target" in row and "title" in row:
                    self.titles[row["target"]] = row["title"]
            return answer
        except SystemExit as exc:
            raise DeviceError(str(exc), -32040) from None
        except DeviceError:
            raise
        except Exception as exc:
            raise DeviceError(browse.first_line(exc), -32040) from exc

    async def close(self):
        if self._closed:
            return
        self._closed = True
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        for session in list(self.sessions.values()):
            await self._detach_quietly(session)
        self.sessions.clear()
        self.pages.clear()
        if self.browser_session is not None:
            await self._detach_quietly(self.browser_session)
            self.browser_session = None
        if self.browser is not None:
            with contextlib.suppress(Exception):
                await self.browser.close()
            self.browser = None
        if self.pw is not None:
            with contextlib.suppress(Exception):
                await self.pw.stop()
            self.pw = None
        try:
            await asyncio.to_thread(_lifecycle_text, "stop")
        except Exception:
            LOGGER.exception("failed to stop the owned browser on adapter close")
