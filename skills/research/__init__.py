"""Research: find a field's new papers, read them, and keep an index that answers.

The loop this skill serves runs outside it, one turn per period: `due` says whether the
period is up, `find` asks arXiv what is new, `read` takes one paper's own source,
`expand` records what that paper cites, `pending` and `digest` are the reading, and
`survey` lays the index out so a turn can write the survey. Nothing here waits, and
nothing here loops: one call is one step inside the two minutes a skill call has.

Contract: a call answers with what to read next, not with the reading. The bodies of
papers are files under `raw/`, because a paper pasted into a transcript is paid for on
every step that follows it.

Where things live, all under `~/.agents/research/`:

    interests.toml          the topics, their words and their periods
    raw/<arxiv_id>/         one paper's source, markdown and bibliography
    <topic>/index.db        the topic's works, edges and digests
    <topic>/survey-material.md   what `survey` last laid out
"""

import json
import os
import re
import sys
import time

#: The implementation sits beside this file; the harness imports this package by path,
#: which does not put this directory on `sys.path`.
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import interests  # noqa: E402  -- the topic file's reader
import refs  # noqa: E402  -- the reference list, and where it was cited
import source  # noqa: E402  -- arXiv, and the author's own source
import store  # noqa: E402  -- the index

#: What a digest must state, and nothing else. A digest is compared across papers, so a
#: field one paper has and another does not would make the comparison silent.
DIGEST_FIELDS = (
    "problem",
    "method",
    "claims",
    "relation",
    "open_questions",
    "venue",
    "year",
)

#: An arXiv identifier is the only thing a raw path is ever built from.
ARXIV_ID = re.compile(r"^(?:\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})$")

#: The instant this topic was last asked, as the index stores it.
LAST_POLL = "last_poll_at"


def _index(topic):
    """The topic's rows, with its directory made ready."""
    found = interests.topic(topic)
    directory = interests.directory(topic)
    os.makedirs(directory, exist_ok=True)
    return found, store.connect(topic, directory), directory


def _raw(arxiv_id):
    """Where one paper's files live: shared by every topic that wants it."""
    name = str(arxiv_id or "").strip()
    if not ARXIV_ID.match(name):
        raise ValueError(f"{arxiv_id!r} is not an arXiv identifier")
    return os.path.join(interests.HOME, "raw", name)


def topics():
    """Every topic in the file, with how much reading each one owes."""
    lines = []
    for name in sorted(interests.load()):
        found = interests.topic(name)
        _, connection, _ = _index(name)
        counts = store.counted(connection)
        waiting = counts.get(store.QUEUED, 0) + counts.get(store.FETCHED, 0)
        read = counts.get(store.DIGESTED, 0)
        lines.append(
            f"{name}: {read} digested, {waiting} waiting, period {found['period']}s"
        )
        if found["brief"]:
            lines.append(f"  brief: {found['brief']}")
    return "\n".join(lines)


def due(topic):
    """Whether this topic's period is up, and how long is left when it is not.

    Contract: the answer is read from the index, not from a timer, so a restart, a missed
    day or a second caller cannot make one period fire twice or not at all.
    """
    found, connection, _ = _index(topic)
    last = int(store.meta_get(connection, LAST_POLL, "0") or 0)
    now = int(time.time())
    if not last:
        return "due: never asked"
    left = last + found["period"] - now
    if left <= 0:
        return f"due: {-left}s past the period"
    return f"not due: {left}s left of {found['period']}s"


