"""What a paper's own reference list says, and where in its prose it said it.

Contract: an entry that names no identifier is not dropped. It is kept as the text the
author wrote, because "this field cites ReAct" is worth recording even when no file can
be opened for it — and because dropping it would make the field look smaller than it is.

The three shapes a bibliography arrives in, and which wins:

  * `.bib`  — fields, so title and venue are exact;
  * `.bbl`  — what LaTeX printed, so `\\bibitem` text is parsed instead of fields;
  * the flattened `.tex` — a hand-written `thebibliography`, same shape as `.bbl`.

Most submissions ship the `.bbl` and not the `.bib`, so the order is `.bib`, then
`.bbl`, then the source: the exact shape when it exists, the printed one otherwise.
"""

import re

ENTRY = re.compile(r"@(\w+)\s*\{\s*([^,\s]+)\s*,")
FIELD = re.compile(r"(\w+)\s*=\s*")
BIBITEM = re.compile(r"\\bibitem(?:\[[^\]]*\])?\{([^}]*)\}")
CITE = re.compile(r"\\[a-zA-Z]*cite[a-zA-Z]*\*?(?:\[[^\]]*\]){0,2}\{([^}]+)\}")
ARXIV_ID = re.compile(r"arxiv[:\s/]*((?:\d{4}\.\d{4,5})|(?:[a-z\-]+(?:\.[A-Z]{2})?/\d{7}))", re.I)
DOI = re.compile(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+")
YEAR = re.compile(r"(?:^|\D)((?:19|20)\d{2})(?:\D|$)")


def _value(text, start):
    """The field value that starts at `start`, and where it ended.

    Contract: a value is one balanced group, so a title with braces inside it stays
    whole, and a value that never closes returns nothing rather than raising.
    """
    while start < len(text) and text[start] in " \t\r\n":
        start += 1
    if start >= len(text):
        return "", start
    opener = text[start]
    if opener == "{":
        depth = 0
        for index in range(start, len(text)):
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
                if depth == 0:
                    return text[start + 1 : index], index + 1
        return "", len(text)
    if opener == '"':
        for index in range(start + 1, len(text)):
            if text[index] == '"':
                return text[start + 1 : index], index + 1
        return "", len(text)
    end = start
    while end < len(text) and text[end] not in ",\n":
        end += 1
    return text[start:end].strip(), end


def parse_bib(text):
    """Every entry a `.bib` file holds, as plain fields.

    Contract: one entry is read from its opening `@` to the brace that closes it, so a
    field holding an `@` or a brace of its own cannot be mistaken for the next entry.
    """
    entries = []
    source = text or ""
    position = 0
    while True:
        match = ENTRY.search(source, position)
        if match is None:
            break
        opener = source.rfind("{", 0, match.end())
        depth = 0
        end = len(source)
        for index in range(max(opener, 0), len(source)):
            if source[index] == "{":
                depth += 1
            elif source[index] == "}":
                depth -= 1
                if depth == 0:
                    end = index
                    break
        body = source[match.end() : end]
        fields = {}
        cursor = 0
        while cursor < len(body):
            field = FIELD.search(body, cursor)
            if field is None:
                break
            value, cursor = _value(body, field.end())
            fields[field.group(1).lower()] = " ".join(value.split())
        entries.append(
            {
                "key": match.group(2),
                "title": _strip(fields.get("title", "")),
                "authors": _strip(fields.get("author", "")),
                "venue": _strip(
                    fields.get("booktitle")
                    or fields.get("journal")
                    or fields.get("publisher")
                    or ""
                ),
                "year": fields.get("year", "")[:4],
                "arxiv": arxiv_of(
                    " ".join(
                        fields.get(name, "")
                        for name in ("eprint", "journal", "url", "note", "howpublished")
                    )
                ),
                "doi": fields.get("doi", ""),
            }
        )
        position = max(end + 1, match.end())
    return entries


def _strip(value):
    """LaTeX protection and command noise removed from a field.

    Contract: a value is cut to a field's length before any pattern sees it, so no
    expression in this file is ever run over a whole section of a paper.
    """
    text = (value or "")[:2000]
    if "\\" in text:
        text = re.sub(r"\\(?:emph|textit|textbf|texttt|url)\{([^{}]*)\}", r"\1", text)
    text = text.replace("{", "").replace("}", "")
    return " ".join(text.split())


def _printed(body):
    """One `\\bibitem` body as fields: the title, the venue, the year, the identifier."""
    blocks = [block.strip() for block in body.split("\\newblock")]
    venue = ""
    for block in blocks[1:]:
        named = re.search(r"\\(?:emph|textit)\{([^{}]*)\}", block)
        if named:
            venue = _strip(named.group(1))
            break
        if re.search(r"\bin\b", block, re.I):
            venue = _strip(re.sub(r"^.*?\bin\b", "", block, flags=re.I))
            break
    title = _strip(blocks[0]) if blocks else ""
    if len(blocks) > 1 and not title:
        title = _strip(blocks[1])
    year = YEAR.search(body)
    return {
        "title": title,
        "authors": "",
        "venue": venue[:120],
        "year": year.group(1) if year else "",
        "arxiv": arxiv_of(body),
        "doi": (DOI.search(body).group(0) if DOI.search(body) else ""),
    }


def parse_printed(text):
    """Every `\\bibitem` a `.bbl` or a `thebibliography` holds."""
    entries = []
    marks = list(BIBITEM.finditer(text or ""))
    for position, mark in enumerate(marks):
        end = marks[position + 1].start() if position + 1 < len(marks) else len(text)
        body = text[mark.end() : end]
        fields = _printed(body)
        fields["key"] = mark.group(1).strip()
        entries.append(fields)
    return entries


def arxiv_of(text):
    """The arXiv identifier an entry names, without its version.

    Contract: a scan, not a pattern. The identifier is `NNNN.NNNN(N)` after the word, so
    the word and the run of digits after it are enough, and nothing backtracks.
    """
    lowered = (text or "").lower()
    start = 0
    while True:
        at = lowered.find("arxiv", start)
        if at < 0:
            return ""
        index = at + 5
        while index < len(lowered) and lowered[index] in ":/ \t\n":
            index += 1
        digits = ""
        while index < len(lowered) and (lowered[index].isdigit() or lowered[index] == "."):
            digits += lowered[index]
            index += 1
        parts = digits.rstrip(".").split(".")
        if len(parts) == 2 and len(parts[0]) == 4 and 4 <= len(parts[1]) <= 5:
            return digits.rstrip(".")
        start = at + 5


def entries(bib="", bbl="", tex=""):
    """The reference list, read from whichever shape the paper shipped."""
    from_bib = parse_bib(bib)
    if from_bib:
        return from_bib
    printed = parse_printed(bbl)
    if printed:
        return printed
    return parse_printed(tex)


def contexts(tex):
    """The sentence each cite key was used in, so a survey can say why it was cited."""
    found = {}
    for mark in CITE.finditer(tex or ""):
        for key in mark.group(1).split(","):
            name = key.strip()
            if not name or name in found:
                continue
            before = tex[: mark.start()]
            stop = max(before.rfind("."), before.rfind("\n\n"), before.rfind("?"))
            start = stop + 1 if stop > 0 else max(0, len(before) - 400)
            sentence = " ".join(tex[start : mark.end()].split())
            found[name] = _strip(sentence)[:400]
    return found
