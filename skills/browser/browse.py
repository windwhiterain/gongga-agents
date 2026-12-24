# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "playwright==1.63.0",
# ]
# ///
"""Drive the browser this skill started: shared async verbs plus a CLI wrapper.

    browse.py [--port P] [--target T] <verb> [...]

Every verb prints one JSON object on stdout:

    open <url>              a new tab -> {target, url, title}
    goto <url>              navigate the targeted tab
    text                    {..., text}
    html [--out <path>]     {..., path}
    snapshot [--box]        {..., tree: [{role, name, ref?, children?}]}
    click <target>          {target, url, title, changed, changes}  (ref or css)
    type <target> <text>    {target, url, title, changed, changes}  (ref or css)
    press <key>             {target, url, title}
    shot [--scale S]        {..., image}
    find [text]             {..., matches: [{ref, role, name, text, context, ...}], links}
    tabs                    {tabs: [{target, url, title}]}
    cookies [domain]        {cookies}
    sniff [--domain] [--out]  {path, count}
    seed [--from]           {count, path}

A tab is its CDP target id: `--target` acts on that tab and no other, and
without it the newest tab is meant. The browser is not started here: `start`
owns that, this connects to `--port` or the port start/attach recorded, and
says so plainly when nothing answers.

The `do_*` functions are the one implementation of each verb: both the CLI
below and the device daemon's BrowserAdapter call them on a shared async
playwright connection, so snapshot/ref behavior has a single source.
"""

import argparse
import asyncio
import json
import os
import sys
import tempfile

HOME_DIR = os.environ.get(
    "BROWSER_HOME", os.path.join(os.path.expanduser("~"), ".agents", "browser")
)
PORT_FILE = os.path.join(HOME_DIR, "port")
MODE_FILE = os.path.join(HOME_DIR, "mode")
# The cookie jar: every cookie a browser held, as playwright spells it. It is a
# secret as much as a key is, so it lives in this home and nowhere near a repo.
JAR_FILE = os.path.join(HOME_DIR, "cookies.json")

REF_PREFIX = "ref:"
# Roles the model acts on rather than only reads.
INTERACTIVE_ROLES = frozenset(
    {
        "button",
        "checkbox",
        "columnheader",
        "combobox",
        "gridcell",
        "link",
        "listbox",
        "menuitem",
        "menuitemcheckbox",
        "menuitemradio",
        "option",
        "radio",
        "rowheader",
        "searchbox",
        "slider",
        "spinbutton",
        "switch",
        "tab",
        "textbox",
        "treeitem",
    }
)
# Pure layout wrappers with no name and no ref are hoisted so the tree stays compact.
TRANSPARENT_ROLES = frozenset({"generic", "group", "none", "GenericContainer"})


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


async def connect(pw, number=None, attached=None):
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
    attached_mode = (mode() == "attached") if attached is None else attached
    failure = None
    for endpoint in (
        "http://127.0.0.1:%d" % number,
        "ws://127.0.0.1:%d/devtools/browser" % number,
    ):
        try:
            return await pw.chromium.connect_over_cdp(endpoint)
        except Exception as exc:
            failure = exc
    hint = (
        (
            '; tick "Allow remote debugging for this browser instance" at '
            "edge://inspect/#remote-debugging and answer Allow on the prompt"
        )
        if attached_mode
        else ("; run 'start'")
    )
    raise SystemExit(
        "cannot reach the browser on port %d (%s)%s"
        % (number, first_line(failure), hint)
    )


def all_pages(browser):
    return [page for context in browser.contexts for page in context.pages]


async def target_of(page):
    """The page's CDP target id: the handle a Tab holds across calls."""
    session = await page.context.new_cdp_session(page)
    try:
        return (await session.send("Target.getTargetInfo"))["targetInfo"]["targetId"]
    finally:
        await session.detach()


async def locate(browser, target):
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
            if await target_of(page) == target:
                return page
        except Exception:
            continue
    raise SystemExit(
        "the tab is gone: closed, or the browser restarted; open a new one"
    )


async def describe(page, target=None):
    return {
        "target": target or await target_of(page),
        "url": page.url,
        "title": await page.title(),
    }


def is_ref(value):
    return value.startswith(REF_PREFIX)