def find(topic, limit=50):
    """Ask arXiv what this topic has that the index has not seen."""
    found, connection, _ = _index(topic)
    last = int(store.meta_get(connection, LAST_POLL, "0") or 0)
    floor = interests.floor(found)
    papers = source.query(
        found["queries"], found["categories"], since=max(floor, last) or None, limit=limit
    )
    edge = time.strftime("%Y-%m-%d", time.gmtime(floor)) if floor else ""
    fresh = []
    older = 0
    off = 0
    must = _families(found, found["must"])
    for paper in papers:
        if edge and paper["published"] and paper["published"] < edge:
            older += 1
            continue
        if must and not _every(
            f"{paper['title']} {paper.get('summary', '')}", must
        ):
            off += 1
            continue
        if found["reject"] and _carries(paper["title"], found["reject"]):
            off += 1
            continue
        if found["primary"] and paper.get("primary") and not _rooms(paper["primary"], found["primary"]):
            off += 1
            continue
        if found["within"] and paper.get("categories") and not all(
            _rooms(name, found["within"]) for name in paper["categories"]
        ):
            off += 1
            continue
        before = store.work(connection, paper["arxiv_id"])
        store.upsert(
            connection,
            paper["arxiv_id"],
            paper["title"],
            paper["published"],
            primary=paper.get("primary", ""),
            categories=paper.get("categories", []),
        )
        if before is None:
            fresh.append(paper)
    store.meta_set(connection, LAST_POLL, int(time.time()))
    if not fresh:
        said = f"nothing new: arXiv returned {len(papers)}, all of them already indexed"
        if older:
            said += f"; {older} older than the {edge} floor were left out"
        if off:
            said += f"; {off} left out by the topic's gate"
        return said
        return said
    listed = "\n".join(
        f"- {paper['arxiv_id']} {paper['published']} {paper['title']}"
        for paper in fresh[:40]
    )
    since_when = f"since {edge}" if edge else "with no floor"
    rooms = {}
    for paper in fresh:
        name = paper.get("primary") or "?"
        rooms[name] = rooms.get(name, 0) + 1
    where = ", ".join(
        f"{name} {count}"
        for name, count in sorted(rooms.items(), key=lambda pair: -pair[1])
    )
    return (
        f"{len(fresh)} new of {len(papers)} returned {since_when}:\n{listed}\n"
        f"primary categories: {where}"
        + (f"\nleft out by the topic's gate: {off}" if off else "")
    )


def refresh(topic, limit=100):
    """Fill the taxonomy of rows that entered before the index stored it.

    Contract: one request for many identifiers, and no status is touched — a row that was
    read stays read, and a row that was digested stays digested.
    """
    _, connection, _ = _index(topic)
    waiting = [
        row["arxiv_id"]
        for row in connection.execute(
            """SELECT arxiv_id FROM works WHERE primary_category = ''
               ORDER BY published DESC LIMIT ?""",
            (int(limit),),
        )
    ]
    if not waiting:
        return f"{topic}: every row already states the category arXiv gave it"
    papers = source.by_ids(waiting)
    filled = 0
    for paper in papers:
        if not paper.get("primary"):
            continue
        store.upsert(
            connection,
            paper["arxiv_id"],
            paper["title"],
            paper["published"],
            primary=paper["primary"],
            categories=paper.get("categories", []),
        )
        filled += 1
    return f"{topic}: filled {filled} of {len(waiting)} rows asked in one request"


def prune(topic):
    """Drop this topic's queued papers that are older than its floor.

    Contract: a topic with no floor is asking for the whole archive and is left alone, so
    `prune` can be run without first checking whether a floor was stated.
    """
    found, connection, _ = _index(topic)
    floor = interests.floor(found)
    if not floor:
        return f"{topic}: no floor, so nothing is pruned (the topic asks for everything)"
    edge = time.strftime("%Y-%m-%d", time.gmtime(floor))
    gone = store.prune_queued(connection, edge)
    return f"{topic}: dropped {gone} unread rows published before {edge}; digests kept"


def _rooms(primary, allowed):
    """Whether the category arXiv filed a paper under is one the topic accepts.

    Contract: this reads the paper's *primary* category, not the query's `cat:` filter —
    that one matches a paper cross-listed anywhere, so a control-theory paper listed in
    `eess.SY` with `cs.AI` as a cross-list passes the query and must still be dropped.
    """
    return any(str(primary).startswith(str(prefix)) for prefix in allowed)


def _families(profile, families):
    """Each stated family with the synonyms the topic gives its members."""
    listed = [set(family) for family in profile.get("synonyms") or []]
    groups = []
    for family in families:
        group = set(family)
        for other in listed:
            if group & other:
                group |= other
        groups.append(group)
    return groups


def _hits(text, groups):
    """Whether the text carries a member of any group."""
    lowered = str(text or "").lower()
    return any(any(member in lowered for member in group) for group in groups)


def _every(text, groups):
    """Whether the text carries a member of *every* group.

    Contract: a topic's `must` is a list of families that must all be present, each family
    satisfied by any one of its words. That is what makes `agent-harness` mean the
    crossing instead of either half.
    """
    lowered = str(text or "").lower()
    return all(any(member in lowered for member in group) for group in groups)


