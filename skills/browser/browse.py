# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "playwright==1.63.0",
# ]
# ///
"""Drive the browser this skill started: one CDP connection, one action, one JSON answer.

    browse.py [--port P] [--target T] <verb> [...]

Every verb prints one JSON object on stdout:

    open <url>              a new tab -> {target, url, title}
    goto <url>              navigate the targeted tab
    text                    {..., text}
    html [--out <path>]     {..., path}
    click <selector>        {target, url, title}
    type <selector> <text>  {target, url, title}
    press <key>             {target, url, title}
    shot [--scale S]        {..., image}
    find [text]             {..., links: [{text, href}]}
    tabs                    {tabs: [{target, url, title}]}
    cookies [domain]        {cookies}
    sniff [--domain] [--out]  {path, count}
    seed [--from]           {count, path}

A tab is its CDP target id: `--target` acts on that tab and no other, and
without it the newest tab is meant. The browser is not started here: `start`
owns that, this connects to `--port` or the port start/attach recorded, and
says so plainly when nothing answers.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile

HOME_DIR = os.environ.get("BROWSER_HOME", os.path.join(os.path.expanduser("~"), ".agents", "browser"))
PORT_FILE = os.path.join(HOME_DIR, "port")
MODE_FILE = os.path.join(HOME_DIR, "mode")
# The cookie jar: every cookie a browser held, as playwright spells it. It is a
# secret as much as a key is, so it lives in this home and nowhere near a repo.
JAR_FILE = os.path.join(HOME_DIR, "cookies.json")


def note(line):
    print(line, file=sys.stderr, flush=True)


def emit(answer):
    print(json.dumps(answer, ensure_ascii=False), flush=True)
    return 0


def first_line(exc):
    """The one line of a playwright error that says what went wrong.

    The traceback below it is the driver's own noise: an action that timed out
    says "waiting for locator" in its first line, and the rest is the same
    sentence repeated with a call log.
    """
    text = str(exc).strip()
    if not text:
        return type(exc).__name__
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("Call log"):
            return line
    return type(exc).__name__


def port():
    """The port start/attach recorded, or None."""
    try:
        with open(PORT_FILE, encoding="utf-8") as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return None


def mode():
    """Whose browser the recorded port is: `own` unless `attach` recorded otherwise."""
    try:
        with open(MODE_FILE, encoding="utf-8") as handle:
            return handle.read().strip() or "own"
    except OSError:
        return "own"


def connect(pw, number=None):
    """The browser, or a message that says which step failed.

    # Invariant

    Two doors, tried in order, whichever browser this is. A browser started with a
    port of its own answers HTTP discovery on that port, so playwright finds the
    targets itself. A real user profile is reached through
    edge://inspect/#remote-debugging, and that server speaks CDP on a bare
    websocket with no discovery endpoint beside it. Asking both in that order is
    what lets one code path drive either, without asking which it is.
    """
    number = number or port()
    if number is None:
        raise SystemExit("no browser recorded; run 'start' or 'attach' first")
    failure = None
    for endpoint in ("http://127.0.0.1:%d" % number,
                     "ws://127.0.0.1:%d/devtools/browser" % number):
        try:
            return pw.chromium.connect_over_cdp(endpoint)
        except Exception as exc:
            failure = exc
    hint = ('; tick "Allow remote debugging for this browser instance" at '
            "edge://inspect/#remote-debugging and answer Allow on the prompt") if mode() == "attached" else (
            "; run 'start'")
    raise SystemExit("cannot reach the browser on port %d (%s)%s" % (number, first_line(failure), hint))


def all_pages(browser):
    return [page for context in browser.contexts for page in context.pages]


def target_of(page):
    """The page's CDP target id: the handle a Tab holds across calls."""
    session = page.context.new_cdp_session(page)
    try:
        return session.send("Target.getTargetInfo")["targetInfo"]["targetId"]
    finally:
        session.detach()


def locate(browser, target):
    """The page `target` names, or the newest tab when nothing is named.

    # Invariant

    A target id belongs to a tab of one browser process. When no page carries it
    the tab is gone -- closed, or the browser restarted -- and that is said as
    itself rather than acting on some other tab.
    """
    pages = all_pages(browser)
    if target is None:
        if not pages:
            raise SystemExit("the browser has no tab open")
        return pages[-1]
    for page in pages:
        try:
            if target_of(page) == target:
                return page
        except Exception:
            continue
    raise SystemExit("the tab is gone: closed, or the browser restarted; open a new one")


def describe(page, target=None):
    return {"target": target or target_of(page), "url": page.url, "title": page.title()}