async def document_epoch(session):
    """Contract: `performance.timeOrigin` is constant for one document, even across hash changes."""
    return float(
        (await session.send(
            "Runtime.evaluate",
            {
                "expression": "performance.timeOrigin",
                "returnByValue": True,
            },
        ))["result"]["value"]
    )


async def ax_snapshot(session):
    """The non-ignored accessibility tree plus a flat index of named nodes.

    # Invariant

    A ref is `ref:<timeOrigin>:<backendDOMNodeId>`: backend node ids name one DOM
    node while its document lives and can repeat in the next document, so the
    document epoch is part of ref identity. Refs live in no process state.
    """
    raw = (await session.send("Accessibility.getFullAXTree"))["nodes"]
    by_id = {node["nodeId"]: node for node in raw}
    epoch = await document_epoch(session)
    flat = []

    def children_entries(node, ancestors):
        entries = []
        for child_id in node.get("childIds", []):
            child = by_id.get(child_id)
            if child is not None:
                entries.extend(build(child, ancestors))
        return entries

    def build(node, ancestors):
        role = (node.get("role") or {}).get("value") or ""
        # Ignored AX nodes still parent the real controls, so their children are hoisted.
        if node.get("ignored") or role in ("none", "InlineTextBox"):
            return children_entries(node, ancestors)
        name = (node.get("name") or {}).get("value") or ""
        backend_id = node.get("backendDOMNodeId")
        properties = {
            p["name"]: p.get("value", {}).get("value")
            for p in node.get("properties", [])
        }
        interactive = role in INTERACTIVE_ROLES or bool(properties.get("focusable"))
        ref = None
        if backend_id is not None and interactive and role != "RootWebArea":
            ref = "%s%s:%d" % (REF_PREFIX, epoch, backend_id)
        entry = {}
        if role:
            entry["role"] = role
        if name:
            entry["name"] = name
        if ref:
            entry["ref"] = ref
        context = " > ".join("%s (%s)" % (r, n) if n else r for r, n in ancestors)
        flat.append(
            {
                "ref": ref,
                "role": role,
                "name": name,
                "context": context,
                "interactive": interactive,
            }
        )
        child_ancestors = ancestors + [(role, name)] if (role or name) else ancestors
        children = children_entries(node, child_ancestors)
        if ref is None and not name and role in TRANSPARENT_ROLES:
            return children
        if children:
            entry["children"] = children
        return [entry]

    tree = []
    parented = {cid for node in raw for cid in node.get("childIds", [])}
    for root in raw:
        if root["nodeId"] not in parented:
            tree.extend(build(root, []))
    return tree, flat


async def attach_boxes(session, tree):
    """Contract: every entry that has a ref gets a box in viewport CSS pixels."""

    async def apply(entries):
        for entry in entries:
            ref = entry.get("ref")
            if ref:
                try:
                    backend_id = int(ref.rsplit(":", 1)[1])
                    quad = (await session.send(
                        "DOM.getBoxModel", {"backendNodeId": backend_id}
                    ))["model"]["content"]
                    xs, ys = quad[0::2], quad[1::2]
                    entry["box"] = {
                        "x": min(xs),
                        "y": min(ys),
                        "width": max(xs) - min(xs),
                        "height": max(ys) - min(ys),
                    }
                except Exception:
                    # An element outside layout (display:none) has no box model.
                    pass
            await apply(entry.get("children", []))

    await apply(tree)


def stale_ref_message(ref):
    return (
        "ref %s is gone: the element was removed or the page navigated; run snapshot again for fresh refs"
        % ref
    )


async def resolve_ref(session, ref):
    """The CDP objectId for `ref`, or a refusal telling the caller to snapshot again."""
    rest = ref[len(REF_PREFIX) :]
    epoch_text, sep, backend_text = rest.partition(":")
    if not sep or not backend_text.isdigit():
        raise SystemExit("invalid ref %r; take a ref from snapshot or find" % ref)
    try:
        epoch = float(epoch_text)
    except ValueError:
        raise SystemExit(
            "invalid ref %r; take a ref from snapshot or find" % ref
        ) from None
    if await document_epoch(session) != epoch:
        raise SystemExit(stale_ref_message(ref))
    try:
        resolved = await session.send(
            "DOM.resolveNode", {"backendNodeId": int(backend_text)}
        )
    except Exception:
        raise SystemExit(stale_ref_message(ref)) from None
    object_id = resolved.get("object", {}).get("objectId")
    if not object_id:
        raise SystemExit(stale_ref_message(ref))
    return object_id