def _carries(title, words):
    """Whether a title carries any of these words.

    Contract: this is the only relevance gate the skill has that does not read the paper.
    It exists because a conjunction of shared words cannot tell "we synthesised a
    benchmark" from "we measured on a synthesised benchmark": the words are the same, and
    only the role differs. What the title names is the cheapest stand-in for that role.
    """
    lowered = " ".join(str(title or "").lower().split())
    return any(word and word in lowered for word in words)


def read(topic, arxiv_id):
    """Take one paper's own source, and say where the text is.

    Contract: a paper already in `raw/` is not fetched twice; the index row is what says
    whether it has been read. The answer is where to read, never the paper itself.
    """
    _, connection, _ = _index(topic)
    home = _raw(arxiv_id)
    meta_path = os.path.join(home, "meta.json")
    if os.path.isfile(meta_path):
        with open(meta_path, encoding="utf-8") as handle:
            kept = json.load(handle)
        store.set_status(
            connection,
            arxiv_id,
            kept.get("status", store.FETCHED),
            kept.get("tier", ""),
            home,
        )
        row = store.work(connection, arxiv_id) or {}
        if not row.get("keywords"):
            tex_path = os.path.join(home, "paper.tex")
            if os.path.isfile(tex_path):
                with open(tex_path, encoding="utf-8", errors="replace") as handle:
                    store.set_keywords(connection, arxiv_id, source.keywords(handle.read()))
        return kept
    taken = source.fetch(arxiv_id)
    if not taken["markdown"] and taken["tier"] != "pdf":
        paged = source.paged(arxiv_id)
        if paged["markdown"]:
            taken = {
                "tier": paged["tier"],
                "markdown": paged["markdown"],
                "tex": "",
                "bib": "",
                "bbl": "",
                "note": paged.get("note", ""),
            }
    os.makedirs(home, exist_ok=True)
    paper = os.path.join(home, "paper.md")
    if taken["markdown"]:
        with open(paper, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(taken["markdown"])
    for name, text in (("refs.bib", taken.get("bib")), ("refs.bbl", taken.get("bbl"))):
        if text:
            with open(os.path.join(home, name), "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
    if taken.get("tex"):
        with open(os.path.join(home, "paper.tex"), "w", encoding="utf-8", newline="\n") as handle:
            handle.write(taken["tex"])
    status = store.FETCHED if taken["markdown"] else store.PDF_ONLY
    row = store.work(connection, arxiv_id) or {}
    words = source.keywords(taken.get("tex") or "")
    if words:
        store.set_keywords(connection, arxiv_id, words)
    answer = {
        "arxiv_id": arxiv_id,
        "title": row.get("title", ""),
        "tier": taken["tier"],
        "status": status,
        "chars": len(taken["markdown"]),
        "path": paper if taken["markdown"] else "",
        "sections": source.sections(taken["markdown"]),
        "keywords": words,
        "categories": row.get("categories", ""),
        "primary_category": row.get("primary_category", ""),
        "note": taken.get("note", ""),
    }
    with open(meta_path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(answer, handle, ensure_ascii=False, indent=2)
    store.set_status(connection, arxiv_id, status, taken["tier"], home)
    return answer


#: A word too common to say anything about a title on its own; a reference is judged by
#: the rest of its topic's words.
COMMON = frozenset(
    "data task tasks agent agents model models llm llms context token tokens use using".split()
)


def _gate_words(profile):
    """The families a topic's own queries name, for judging a reference by its title."""
    words = []
    for query in profile["queries"]:
        for term in re.findall(r"(?:ti|abs):([A-Za-z0-9\-]+)", query):
            lowered = term.lower()
            if lowered not in COMMON:
                words.append(lowered)
    return _groups(profile, [[word] for word in words])


def _passes(profile, gate, title):
    """Whether a reference title is this topic's kind of paper, judged without reading it.

    Contract: the `must` list is not applied here. It exists to keep a *search hit* in
    line, where the topic's own words are what found it; a reference was found by being
    cited, and demanding that the cited title repeat the topic's name would leave the
    canon out -- `must` would drop every paper about agents that never says "harness".
    What a reference must pass is the topic's own vocabulary, and its refusals.
    """
    if profile["reject"] and _carries(title, profile["reject"]):
        return False
    return _hits(title, gate) if gate else True


def expand(topic, arxiv_id):
    """Record what one paper cites, and queue the cited papers this index can name.

    Contract: no network. A reference that names no identifier is stored as the text the
    author wrote; `resolve` is what turns those into papers, one paced lookup at a time,
    because ninety lookups do not fit in the two minutes one call has.
    """
    _, connection, _ = _index(topic)
    home = _raw(arxiv_id)
    if not os.path.isdir(home):
        raise ValueError(f"{arxiv_id} has not been read yet: call `read` first")
    taken = {}
    for name in ("refs.bib", "refs.bbl", "paper.tex"):
        path = os.path.join(home, name)
        if os.path.isfile(path):
            with open(path, encoding="utf-8", errors="replace") as handle:
                taken[name] = handle.read()
    found = refs.entries(
        bib=taken.get("refs.bib", ""),
        bbl=taken.get("refs.bbl", ""),
        tex=taken.get("paper.tex", ""),
    )
    if not found:
        return f"{arxiv_id}: no reference list could be read from its source"
    said = refs.contexts(taken.get("paper.tex", ""))
    profile = interests.topic(topic)
    gate = _gate_words(profile)
    named = 0
    dropped = 0
    for entry in found:
        cited = entry.get("arxiv") or ""
        title = entry.get("title", "")
        context = said.get(entry.get("key", ""), "")
        if not cited and not title:
            continue
        if not _passes(profile, gate, title):
            dropped += 1
            continue
        key = cited or "unresolved:" + re.sub(r"\W+", "-", title.lower())[:80]
        if store.add_edge(
            connection,
            arxiv_id,
            key,
            title=title,
            venue=entry.get("venue", ""),
            year=entry.get("year", ""),
            context=context,
        ) and cited:
            store.upsert(connection, cited)
            named += 1
    return (
        f"{arxiv_id}: {len(found)} references, {named} queued with an arXiv id, "
        f"{dropped} dropped by the topic's own words"
    )


def _overlap(reference, candidate):
    """How much of a reference's title the candidate's title carries.

    Contract: a title search answers something for any words it is given, so a hit is
    believed only when most of the reference's own words are in it. A lookup that
    resolves to the wrong paper is worse than one that resolves to none: it would put a
    stranger into the index and count it as cited.
    """
    words = {
        word for word in re.findall(r"[a-z0-9]+", (reference or "").lower()) if len(word) > 2
    }
    if not words:
        return 0.0
    found = set(re.findall(r"[a-z0-9]+", (candidate or "").lower()))
    return len(words & found) / len(words)


def resolve(topic, limit=10):
    """Turn text-only references into papers, by asking arXiv for the title.

    Contract: one lookup per reference and a three-second pause between lookups, so a
    call resolves at most a handful. The ones that still match nothing stay in the index
    as text: a field's canon is not smaller for being unfindable.
    """
    _, connection, _ = _index(topic)
    wanted = connection.execute(
        """SELECT cited, title, COUNT(*) AS n FROM edges
           WHERE cited LIKE 'unresolved:%' AND title <> ''
           GROUP BY cited ORDER BY n DESC LIMIT ?""",
        (int(limit),),
    ).fetchall()
    if not wanted:
        return "nothing to resolve: every reference either names a paper or has no title"
    landed, missed = [], []
    for row in wanted:
        title = row["title"]
        words = [word for word in re.findall(r"[A-Za-z0-9\-]+", title) if len(word) > 2]
        if len(words) < 3:
            missed.append(title)
            continue
        asked = " AND ".join(f"ti:{word}" for word in words[:10])
        try:
            hits = source.query([asked], [], limit=3)
        except RuntimeError as failed:
            return f"arXiv refused a lookup: {failed}"
        paper = None
        for hit in hits:
            if _overlap(title, hit["title"]) >= 0.6:
                paper = hit
                break
        if paper is None:
            missed.append(title)
            continue
        store.upsert(connection, paper["arxiv_id"], paper["title"], paper["published"])
        connection.execute(
            "UPDATE edges SET cited = ? WHERE cited = ?", (paper["arxiv_id"], row["cited"])
        )
        connection.execute(
            "UPDATE works SET in_degree = in_degree + ? WHERE arxiv_id = ?",
            (row["n"], paper["arxiv_id"]),
        )
        connection.commit()
        landed.append(f"{paper['arxiv_id']} {paper['title']}")
    said = [f"resolved {len(landed)}:" if landed else "resolved none"]
    said.extend(f"- {line}" for line in landed)
    if missed:
        said.append(f"still text only: {len(missed)} (first: {missed[0][:80]})")
    return "\n".join(said)


def pending(topic, limit=20):
    """The papers this topic still owes a reading, inside its floor first.

    Contract: a paper older than the floor still appears -- it is what the field cites --
    but it is marked, because a reference pulled in by `expand` is not this week's news
    and must not be mistaken for it.
    """
    found, connection, _ = _index(topic)
    floor = interests.floor(found)
    edge = time.strftime("%Y-%m-%d", time.gmtime(floor)) if floor else ""
    rows = store.pending(connection, limit, edge)
    if not rows:
        return "nothing pending: every paper this topic found has been digested"
    lines = []
    for row in rows:
        where = os.path.join(_raw(row["arxiv_id"]), "paper.md")
        path = where if os.path.isfile(where) else "not read yet"
        older = " [before the floor]" if edge and row["published"] < edge else ""
        lines.append(
            f"- {row['arxiv_id']} {row['published']} cited-by {row['in_degree']} "
            f"{row['status']}{older} {row['title'][:90]} [{path}]"
        )
    return "\n".join(lines)


def skip(topic, arxiv_id, why):
    """Judge a paper out of scope, so no turn is ever owed for it again.

    Contract: the reason is required. A rejection nobody explained is a hole in the
    field: the next reader cannot tell a duplicate from a mistake, and a topic that
    silently shrank looks the same as a topic nobody searched.
    """
    _, connection, _ = _index(topic)
    row = store.work(connection, arxiv_id)
    if row is None:
        raise ValueError(f"{arxiv_id} is not in this topic's index: `find` it first")
    said = " ".join(str(why or "").split())
    if not said:
        raise ValueError("skip needs a reason: why is this paper out of scope")
    store.skip_row(connection, arxiv_id, said)
    return f"{arxiv_id} skipped: {said}"


def round(topic, papers=4):
    """One round of a topic: everything that needs no model, in one call.

    Contract: the answer is a work list. It finds, refreshes the taxonomy, takes the head
    of the queue, fetches each paper's own source, records what those papers cite, and
    lays the survey material out again -- and then hands back the paths to read. It
    never guesses a digest: `digest` and `skip` are the model's, and this cannot write
    them for it.
    """
    found, connection, _ = _index(topic)
    lines = [f"== {topic}"]
    floor = interests.floor(found)
    edge = time.strftime("%Y-%m-%d", time.gmtime(floor)) if floor else ""
    last = int(store.meta_get(connection, LAST_POLL, "0") or 0)
    if last and not floor:
        lines.append(f"asked before: {time.strftime('%Y-%m-%d %H:%M', time.gmtime(last))}")
    lines.append(find(topic).splitlines()[0])
    try:
        lines.append(refresh(topic))
    except RuntimeError as failed:
        lines.append(f"taxonomy not refreshed: {failed}")
    queue = store.pending(connection, int(papers), edge)
    if not queue:
        lines.append("nothing to read")
        return "\n".join(lines)
    for row in queue:
        arxiv_id = row["arxiv_id"]
        try:
            taken = read(topic, arxiv_id)
        except RuntimeError as failed:
            lines.append(f"- {arxiv_id} could not be fetched: {failed}")
            continue
        lines.append(
            f"- {arxiv_id} [{taken['tier']}] {str(taken['title'])[:80]}\n"
            f"  read: {taken['path'] or '(no text)'}\n"
            f"  sections: {', '.join(taken['sections'][:6]) or '(none)'}"
        )
        try:
            lines.append(f"  {expand(topic, arxiv_id)}")
        except (RuntimeError, ValueError) as failed:
            lines.append(f"  references not read: {failed}")
    lines.append(survey(topic))
    lines.append(
        "now read those files and answer one of two ways per paper: "
        f"digest('{topic}', id, ...) or skip('{topic}', id, why)"
    )
    return "\n".join(lines)


def daily(papers=0):
    """Ask every topic whose period is up what is new, and say who owes a reading.

    Contract: this is the cheap half of a round -- one search per due topic, no paper is
    fetched -- so a daily turn can cost a handful of seconds and then spend its two
    minutes on `round` for the one topic it chooses.
    """
    lines = []
    for name in sorted(interests.load()):
        state = due(name)
        if state.startswith("not due"):
            lines.append(f"{name}: {state}")
            continue
        try:
            said = find(name).splitlines()[0]
        except RuntimeError as failed:
            lines.append(f"{name}: arXiv did not answer: {failed}")
            continue
        lines.append(f"{name}: {said}")
    return "\n".join(lines)


def digest(
    topic,
    arxiv_id,
    problem,
    method,
    claims,
    relation="",
    open_questions="",
    venue="",
    year="",
):
    """Store what one paper says, in the fields every other paper's digest has.

    Contract: the fields are the whole of a digest. What the paper was read from is added
    here from the index, never from the reader's word, so no digest can claim a full text
    it did not have.
    """
    _, connection, _ = _index(topic)
    row = store.work(connection, arxiv_id)
    if row is None:
        raise ValueError(f"{arxiv_id} is not in this topic's index: `find` it first")
    fields = {
        "problem": " ".join(str(problem).split()),
        "method": " ".join(str(method).split()),
        "claims": " ".join(str(claims).split()),
        "relation": " ".join(str(relation).split()),
        "open_questions": " ".join(str(open_questions).split()),
        "venue": " ".join(str(venue).split()),
        "year": " ".join(str(year).split()),
        "arxiv_id": arxiv_id,
        "title": row["title"],
        "published": row["published"],
        "tier": row["tier"],
        "cites": row["in_degree"],
    }
    store.set_digest(connection, arxiv_id, fields)
    return f"{arxiv_id} digested from {row['tier'] or 'no text'}: {fields['problem'][:120]}"


def survey(topic, limit=200):
    """Lay the index out as material for a survey, and say where it was written.

    Contract: this writes the field's evidence, not its prose. The digests are what was
    read; the unwritten entries are named so a survey cannot quietly pretend the field
    is only what has been read so far.
    """
    found, connection, directory = _index(topic)
    rows = connection.execute(
        """SELECT * FROM works WHERE status = ? ORDER BY in_degree DESC, published DESC
           LIMIT ?""",
        (store.DIGESTED, int(limit)),
    ).fetchall()
    counts = store.counted(connection)
    unread = connection.execute(
        """SELECT cited, title, COUNT(*) AS n FROM edges
           WHERE cited LIKE 'unresolved:%' GROUP BY cited ORDER BY n DESC LIMIT 25"""
    ).fetchall()
    hot = connection.execute(
        """SELECT arxiv_id, title, in_degree FROM works WHERE status <> ?
           ORDER BY in_degree DESC LIMIT 25""",
        (store.DIGESTED,),
    ).fetchall()
    lines = [
        f"# {topic}: material for a survey",
        "",
        f"Period: {found['period']}s. Rows: "
        + ", ".join(f"{name} {count}" for name, count in sorted(counts.items())),
        "",
        "## Digests, most cited within this index first",
        "",
    ]
    for row in rows:
        digest_fields = json.loads(row["digest"] or "{}")
        lines.append(f"### {row['arxiv_id']} {row['title']}")
        lines.append(
            f"read from {row['tier'] or 'nothing'}; cited by {row['in_degree']} "
            f"of the papers here; {row['published']}"
        )
        for name in ("problem", "method", "claims", "relation", "open_questions"):
            value = digest_fields.get(name, "")
            if value:
                lines.append(f"- {name}: {value}")
        if digest_fields.get("venue"):
            lines.append(f"- venue: {digest_fields['venue']} {digest_fields.get('year', '')}")
        lines.append("")
    if hot:
        lines.append("## Queued and not yet read, most cited here first")
        lines.append("")
        lines.extend(
            f"- {row['arxiv_id']} cited-by {row['in_degree']} {row['title']}"
            for row in hot
        )
        lines.append("")
    if unread:
        lines.append("## Cited here but not findable as a paper")
        lines.append("")
        lines.extend(f"- cited by {row['n']}: {row['title']}" for row in unread)
        lines.append("")
    written = os.path.join(directory, "survey-material.md")
    with open(written, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines))
    return (
        f"{len(rows)} digests, {len(hot)} queued, {len(unread)} unresolved references "
        f"-> {written}"
    )


def status(topic):
    """How far this topic has got, and when it is asked again."""
    found, connection, directory = _index(topic)
    counts = store.counted(connection)
    last = int(store.meta_get(connection, LAST_POLL, "0") or 0)
    when = (
        time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(last))
        if last
        else "never"
    )
    return (
        f"{topic}: last asked {when}; period {found['period']}s; "
        + ", ".join(f"{name} {count}" for name, count in sorted(counts.items()))
        + f"; index {os.path.join(directory, 'index.db')}"
    )
