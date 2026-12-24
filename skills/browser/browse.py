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
"""

import argparse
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
    for endpoint in (
        "http://127.0.0.1:%d" % number,
        "ws://127.0.0.1:%d/devtools/browser" % number,
    ):
        try:
            return pw.chromium.connect_over_cdp(endpoint)
        except Exception as exc:
            failure = exc
    hint = (
        (
            '; tick "Allow remote debugging for this browser instance" at '
            "edge://inspect/#remote-debugging and answer Allow on the prompt"
        )
        if mode() == "attached"
        else ("; run 'start'")
    )
    raise SystemExit(
        "cannot reach the browser on port %d (%s)%s"
        % (number, first_line(failure), hint)
    )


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
    raise SystemExit(
        "the tab is gone: closed, or the browser restarted; open a new one"
    )


def describe(page, target=None):
    return {"target": target or target_of(page), "url": page.url, "title": page.title()}


def is_ref(value):
    return value.startswith(REF_PREFIX)


def document_epoch(session):
    """Contract: `performance.timeOrigin` is constant for one document, even across hash changes."""
    return float(
        session.send(
            "Runtime.evaluate",
            {
                "expression": "performance.timeOrigin",
                "returnByValue": True,
            },
        )["result"]["value"]
    )


def ax_snapshot(session):
    """The non-ignored accessibility tree plus a flat index of named nodes.

    # Invariant

    A ref is `ref:<timeOrigin>:<backendDOMNodeId>`: backend node ids name one DOM
    node while its document lives and can repeat in the next document, so the
    document epoch is part of ref identity. Refs live in no process state.
    """
    raw = session.send("Accessibility.getFullAXTree")["nodes"]
    by_id = {node["nodeId"]: node for node in raw}
    epoch = document_epoch(session)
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


def attach_boxes(session, tree):
    """Contract: every entry that has a ref gets a box in viewport CSS pixels."""

    def apply(entries):
        for entry in entries:
            ref = entry.get("ref")
            if ref:
                try:
                    backend_id = int(ref.rsplit(":", 1)[1])
                    quad = session.send(
                        "DOM.getBoxModel", {"backendNodeId": backend_id}
                    )["model"]["content"]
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
            apply(entry.get("children", []))

    apply(tree)


def stale_ref_message(ref):
    return (
        "ref %s is gone: the element was removed or the page navigated; run snapshot again for fresh refs"
        % ref
    )


def resolve_ref(session, ref):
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
    if document_epoch(session) != epoch:
        raise SystemExit(stale_ref_message(ref))
    try:
        resolved = session.send("DOM.resolveNode", {"backendNodeId": int(backend_text)})
    except Exception:
        raise SystemExit(stale_ref_message(ref)) from None
    object_id = resolved.get("object", {}).get("objectId")
    if not object_id:
        raise SystemExit(stale_ref_message(ref))
    return object_id


def call_on(session, object_id, function):
    answer = session.send(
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


def click_ref(page, session, ref):
    object_id = resolve_ref(session, ref)
    box = call_on(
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
    page.mouse.click(box["x"], box["y"])


def type_ref(page, session, ref, text):
    object_id = resolve_ref(session, ref)
    state = call_on(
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
    page.keyboard.insert_text(text)


def live_location(page):
    return page.evaluate("[location.href, document.title]")


def main(argv):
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
                jar = [
                    cookie
                    for context in browser.contexts
                    for cookie in context.cookies()
                ]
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
                path = args.out or os.path.join(
                    tempfile.gettempdir(), "browse-%d.html" % os.getpid()
                )
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(page.content())
                return emit({**describe(page, target), "path": path})

            if args.cmd == "snapshot":
                session = page.context.new_cdp_session(page)
                try:
                    tree, _ = ax_snapshot(session)
                    if args.box:
                        attach_boxes(session, tree)
                finally:
                    session.detach()
                return emit({**describe(page, target), "tree": tree})

            if args.cmd in ("click", "type"):
                before_url, before_title = live_location(page)
                session = (
                    page.context.new_cdp_session(page) if is_ref(args.element) else None
                )
                try:
                    if args.cmd == "click":
                        if session is not None:
                            click_ref(page, session, args.element)
                        else:
                            page.click(args.element, timeout=15000)
                    else:
                        if session is not None:
                            type_ref(page, session, args.element, args.text)
                        else:
                            page.fill(args.element, args.text, timeout=15000)
                except SystemExit:
                    raise
                except Exception as exc:
                    verb = "click" if args.cmd == "click" else "type into"
                    raise SystemExit(
                        "cannot %s %s: %s" % (verb, args.element, first_line(exc))
                    )
                finally:
                    if session is not None:
                        session.detach()
                after_url, after_title = live_location(page)
                changes = {}
                if after_url != before_url:
                    changes["url"] = [before_url, after_url]
                if after_title != before_title:
                    changes["title"] = [before_title, after_title]
                answer = describe(page, target)
                answer.update(
                    {
                        "url": after_url,
                        "title": after_title,
                        "changed": bool(changes),
                        "changes": changes,
                    }
                )
                return emit(answer)

            if args.cmd == "press":
                page.keyboard.press(args.key)
                return emit(describe(page, target))

            if args.cmd == "shot":
                image_path = os.path.join(
                    tempfile.gettempdir(), "browse-%d.png" % os.getpid()
                )
                page.screenshot(
                    path=image_path, scale="css" if args.scale == 1.0 else "device"
                )
                return emit({**describe(page, target), "image": image_path})

            if args.cmd == "find":
                session = page.context.new_cdp_session(page)
                try:
                    _, flat = ax_snapshot(session)
                    query = args.text.lower() if args.text else None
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
                                object_id = resolve_ref(session, item["ref"])
                                href = call_on(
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
                    session.detach()
                links = [
                    {"text": row["name"], "href": row.get("href", "")}
                    for row in matches
                    if row["role"] == "link"
                ]
                return emit(
                    {**describe(page, target), "matches": matches, "links": links}
                )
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