async def call_on(session, object_id, function):
    answer = await session.send(
        "Runtime.callFunctionOn",
        {
            "objectId": object_id,
            "functionDeclaration": function,
            "returnByValue": True,
        },
    )
    if "exceptionDetails" in answer:
        raise SystemExit(
            "ref evaluation failed: %s"
            % answer["exceptionDetails"].get("text", "exception")
        )
    return answer.get("result", {}).get("value")


async def click_ref(page, session, ref):
    object_id = await resolve_ref(session, ref)
    box = await call_on(
        session,
        object_id,
        "function() { if (!this.isConnected) return null;"
        " this.scrollIntoView({block: 'center', inline: 'center'});"
        " var r = this.getBoundingClientRect();"
        " return {x: r.left + r.width / 2, y: r.top + r.height / 2, w: r.width, h: r.height}; }",
    )
    if not box:
        raise SystemExit(stale_ref_message(ref))
    if box["w"] <= 0 or box["h"] <= 0:
        raise SystemExit(
            "cannot click %s: element has no visible box on the page" % ref
        )
    await page.mouse.click(box["x"], box["y"])


async def type_ref(page, session, ref, text):
    object_id = await resolve_ref(session, ref)
    state = await call_on(
        session,
        object_id,
        "function() { if (!this.isConnected) return {connected: false};"
        " var editable = this.tagName === 'INPUT' || this.tagName === 'TEXTAREA' || this.isContentEditable;"
        " if (!editable) return {connected: true, editable: false, tag: this.tagName};"
        " this.scrollIntoView({block: 'center', inline: 'center'});"
        " this.focus();"
        " if (typeof this.select === 'function') { this.select(); }"
        " else { var range = document.createRange(); range.selectNodeContents(this);"
        " var sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(range); }"
        " return {connected: true, editable: true, tag: this.tagName}; }",
    )
    if not state or not state.get("connected"):
        raise SystemExit(stale_ref_message(ref))
    if not state.get("editable"):
        raise SystemExit(
            "cannot type into %s: <%s> is not editable; pick a textbox ref from snapshot"
            % (ref, state.get("tag", "").lower())
        )
    await page.keyboard.insert_text(text)


async def live_location(page):
    return await page.evaluate("[location.href, document.title]")


async def tab_page(browser, target):
    page = await locate(browser, target)
    target_id = target or await target_of(page)
    try:
        await page.bring_to_front()
    except Exception:
        pass
    return page, target_id


async def do_open(browser, url, prepare=None):
    page = await browser.contexts[0].new_page()
    if prepare is not None:
        await prepare(page)
    await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    return await describe(page)


async def do_tabs(browser):
    return {
        "tabs": [await describe(page) for page in all_pages(browser)],
    }


async def do_cookies(browser, domain=None):
    found = await browser.contexts[0].cookies()
    if domain:
        found = [c for c in found if domain in c["domain"]]
    return {"cookies": found}


async def do_sniff(browser, domain=None, out=None):
    jar = [
        cookie
        for context in browser.contexts
        for cookie in await context.cookies()
    ]
    if domain:
        jar = [c for c in jar if domain in c.get("domain", "")]
    path = out or JAR_FILE
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(jar, handle, ensure_ascii=False, indent=1)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    note("the jar holds live sessions: keep it off any repository")
    return {"path": path, "count": len(jar)}


async def do_seed(browser, source=None):
    path = source or JAR_FILE
    try:
        with open(path, encoding="utf-8") as handle:
            jar = json.load(handle)
    except (OSError, ValueError) as exc:
        raise SystemExit(
            "cannot read the jar %s (%s); run 'browse sniff' in the "
            "browser that has the sessions" % (path, exc)
        )
    if not isinstance(jar, list):
        raise SystemExit(
            "%s is not a jar: expected the list 'browse sniff' writes"
            % path
        )
    for context in browser.contexts:
        await context.add_cookies(jar)
    return {"count": len(jar), "path": path}


