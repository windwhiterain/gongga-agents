"""Live web search and page fetch against DeepSeek's own tools endpoint.

Four functions in two modes. `search` and `fetch` call the REST tools endpoint
and cost no model turn. `local_fetch` makes the request here, on the machine the
skill runs on, for an address only this machine reaches. `agentic_search`
follows DeepSeek Harness: one auxiliary Messages request whose only tool is the
provider's native `web_search_20250305`, then the `web_search_tool_result`
blocks become the answer.

    search(query, count=6, content=False)   # ranked sources, REST
    fetch(url)                              # one page as markdown, REST
    local_fetch(url)                        # one page, fetched by this machine
    agentic_search(query)                   # ranked sources, one model turn
"""

import codecs
import gzip
import html
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import tomllib
import urllib.error
import urllib.parse
import urllib.request

#: What this machine says it is when it asks a page for its bytes.
AGENT = "gongga-web-search/1 (+https://github.com/windwhiterain/gongga)"

#: The tools endpoint. Stated as a variable so a caller can point it elsewhere.
BASE = os.environ.get("DEEPSEEK_TOOLS_URL", "https://api.deepseek.com/v1/tools")

#: The private keystore. The community roster carries no key at all: it is a git
#: checkout, so a key written there would be a commit.
KEYS = os.environ.get(
    "DEEPSEEK_KEYS",
    os.path.join(
        os.environ.get("GONGGA_AGENTS_HOME", os.path.join(os.path.expanduser("~"), ".agents")),
        "keys.toml",
    ),
)

#: DeepSeek Harness's auxiliary-search route. It is independent of the route the
#: conversation uses: this request needs the Messages face's native server tool.
AGENTIC_SEARCH_URL = os.environ.get(
    "DEEPSEEK_AGENTIC_SEARCH_URL",
    "https://api.deepseek.com/anthropic/v1/messages",
)
AGENTIC_SEARCH_MODEL = os.environ.get("DEEPSEEK_AGENTIC_SEARCH_MODEL", "deepseek-flash")
#: The Messages API requires an output cap. It bounds this one auxiliary answer,
#: not the search: the sources are returned in the tool-result blocks.
AGENTIC_SEARCH_MAX_TOKENS = int(os.environ.get("DEEPSEEK_AGENTIC_SEARCH_MAX_TOKENS", "4096"))


def _key():
    """The key to send: the keystore first, then the environment.

    # Invariant

    The file wins over the variable. A variable is copied into a process once, at
    creation, so one left over from before a rotation would shadow the file; the
    file is what an edit reaches without a restart.
    """
    try:
        with open(KEYS, "rb") as handle:
            key = tomllib.load(handle).get("keys", {}).get("deepseek-official", "")
    except OSError:
        key = ""
    if key:
        return key
    key = os.environ.get("DEEPSEEK_API_KEY", "")
    if not key:
        raise RuntimeError(f"no deepseek-official in {KEYS}, and no DEEPSEEK_API_KEY")
    return key