def main(argv):
    parser = argparse.ArgumentParser(prog="browse.py", description="drive this machine's browser")
    parser.add_argument("--port", type=int)
    parser.add_argument("--target")
    sub = parser.add_subparsers(dest="cmd")
    p = sub.add_parser("open", help="open a url in a new tab")
    p.add_argument("url")
    p = sub.add_parser("goto", help="navigate the tab to a url")
    p.add_argument("url")
    p = sub.add_parser("text", help="the visible text of the tab")
    p = sub.add_parser("html", help="the raw html, to a file")
    p.add_argument("--out")
    p = sub.add_parser("click", help="click the first match of a css selector")
    p.add_argument("selector")
    p = sub.add_parser("type", help="type into the first match of a css selector")
    p.add_argument("selector")
    p.add_argument("text")
    p = sub.add_parser("press", help="press a key")
    p.add_argument("key")
    p = sub.add_parser("shot", help="a screenshot")
    p.add_argument("--scale", type=float, default=1.0)
    p = sub.add_parser("cookies", help="what the browser holds")
    p.add_argument("domain", nargs="?")
    p = sub.add_parser("sniff", help="copy this browser's cookies to a jar file")
    p.add_argument("--domain", help="only cookies whose domain contains this")
    p.add_argument("--out", help="where the jar goes (default: this skill's home)")
    p = sub.add_parser("seed", help="put a jar file's cookies into this browser")
    p.add_argument("--from", dest="source", help="the jar (default: this skill's home)")
    p = sub.add_parser("tabs", help="what is open")
    p = sub.add_parser("find", help="the links on the page, with their text")
    p.add_argument("text", nargs="?")

    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return 0

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = connect(pw, args.port)
        try:
            if args.cmd == "open":
                page = browser.contexts[0].new_page()
                page.goto(args.url, wait_until="domcontentloaded", timeout=60000)
                return emit(describe(page))

            if args.cmd == "tabs":
                return emit({"tabs": [describe(page) for page in all_pages(browser)]})

            if args.cmd == "cookies":
                found = browser.contexts[0].cookies()
                if args.domain:
                    found = [c for c in found if args.domain in c["domain"]]
                return emit({"cookies": found})

            if args.cmd == "sniff":
                # Reading, never clearing: the jar is a copy, and the browser it
                # came from keeps everything it had.
                jar = [cookie for context in browser.contexts for cookie in context.cookies()]
                if args.domain:
                    jar = [c for c in jar if args.domain in c.get("domain", "")]
                path = args.out or JAR_FILE
                os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                with open(path, "w", encoding="utf-8") as handle:
                    json.dump(jar, handle, ensure_ascii=False, indent=1)
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
                note("the jar holds live sessions: keep it off any repository")
                return emit({"path": path, "count": len(jar)})

            if args.cmd == "seed":
                path = args.source or JAR_FILE
                try:
                    with open(path, encoding="utf-8") as handle:
                        jar = json.load(handle)
                except (OSError, ValueError) as exc:
                    raise SystemExit("cannot read the jar %s (%s); run 'browse sniff' in the "
                                     "browser that has the sessions" % (path, exc))
                if not isinstance(jar, list):
                    raise SystemExit("%s is not a jar: expected the list 'browse sniff' writes" % path)
                for context in browser.contexts:
                    context.add_cookies(jar)
                return emit({"count": len(jar), "path": path})

            page = locate(browser, args.target)
            target = args.target or target_of(page)
            try:
                page.bring_to_front()
            except Exception:
                pass

            if args.cmd == "goto":
                page.goto(args.url, wait_until="domcontentloaded", timeout=60000)
                return emit(describe(page, target))

            if args.cmd == "text":
                text = page.evaluate("document.body ? document.body.innerText : ''")
                return emit({**describe(page, target), "text": text})

            if args.cmd == "html":
                path = args.out or os.path.join(tempfile.gettempdir(), "browse-%d.html" % os.getpid())
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(page.content())
                return emit({**describe(page, target), "path": path})

            if args.cmd == "click":
                try:
                    page.click(args.selector, timeout=15000)
                except Exception as exc:
                    raise SystemExit("cannot click %s: %s" % (args.selector, first_line(exc)))
                return emit(describe(page, target))

            if args.cmd == "type":
                try:
                    page.fill(args.selector, args.text, timeout=15000)
                except Exception as exc:
                    raise SystemExit("cannot type into %s: %s" % (args.selector, first_line(exc)))
                return emit(describe(page, target))

            if args.cmd == "press":
                page.keyboard.press(args.key)
                return emit(describe(page, target))

            if args.cmd == "shot":
                image_path = os.path.join(tempfile.gettempdir(), "browse-%d.png" % os.getpid())
                page.screenshot(path=image_path, scale="css" if args.scale == 1.0 else "device")
                return emit({**describe(page, target), "image": image_path})

            if args.cmd == "find":
                links = page.evaluate(
                    "Array.from(document.querySelectorAll('a')).map(a => "
                    "({text: (a.innerText||'').trim().slice(0,120), href: a.href})).filter(a => a.text)"
                )
                if args.text:
                    links = [link for link in links if args.text.lower() in link["text"].lower()]
                return emit({**describe(page, target), "links": links})
        finally:
            # The browser belongs to whoever started it: closing the connection
            # must not close the browser.
            try:
                browser.close()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (LookupError, RuntimeError, ValueError, OSError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        sys.exit(1)
