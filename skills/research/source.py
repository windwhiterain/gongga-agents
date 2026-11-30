"""What arXiv says is new, and the author's own source for one paper.

Contract: one call does one thing inside the skill call's two minutes. A search is one
HTTP request; a fetch is one archive, one flatten and one pandoc. The loop over papers
belongs to the turn, not to this module.

Why the archive and not the PDF: the source is the author's own bytes, so every formula
in it is exactly the one that was typeset, where a PDF is a picture of an equation that
has to be guessed back. `tier` states which of the two a paper was read as, and every
digest keeps it.
"""

import gzip
import io
import os
import re
import ssl
import subprocess
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree

import interests

ATOM = "{http://www.w3.org/2005/Atom}"
ARXIV = "{http://arxiv.org/schemas/atom}"
API = "https://export.arxiv.org/api/query"
SOURCE = "https://arxiv.org/src/"
PAGED = "https://arxiv.org/html/"

#: arXiv asks for one request every three seconds, and asks that a caller say who it is.
PAUSE = 3.0
AGENT = "gongga-research/1 (+https://github.com/windwhiterain/gongga)"

#: Where the last request's instant is kept, so the pause holds across the separate
#: processes one turn's calls are.
CLOCK = ".pacing"

GZIP = b"\x1f\x8b"
PDF = b"%PDF"

INCLUDE = re.compile(r"\\(?:input|include)\{([^}]+)\}")


def _wait():
    """Hold the pause arXiv asks for, measured against the last request on this machine."""
    clock = os.path.join(interests.HOME, CLOCK)
    last = 0.0
    try:
        with open(clock, encoding="utf-8") as handle:
            last = float(handle.read().strip() or 0)
    except (OSError, ValueError):
        last = 0.0
    gap = time.time() - last
    if last and gap < PAUSE:
        time.sleep(PAUSE - gap)
    os.makedirs(interests.HOME, exist_ok=True)
    with open(clock, "w", encoding="utf-8") as handle:
        handle.write(f"{time.time():.3f}")


def _get(url, timeout=60, attempts=3):
    """One GET, decoded as bytes.

    # Invariant

    Only a transport failure is tried again: an HTTP status is the answer, and asking it
    a second time spends the same pause for the same words.
    """
    request = urllib.request.Request(url, headers={"user-agent": AGENT})
    last = None
    for attempt in range(attempts):
        _wait()
        try:
            with urllib.request.urlopen(request, timeout=timeout) as answer:
                return answer.read()
        except urllib.error.HTTPError as refused:
            raise RuntimeError(f"HTTP {refused.code} from {url}") from None
        except urllib.error.URLError as failed:
            last = failed.reason
        except (ssl.SSLError, OSError) as failed:
            last = failed
        if attempt + 1 < attempts:
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"request to {url} failed after {attempts} tries: {last}")


def _term(entry, path):
    """One element's `term` attribute, or the empty string when it is not there."""
    node = entry.find(path)
    return "" if node is None else node.get("term", "")


def by_ids(ids):
    """The feed's own entry for each identifier, in one request.

    Contract: this asks about papers already known, so it is one call for many ids and it
    is not a search: nothing is ranked and nothing is filtered by relevance.
    """
    wanted = [str(name).strip() for name in ids if str(name).strip()]
    if not wanted:
        return []
    url = f"{API}?" + urllib.parse.urlencode(
        {"id_list": ",".join(wanted), "max_results": len(wanted)}
    )
    return _entries(_get(url))