def _post(path, body):
    """One JSON body in, one decoded JSON body out; a refusal in one line."""
    request = urllib.request.Request(
        f"{BASE}/{path}",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {_key()}", "content-type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as answer:
            raw = answer.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as refused:
        detail = refused.read().decode("utf-8", "replace")[:800]
        raise RuntimeError(f"HTTP {refused.code} from {BASE}/{path}\n{detail}") from None
    except urllib.error.URLError as failed:
        raise RuntimeError(f"request to {BASE}/{path} failed: {failed.reason}") from None
    try:
        decoded = json.loads(raw)
    except ValueError:
        raise RuntimeError(f"the endpoint did not return JSON:\n{raw[:800]}") from None
    if not isinstance(decoded, dict):
        raise RuntimeError(f"the endpoint answered a {type(decoded).__name__}, not an object")
    return decoded


def search(query: str, count: int = 6, content: bool = False):
    """The ranked sources for a query, one block each.

    `count` is how many sources to ask for; `content` also asks for each page's
    body, which is paid for in tokens, so it is off unless a caller needs the
    words and not the links.
    """
    if not query.strip():
        raise ValueError("search needs a query")
    answer = _post(
        "search",
        {"query": query, "count": int(count), "need_content": bool(content)},
    )
    hits = answer.get("results") or []
    if not hits:
        return "no results"
    lines = []
    for number, hit in enumerate(hits, 1):
        title = (hit.get("title") or "").strip() or "(untitled)"
        lines.append(f"{number}. {title}")
        lines.append(f"   {(hit.get('url') or '').strip()}")
        meta = " | ".join(
            part for part in ((hit.get("site_name") or "").strip(), (hit.get("date") or "").strip()) if part
        )
        if meta:
            lines.append(f"   {meta}")
        summary = (hit.get("summary") or hit.get("snippet") or "").strip()
        for line in textwrap.wrap(summary, 110)[:6]:
            lines.append(f"   {line}")
        body = (hit.get("content") or "").strip()
        if body:
            lines.append("   --- content ---")
            lines.extend(f"   {line}" for line in body.splitlines()[:40])
        lines.append("")
    return "\n".join(lines)


def fetch(url: str):
    """One page as markdown, titled when the endpoint knows the title."""
    if not url.strip():
        raise ValueError("fetch needs a url")
    answer = _post("fetch", {"url": url})
    title = (answer.get("title") or "").strip()
    body = answer.get("content") or ""
    if not body.strip():
        raise RuntimeError("the endpoint returned no content for this URL")
    return f"{title}\n\n{body}" if title else body


#: What a page states about its own encoding, for the pages whose host states
#: nothing: a head this short is where the declaration has to be to count.
CHARSET = re.compile(rb"""<meta[^>]+charset=["']?([\w.:-]+)""", re.I)

#: The page's own name, taken from the markup: pandoc answers with a body, not
#: with what the page calls itself.
TITLE = re.compile(r"<title[^>]*>(.*?)</title\s*>", re.S | re.I)

#: The helper beside this package that converts markup to markdown, and the
#: packages it states it needs: a skill's dependency is its own, never the home's
#: runner's, so this file imports nothing third-party.
READ = os.path.join(os.path.dirname(os.path.abspath(__file__)), "read.py")


def _sniff(raw):
    """The charset the page declares about itself, or nothing."""
    match = CHARSET.search(raw[:4096])
    return match.group(1).decode("ascii", "replace") if match else ""


def _charset(stated, raw):
    """The charset to decode with: the header's, else the page's, else UTF-8.

    # Invariant

    A name is tried for being a charset before it is used, so a host or a page
    that names one this interpreter does not have is a fallback rather than a
    failed read.
    """
    for name in (stated, _sniff(raw)):
        if not name:
            continue
        try:
            return codecs.lookup(name).name
        except LookupError:
            continue
    return "utf-8"


def _title_of(markup):
    """The page's own title, on one line, or the empty string."""
    match = TITLE.search(markup)
    return " ".join(html.unescape(match.group(1)).split()) if match else ""


def _markdown(markup):
    """The page as markdown, converted by the helper beside this package.

    # Contract

    The conversion runs in the environment `read.py` declares for itself (PEP 723),
    started here with `uv run`, so this skill needs nothing installed in the home's
    runner and no other skill pays for what it does need. A missing uv, or a helper
    that refuses the page, is said as itself -- reading the markup as if it were
    prose would be a worse answer than none.
    """
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("no uv on PATH, and this page is converted by uv running read.py")
    try:
        done = subprocess.run(
            [uv, "run", "--quiet", READ],
            input=markup.encode("utf-8"),
            capture_output=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("reading this page gave up after two minutes") from None
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError("reading this page failed: " + (detail[-1] if detail else "no reason")) from None
    return done.stdout.decode("utf-8", "replace").strip()


def _local_failure(message, retryable=False):
    """A local fetch refusal, marked when the failure is worth a proxy probe.

    # Invariant

    Only failures that can be caused by the machine's route are marked retryable:
    connection/DNS/TLS errors and the HTTP codes a network block commonly returns.
    The message stays a `RuntimeError`, so callers see the same error sentence.
    """
    error = RuntimeError(message)
    setattr(error, "proxy_retryable", retryable)
    return error


def _proxy_corectl():
    """Load the sibling proxy skill's quiet whitelist functions, or None when absent.

    # Contract

    `local_fetch` uses only the corectl module's non-printing functions; the skill's
    public commands print as their own answer, which must not leak into this one.
    """
    here = os.path.dirname(os.path.realpath(__file__))
    proxy_dir = os.path.join(os.path.dirname(here), "proxy")
    path = os.path.join(proxy_dir, "corectl.py")
    if not os.path.isfile(path):
        return None
    import importlib.util
    if proxy_dir not in sys.path:
        sys.path.insert(0, proxy_dir)
    spec = importlib.util.spec_from_file_location("gongga_proxy_corectl", path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _public_host(url):
    """The host of a page URL when it is eligible for proxy learning.

    # Invariant

    Loopback and private addresses never enter the whitelist: a failed request to a
    service on this machine or its LAN is not a reason to send it through a node.
    IPv6 is skipped because whitelist rules spell only domain suffixes and IPv4.
    """
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").strip().lower()
    except ValueError:
        return ""
    if not host or host == "localhost" or host.endswith(".localhost") or ":" in host:
        return ""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if address.is_loopback or address.is_private or address.is_link_local:
        return ""
    return host


def _learn_and_retry(url, headers, original):
    """Retry one failed local page through the proxy after learning its host.

    # Contract

    A host is added only when the current configuration is in whitelist mode and the
    host is not already listed. The new rule is rolled back unless the retry returns
    a page, so a site that fails both ways never grows the whitelist. Any failure in
    the learning path leaves the original refusal to be reported.
    """
    host = _public_host(url)
    if not host:
        raise original
    corectl = _proxy_corectl()
    if corectl is None:
        raise original
    try:
        active = corectl.whitelist_is_active()
        listed = active and corectl.whitelist_contains(host)
    except Exception:
        raise original
    if not active or listed:
        raise original
    try:
        added = corectl.add_whitelist_entry(host)
    except Exception:
        raise original
    if not added:
        raise original
    try:
        corectl.apply_whitelist()
    except Exception:
        try:
            corectl.remove_whitelist_entry(host)
        except Exception:
            pass
        raise original
    try:
        return _local_fetch_once(url, headers)
    except Exception:
        try:
            corectl.remove_whitelist_entry(host)
            corectl.apply_whitelist()
        except Exception:
            pass
        raise original


def _local_fetch_once(url, headers):
    """One page requested from this machine; no whitelist learning here."""
    sent = {
        "user-agent": AGENT,
        "accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
        # Asked for so the answer is the bytes themselves: a body compressed on
        # the way is a shape this function would otherwise have to know about.
        "accept-encoding": "identity",
    }
    sent.update(headers or {})
    request = urllib.request.Request(url, headers=sent)
    try:
        with urllib.request.urlopen(request, timeout=120) as answer:
            raw = answer.read()
            kind = answer.headers.get_content_type()
            stated = answer.headers.get_content_charset()
            encoding = {name.strip().lower() for name in (answer.headers.get("content-encoding") or "").split(",") if name.strip()}
    except urllib.error.HTTPError as refused:
        detail = refused.read().decode("utf-8", "replace").strip()
        raise _local_failure(
            f"HTTP {refused.code} from {url}" + (f"\n{detail[:800]}" if detail else ""),
            retryable=refused.code in (403, 451, 503),
        ) from None
    except urllib.error.URLError as failed:
        raise _local_failure(f"request to {url} failed: {failed.reason}", retryable=True) from None
    if encoding & {"gzip", "x-gzip"}:
        raw = gzip.decompress(raw)
    text = raw.decode(_charset(stated, raw), "replace")
    if kind not in ("text/html", "application/xhtml+xml"):
        if not text.strip():
            raise RuntimeError("the page returned no content for this URL")
        return text
    title = _title_of(text)
    body = _markdown(text)
    if not body:
        raise RuntimeError("the page returned no content for this URL")
    return f"{title}\n\n{body}" if title else body


def local_fetch(url: str, headers=None):
    """One page fetched by this machine, titled when the page states a title.

    # Contract

    The request leaves from the machine the skill runs on, so `url` may be one
    only that machine reaches: a port it serves, an intranet host, an address
    behind this machine's own proxy. `fetch` cannot serve those, because its
    fetcher runs on the provider's side. `headers` are sent as given -- a cookie
    or an authorization a page needs is the caller's to state, and none is read
    from anywhere else.

    When a network-class failure occurs on a host not in the active whitelist, the
    host is tried through the proxy and added to `~/.proxy/whitelist.txt` only if
    the retry returns the page; the entry is rolled back otherwise.

    The body is the page as markdown, converted by `read.py` beside this file, whose
    own header declares the one package it needs -- so a reader of this skill never
    waits on what another skill installed. A list keeps its nesting, a code block its
    fence, a table its shape and an image its alt text. A page that fills itself in
    with script comes out as the shell it was sent as; for those, and for pages
    behind a login, the `browser` skill reads the rendered page instead.
    """
    if not url.strip():
        raise ValueError("local_fetch needs a url")
    try:
        return _local_fetch_once(url, headers)
    except RuntimeError as failed:
        if not getattr(failed, "proxy_retryable", False):
            raise
        return _learn_and_retry(url, headers, failed)


def _agentic_post(body):
    """One Messages request in, one decoded object out.

    The bearer key and `anthropic-version` are the same pair the conversation's
    Messages face uses. A refusal keeps the provider's own words.
    """
    request = urllib.request.Request(
        AGENTIC_SEARCH_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {_key()}",
            "content-type": "application/json",
            "accept": "application/json",
            "anthropic-version": "2023-06-01",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as answer:
            raw = answer.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as refused:
        detail = refused.read().decode("utf-8", "replace")[:800]
        raise RuntimeError(f"HTTP {refused.code} from {AGENTIC_SEARCH_URL}\n{detail}") from None
    except urllib.error.URLError as failed:
        raise RuntimeError(f"request to {AGENTIC_SEARCH_URL} failed: {failed.reason}") from None
    try:
        decoded = json.loads(raw)
    except ValueError:
        raise RuntimeError(f"the endpoint did not return JSON:\n{raw[:800]}") from None
    if not isinstance(decoded, dict):
        raise RuntimeError(f"the endpoint answered a {type(decoded).__name__}, not an object")
    return decoded


def agentic_search(query: str):
    """DeepSeek Harness's search: a native server tool in an auxiliary Messages turn.

    One model turn is spent on the request; the server-side search itself is not
    billed. Only `web_search_tool_result` sources are returned -- if the provider
    answers without them, that is a failure rather than a prose answer to pass off
    as search results.
    """
    if not query.strip():
        raise ValueError("agentic_search needs a query")
    answer = _agentic_post(
        {
            "model": AGENTIC_SEARCH_MODEL,
            "max_tokens": AGENTIC_SEARCH_MAX_TOKENS,
            "messages": [
                {
                    "role": "user",
                    "content": f"Perform a web search for the query: {query}",
                }
            ],
            "tools": [{"type": "web_search_20250305", "name": "web_search"}],
            "thinking": {"type": "disabled"},
        }
    )
    hits = []
    for block in answer.get("content") or []:
        if block.get("type") != "web_search_tool_result":
            continue
        content = block.get("content")
        if isinstance(content, dict):
            raise RuntimeError(f"agentic search failed: {content.get('type')}: {content.get('message', '')}")
        if isinstance(content, list):
            hits.extend(
                item
                for item in content
                if isinstance(item, dict) and item.get("type") == "web_search_result"
            )
    if not hits:
        raise RuntimeError("agentic search produced no web_search_tool_result sources")
    lines = []
    for number, hit in enumerate(hits, 1):
        title = (hit.get("title") or "").strip() or "(untitled)"
        lines.append(f"{number}. {title}")
        lines.append(f"   {(hit.get('url') or '').strip()}")
        for line in textwrap.wrap((hit.get("snippet") or "").strip(), 110)[:6]:
            lines.append(f"   {line}")
        lines.append("")
    return "\n".join(lines)