async def do_goto(page, url, target=None):
    await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    return await describe(page, target)


async def do_text(page, target=None):
    text = await page.evaluate("document.body ? document.body.innerText : ''")
    return {**await describe(page, target), "text": text}


async def do_html(page, out=None, target=None):
    path = out or os.path.join(
        tempfile.gettempdir(), "browse-%d.html" % os.getpid()
    )
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(await page.content())
    return {**await describe(page, target), "path": path}


async def do_snapshot(page, box=False, target=None):
    session = await page.context.new_cdp_session(page)
    try:
        tree, _ = await ax_snapshot(session)
        if box:
            await attach_boxes(session, tree)
    finally:
        await session.detach()
    return {**await describe(page, target), "tree": tree}


async def do_click(page, element, target=None):
    before_url, before_title = await live_location(page)
    session = (
        await page.context.new_cdp_session(page) if is_ref(element) else None
    )
    try:
        if session is not None:
            await click_ref(page, session, element)
        else:
            await page.click(element, timeout=15000)
    except SystemExit:
        raise
    except Exception as exc:
        raise SystemExit(
            "cannot click %s: %s" % (element, first_line(exc))
        ) from None
    finally:
        if session is not None:
            await session.detach()
    return await _acted(page, target, before_url, before_title)


async def do_type(page, element, text, target=None):
    before_url, before_title = await live_location(page)
    session = (
        await page.context.new_cdp_session(page) if is_ref(element) else None
    )
    try:
        if session is not None:
            await type_ref(page, session, element, text)
        else:
            await page.fill(element, text, timeout=15000)
    except SystemExit:
        raise
    except Exception as exc:
        raise SystemExit(
            "cannot type into %s: %s" % (element, first_line(exc))
        ) from None
    finally:
        if session is not None:
            await session.detach()
    return await _acted(page, target, before_url, before_title)


async def _acted(page, target, before_url, before_title):
    after_url, after_title = await live_location(page)
    changes = {}
    if after_url != before_url:
        changes["url"] = [before_url, after_url]
    if after_title != before_title:
        changes["title"] = [before_title, after_title]
    answer = await describe(page, target)
    answer.update(
        {
            "url": after_url,
            "title": after_title,
            "changed": bool(changes),
            "changes": changes,
        }
    )
    return answer


async def do_press(page, key, target=None):
    await page.keyboard.press(key)
    return await describe(page, target)


async def do_shot(page, scale=1.0, target=None):
    image_path = os.path.join(
        tempfile.gettempdir(), "browse-%d.png" % os.getpid()
    )
    await page.screenshot(
        path=image_path, scale="css" if scale == 1.0 else "device"
    )
    return {**await describe(page, target), "image": image_path}


async def do_find(page, text=None, target=None):
    session = await page.context.new_cdp_session(page)
    try:
        _, flat = await ax_snapshot(session)
        query = text.lower() if text else None
        matches = []
        for item in flat:
            if not item["ref"]:
                continue
            if query is not None and query not in item["name"].lower():
                continue
            if query is None and not item["interactive"]:
                continue
            row = {
                "ref": item["ref"],
                "role": item["role"],
                "name": item["name"],
                "text": item["name"],
                "context": item["context"],
            }
            if item["role"] == "link":
                try:
                    object_id = await resolve_ref(session, item["ref"])
                    href = await call_on(
                        session,
                        object_id,
                        "function() { return this.isConnected ? (this.href || '') : ''; }",
                    )
                    if href:
                        row["href"] = href
                except SystemExit:
                    continue
            matches.append(row)
    finally:
        await session.detach()
    links = [
        {"text": row["name"], "href": row.get("href", "")}
        for row in matches
        if row["role"] == "link"
    ]
    return {**await describe(page, target), "matches": matches, "links": links}


VERBS = {
    "open": do_open,
    "goto": do_goto,
    "text": do_text,
    "html": do_html,
    "snapshot": do_snapshot,
    "click": do_click,
    "type": do_type,
    "press": do_press,
    "shot": do_shot,
    "tabs": do_tabs,
    "cookies": do_cookies,
    "sniff": do_sniff,
    "seed": do_seed,
    "find": do_find,
}

BROWSER_METHODS = frozenset(
    {"open", "tabs", "cookies", "sniff", "seed"}
)