def _entries(document):
    """The papers an Atom answer holds, as plain rows."""
    try:
        root = ElementTree.fromstring(document)
    except ElementTree.ParseError as broken:
        raise RuntimeError(f"arXiv answered something that is not Atom: {broken}") from None
    papers = []
    for entry in root.findall(f"{ATOM}entry"):
        identity = (entry.findtext(f"{ATOM}id") or "").strip()
        arxiv_id = re.sub(r"v\d+$", "", identity.rsplit("/", 1)[-1])
        if not arxiv_id:
            continue
        papers.append(
            {
                "arxiv_id": arxiv_id,
                "title": " ".join((entry.findtext(f"{ATOM}title") or "").split()),
                "published": (entry.findtext(f"{ATOM}published") or "")[:10],
                "summary": " ".join((entry.findtext(f"{ATOM}summary") or "").split()),
                "primary": _term(entry, f"{ARXIV}primary_category"),
                "categories": [
                    node.get("term", "") for node in entry.findall(f"{ATOM}category")
                ],
            }
        )
    return papers


def query(words, categories, since=None, limit=50):
    """The papers arXiv lists for these words, newest first."""
    terms = [f"({word})" for word in words if str(word).strip()]
    rooms = [f"cat:{room}" for room in categories if str(room).strip()]
    parts = []
    if rooms:
        parts.append("(" + " OR ".join(rooms) + ")")
    if terms:
        parts.append("(" + " OR ".join(terms) + ")")
    if not parts:
        raise ValueError("a topic needs queries, categories, or both")
    search = " AND ".join(parts)
    if since:
        search += (
            f" AND submittedDate:[{time.strftime('%Y%m%d%H%M', time.gmtime(since))}"
            f" TO {time.strftime('%Y%m%d%H%M', time.gmtime())}]"
        )
    url = f"{API}?" + urllib.parse.urlencode(
        {
            "search_query": search,
            "sortBy": "submittedDate",
            "sortOrder": "descending",
            "max_results": int(limit),
        }
    )
    document = _get(url)
    return _entries(document)


def _flatten(archive, entry):
    """One LaTeX file with every `\\input` replaced by its text.

    # Invariant

    A file already pulled is pulled once, so a paper whose sections include each other
    stays finite.
    """
    seen = []

    def expand(name, depth=0):
        candidate = name if name.endswith(".tex") else name + ".tex"
        if depth > 16 or candidate in seen or candidate not in archive:
            return ""
        seen.append(candidate)
        text = archive[candidate]
        return INCLUDE.sub(
            lambda match: expand(match.group(1).strip(), depth + 1), text
        )

    return expand(entry)


def _unpack(raw):
    """The archive's files as text, or a refusal saying what arrived instead."""
    if raw.startswith(PDF):
        return None, "pdf"
    if not raw.startswith(GZIP):
        return None, "unknown"
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as bundle:
            files = {}
            for member in bundle.getmembers():
                if not member.isfile() or member.size > 4_000_000:
                    continue
                if not member.name.lower().endswith((".tex", ".bbl", ".bib")):
                    continue
                handle = bundle.extractfile(member)
                if handle is None:
                    continue
                files[member.name.lstrip("./")] = handle.read().decode(
                    "utf-8", "replace"
                )
            if files:
                return files, "tex"
    except tarfile.TarError:
        pass
    try:
        single = gzip.decompress(raw).decode("utf-8", "replace")
    except (OSError, EOFError) as broken:
        raise RuntimeError(f"the archive is not a tar and not gzip: {broken}") from None
    return {"main.tex": single}, "tex"


def _entry_of(files):
    """Which `.tex` file is the paper's root."""
    candidates = [name for name in files if name.lower().endswith(".tex")]
    if not candidates:
        return ""
    for name in candidates:
        if "\\documentclass" in files[name]:
            return name
    for name in candidates:
        if os.path.basename(name).lower() in ("main.tex", "ms.tex", "paper.tex"):
            return name
    return max(candidates, key=lambda name: len(files[name]))


#: pandoc wraps a display equation as `$$` around the `equation` environment it already
#: converted, which prints the environment name in every renderer that reads the file.
DISPLAY = re.compile(
    r"\$\$\s*\\begin\{(equation\*?|align\*?|eqnarray\*?|gather\*?|multline\*?)\}"
    r"(.*?)\\end\{\1\}\s*\$\$",
    re.S,
)

#: A small-caps span pandoc writes as a bracketed span; the words are the paper's.
SPAN = re.compile(r"\[([^\]\n]+)\]\{\.[\w-]+\}")


def tidy(markdown):
    """Markdown a renderer reads the way the paper prints."""
    text = DISPLAY.sub(lambda match: "$$\n" + match.group(2).strip() + "\n$$", markdown)
    return SPAN.sub(lambda match: match.group(1), text)


def pandoc(text, reader="latex"):
    """Markdown with formulas kept as the LaTeX they were written in."""
    try:
        done = subprocess.run(
            ["pandoc", "-f", reader, "-t", "markdown", "--wrap=none"],
            input=text.encode("utf-8"),
            capture_output=True,
            timeout=90,
        )
    except FileNotFoundError:
        return None, "pandoc is not on PATH, so this paper is its LaTeX source"
    except subprocess.TimeoutExpired:
        return None, "pandoc gave up on this source after ninety seconds"
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", "replace").strip().splitlines()
        return None, "pandoc refused this source: " + (detail[0] if detail else "no reason")
    return done.stdout.decode("utf-8", "replace"), ""


def fetch(arxiv_id):
    """One paper's text, the tier it came from, and the files a digest is made of.

    # Invariant

    `tier` is what was actually read, never what was hoped for: a paper whose archive is
    a PDF is `pdf` and carries no text, so a digest can state that it read no body.
    """
    raw = _get(SOURCE + arxiv_id, timeout=90)
    files, tier = _unpack(raw)
    if files is None:
        return {"tier": tier, "markdown": "", "tex": "", "bib": "", "bbl": "", "note": ""}
    entry = _entry_of(files)
    if not entry:
        return {
            "tier": "archive",
            "markdown": "",
            "tex": "",
            "bib": "",
            "bbl": "",
            "note": "the archive holds no .tex file",
        }
    tex = _flatten(files, entry)
    markdown, note = pandoc(tex)
    if markdown is None:
        markdown, tier = tex, "latex"
    else:
        markdown = tidy(markdown)
    bibliography = "\n".join(
        text for name, text in files.items() if name.lower().endswith(".bib")
    )
    listing = "\n".join(
        text for name, text in files.items() if name.lower().endswith(".bbl")
    )
    return {
        "tier": tier,
        "markdown": markdown,
        "tex": tex,
        "bib": bibliography,
        "bbl": listing,
        "note": note,
    }


def paged(arxiv_id):
    """The HTML rendering, for a paper whose archive is not LaTeX."""
    raw = _get(PAGED + arxiv_id, timeout=90)
    markdown, note = pandoc(raw.decode("utf-8", "replace"), reader="html")
    if markdown is None:
        return {"tier": "html", "markdown": "", "note": note}
    return {"tier": "html", "markdown": tidy(markdown), "note": ""}


#: A keyword list the author wrote in the source: LaTeX's own, IEEE's block, or an ACM
#: concept descriptor. The author's own words are finer than any category arXiv assigns.
KEYWORDS = re.compile(r"\\(?:keywords|ccsdesc)(?:\[[^\]]*\])?\{([^{}]*)\}")
IEEE = re.compile(r"\\begin\{IEEEkeywords\}(.*?)\\end\{IEEEkeywords\}", re.S)


def _split(text):
    return [part.strip() for part in re.split(r"[,;]", text) if part.strip()]


def keywords(tex):
    """The terms the authors declared this paper is about, in their order."""
    found = []
    source_text = tex or ""
    for match in KEYWORDS.finditer(source_text):
        found.extend(_split(match.group(1)))
    for match in IEEE.finditer(source_text):
        found.extend(_split(match.group(1)))
    seen = set()
    out = []
    for word in found:
        key = word.lower()
        if key and key not in seen and len(word) < 60:
            seen.add(key)
            out.append(word)
    return out[:24]


def sections(markdown):
    """The paper's own headings, so a reader can ask for one section instead of all."""
    found = []
    for line in markdown.splitlines():
        if line.startswith("#"):
            name = line.lstrip("#").strip()
            if name and len(found) < 40:
                found.append(name)
    return found