async def dispatch(browser, command, params):
    """Run one verb by name on a shared playwright browser connection."""
    params = params or {}
    if command in BROWSER_METHODS:
        if command == "open":
            return await do_open(browser, params["url"])
        if command == "tabs":
            return await do_tabs(browser)
        if command == "cookies":
            return await do_cookies(browser, params.get("domain"))
        if command == "sniff":
            return await do_sniff(
                browser, params.get("domain"), params.get("out")
            )
        if command == "seed":
            return await do_seed(browser, params.get("source"))
    page, target_id = await tab_page(browser, params.get("target"))
    if command == "goto":
        return await do_goto(page, params["url"], target_id)
    if command == "text":
        return await do_text(page, target_id)
    if command == "html":
        return await do_html(page, params.get("out"), target_id)
    if command == "snapshot":
        return await do_snapshot(
            page, bool(params.get("box")), target_id
        )
    if command == "click":
        return await do_click(page, params["element"], target_id)
    if command == "type":
        return await do_type(
            page, params["element"], params["text"], target_id
        )
    if command == "press":
        return await do_press(page, params["key"], target_id)
    if command == "shot":
        return await do_shot(page, params.get("scale", 1.0), target_id)
    if command == "find":
        return await do_find(page, params.get("text"), target_id)
    raise SystemExit("unknown browser method: %s" % command)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="browse.py", description="drive this machine's browser"
    )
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
    p = sub.add_parser(
        "snapshot", help="the accessibility tree with durable element refs"
    )
    p.add_argument(
        "--box",
        action="store_true",
        help="include each element's viewport CSS pixel box",
    )
    p = sub.add_parser(
        "click", help="click a ref from snapshot/find, or the first css selector match"
    )
    p.add_argument("element")
    p = sub.add_parser(
        "type",
        help="type into a ref from snapshot/find, or the first css selector match",
    )
    p.add_argument("element")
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
    p = sub.add_parser(
        "find", help="snapshot nodes whose name matches text, with refs and context"
    )
    p.add_argument("text", nargs="?")
    return parser


def _params_from_args(args):
    values = vars(args)
    params = {}
    if values.get("target") is not None:
        params["target"] = values["target"]
    cmd = args.cmd
    if cmd in ("open", "goto"):
        params["url"] = values["url"]
    elif cmd == "html":
        params["out"] = values.get("out")
    elif cmd == "snapshot":
        params["box"] = values.get("box", False)
    elif cmd in ("click", "type"):
        params["element"] = values["element"]
        if cmd == "type":
            params["text"] = values["text"]
    elif cmd == "press":
        params["key"] = values["key"]
    elif cmd == "shot":
        params["scale"] = values.get("scale", 1.0)
    elif cmd == "cookies":
        params["domain"] = values.get("domain")
    elif cmd == "sniff":
        params["domain"] = values.get("domain")
        params["out"] = values.get("out")
    elif cmd == "seed":
        params["source"] = values.get("source")
    elif cmd == "find":
        params["text"] = values.get("text")
    return params


async def _cli(args):
    from playwright.async_api import async_playwright  # ty: ignore[unresolved-import]  # inline uv script dependency, not in check venv

    async with async_playwright() as pw:
        browser = await connect(pw, args.port)
        try:
            return await dispatch(browser, args.cmd, _params_from_args(args))
        finally:
            # The browser belongs to whoever started it: closing the connection
            # must not close the browser.
            try:
                await browser.close()
            except Exception:
                pass


def main(argv):
    if os.environ.get("BROWSER_ENV_JSON") == "1":
        return emit(
            {
                "python": sys.executable,
                "version": "%d.%d" % sys.version_info[:2],
                "site": sorted(
                    {
                        p
                        for p in sys.path
                        if os.path.basename(p.rstrip("\\/")) == "site-packages"
                        and os.path.isdir(p)
                    }
                ),
            }
        )
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return 0
    try:
        answer = asyncio.run(_cli(args))
    except SystemExit as exc:
        if exc.code is None or isinstance(exc.code, int):
            return exc.code or 0
        print(str(exc.code), file=sys.stderr, flush=True)
        return 1
    return emit(answer)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (LookupError, RuntimeError, ValueError, OSError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        sys.exit(1)
