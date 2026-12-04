"""A topic's index: sqlite, so every question is a lookup and never a scan.

Contract: `works` is one row per paper this topic has ever seen, keyed by the arXiv id
without its version, so a re-submission is the same row. `edges` is what one paper's
reference list said, including the entries no paper could be found for — an entry that
resolved to nothing is still evidence of what the field cites.

# Invariant

`in_degree` is written when an edge lands, never computed by counting: the whole point
of the index is that "how much this field cites it" is one column read.
"""

import json
import os
import sqlite3
import time

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS works(
         arxiv_id   TEXT PRIMARY KEY,
         title      TEXT NOT NULL DEFAULT '',
         published  TEXT NOT NULL DEFAULT '',
         status     TEXT NOT NULL DEFAULT 'queued',
         tier       TEXT NOT NULL DEFAULT '',
         path       TEXT NOT NULL DEFAULT '',
         in_degree  INTEGER NOT NULL DEFAULT 0,
         digest     TEXT NOT NULL DEFAULT '',
         first_seen INTEGER NOT NULL DEFAULT 0,
         fetched_at INTEGER NOT NULL DEFAULT 0,
         primary_category TEXT NOT NULL DEFAULT '',
         categories TEXT NOT NULL DEFAULT '',
         keywords   TEXT NOT NULL DEFAULT '',
         note       TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS edges(
         citing  TEXT NOT NULL,
         cited   TEXT NOT NULL,
         title   TEXT NOT NULL DEFAULT '',
         venue   TEXT NOT NULL DEFAULT '',
         year    TEXT NOT NULL DEFAULT '',
         context TEXT NOT NULL DEFAULT '',
         PRIMARY KEY(citing, cited))""",
    "CREATE INDEX IF NOT EXISTS edges_cited ON edges(cited)",
    "CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '')",
)

#: The statuses a row may hold, and what each one means for the next call.
QUEUED = "queued"
FETCHED = "fetched"
DIGESTED = "digested"
UNRESOLVED = "unresolved"
PDF_ONLY = "pdf_only"
#: An agent read enough to judge the paper out of scope. It is a verdict, not a reading.
SKIPPED = "skipped"


def connect(topic, directory):
    """The index of one topic, created where it does not exist yet."""
    os.makedirs(directory, exist_ok=True)
    connection = sqlite3.connect(os.path.join(directory, "index.db"), timeout=30.0)
    connection.row_factory = sqlite3.Row
    for statement in SCHEMA:
        connection.execute(statement)
    connection.commit()
    _migrate(connection)
    return connection


#: A column an index made by an earlier build does not have yet.
LATER = (
    ("primary_category", "TEXT NOT NULL DEFAULT ''"),
    ("note", "TEXT NOT NULL DEFAULT ''"),
    ("categories", "TEXT NOT NULL DEFAULT ''"),
    ("keywords", "TEXT NOT NULL DEFAULT ''"),
)


def _migrate(connection):
    """Add a column this file grew after the index was made; existing rows keep theirs.

    The last statement repairs a row whose status a re-read lowered: a row that holds a
    digest has been digested, and the state a cached `meta.json` remembers is older than
    the digest it cannot know about.
    """
    have = {row["name"] for row in connection.execute("PRAGMA table_info(works)")}
    for name, kind in LATER:
        if name not in have:
            connection.execute(f"ALTER TABLE works ADD COLUMN {name} {kind}")
    connection.execute(
        "UPDATE works SET status = 'digested' WHERE digest <> '' AND status <> 'digested'"
    )
    connection.commit()


def work(connection, arxiv_id):
    """One row, or None."""
    found = connection.execute(
        "SELECT * FROM works WHERE arxiv_id = ?", (arxiv_id,)
    ).fetchone()
    return None if found is None else dict(found)


def upsert(connection, arxiv_id, title="", published="", status=QUEUED, primary="", categories=""):
    """Add a paper this index has not seen, and leave a row it has seen alone.

    # Invariant

    A row that exists keeps its status and its degree: a paper found again by a second
    query is the same paper, and re-queueing it would read what was already read.
    """
    now = int(time.time())
    connection.execute(
        """INSERT INTO works(arxiv_id, title, published, status, first_seen, primary_category, categories)
           VALUES(?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(arxiv_id) DO UPDATE SET
             title = CASE WHEN excluded.title <> '' THEN excluded.title ELSE works.title END,
             published = CASE WHEN excluded.published <> ''
                              THEN excluded.published ELSE works.published END,
             primary_category = CASE WHEN excluded.primary_category <> ''
                            THEN excluded.primary_category ELSE works.primary_category END,
             categories = CASE WHEN excluded.categories <> ''
                               THEN excluded.categories ELSE works.categories END""",
        (
            arxiv_id,
            title or "",
            published or "",
            status,
            now,
            primary or "",
            ",".join(categories or []),
        ),
    )
    connection.commit()
    return work(connection, arxiv_id)


def set_status(connection, arxiv_id, status, tier="", path=""):
    """Move a row along, with what the move produced.

    # Invariant

    A digested row never moves back to a reading state: a digest is the record of a read
    that happened, and fetching the file again does not unread the paper.
    """
    held = connection.execute(
        "SELECT status FROM works WHERE arxiv_id = ?", (arxiv_id,)
    ).fetchone()
    if held is not None and held["status"] == DIGESTED and status != DIGESTED:
        status = DIGESTED
    connection.execute(
        """UPDATE works SET status = ?, tier = ?, path = ?, fetched_at = ?
           WHERE arxiv_id = ?""",
        (status, tier or "", path or "", int(time.time()), arxiv_id),
    )
    connection.commit()


def set_keywords(connection, arxiv_id, words):
    """Store the terms the authors declared, which the source is the only place to read."""
    connection.execute(
        "UPDATE works SET keywords = ? WHERE arxiv_id = ?",
        (", ".join(words or []), arxiv_id),
    )
    connection.commit()


def skip_row(connection, arxiv_id, why):
    """Record that an agent judged a paper out of scope, and why.

    # Invariant

    The row and its edges stay: a rejected paper was still cited by whatever cited it,
    and the degree it carried is the field's, not this topic's. What changes is that no
    turn is owed for it again.
    """
    connection.execute(
        "UPDATE works SET status = ?, note = ? WHERE arxiv_id = ?",
        (SKIPPED, why or "", arxiv_id),
    )
    connection.commit()


def adopt(connection, row, status=FETCHED):
    """Give this topic a paper another topic found, keeping what that topic learned.

    # Invariant

    A row this topic already holds is not touched: what the target read is not undone by
    another field's copy of the same paper. The source's tier, path, categories and
    timestamps travel, so `pending` can name the file and `digest` knows what the paper
    was read from; `in_degree` does not, because "how much this field cites it" is the
    target's own question and its own edges answer it.
    """
    if work(connection, row["arxiv_id"]) is not None:
        return False
    connection.execute(
        """INSERT INTO works(arxiv_id, title, published, status, tier, path, in_degree,
                             digest, first_seen, fetched_at, primary_category, categories,
                             keywords, note)
           VALUES(?, ?, ?, ?, ?, ?, 0, '', ?, ?, ?, ?, ?, '')""",
        (
            row["arxiv_id"],
            row["title"],
            row["published"],
            status,
            row["tier"],
            row["path"],
            row["first_seen"],
            row["fetched_at"],
            row["primary_category"],
            row["categories"],
            row["keywords"],
        ),
    )
    connection.commit()
    return True


def set_digest(connection, arxiv_id, fields):
    """Store a digest as one JSON object and call the row read."""
    connection.execute(
        "UPDATE works SET digest = ?, status = ? WHERE arxiv_id = ?",
        (json.dumps(fields, ensure_ascii=False), DIGESTED, arxiv_id),
    )
    connection.commit()


def add_edge(connection, citing, cited, title="", venue="", year="", context=""):
    """One reference, and the degree it adds.

    # Invariant

    A repeated edge adds nothing: a paper that cites the same work in three sentences is
    still one citation, and the first sentence that named it stays the recorded context.
    """
    landed = connection.execute(
        """INSERT OR IGNORE INTO edges(citing, cited, title, venue, year, context)
           VALUES(?, ?, ?, ?, ?, ?)""",
        (citing, cited, title or "", venue or "", year or "", context or ""),
    )
    if landed.rowcount:
        connection.execute(
            "UPDATE works SET in_degree = in_degree + 1 WHERE arxiv_id = ?", (cited,)
        )
    connection.commit()
    return bool(landed.rowcount)


def pending(connection, limit=20, since=""):
    """The papers this topic still owes a reading, newest first.

    Contract: order is the publication date and nothing else. A paper inside the floor
    outranks one outside it because it is newer, not because it is preferred -- and the
    degree only breaks a tie on the same day, so a reference pulled in by `expand` can
    never jump ahead of this week's work.
    """
    rows = connection.execute(
        """SELECT * FROM works WHERE status IN (?, ?)
           ORDER BY (published >= ?) DESC, published DESC, in_degree DESC LIMIT ?""",
        (QUEUED, FETCHED, since or "", int(limit)),
    ).fetchall()
    return [dict(row) for row in rows]


def prune_queued(connection, edge):
    """Drop the rows still waiting to be read whose paper is older than `edge`.

    Contract: only rows nobody has read. A digest is evidence of what a paper said, so a
    floor that moved forward does not unmake it — it only stops the topic from spending
    its reading on papers that are no longer new.
    """
    cursor = connection.execute(
        "DELETE FROM works WHERE status IN (?, ?) AND published <> '' AND published < ?",
        (QUEUED, FETCHED, edge),
    )
    connection.commit()
    return cursor.rowcount


def counted(connection):
    """How many rows hold each status, as a plain mapping."""
    counts = {}
    for row in connection.execute(
        "SELECT status, COUNT(*) AS n FROM works GROUP BY status"
    ):
        counts[row["status"]] = row["n"]
    return counts


def meta_get(connection, key, default=""):
    """One stored fact about this topic, such as when it was last asked."""
    row = connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return default if row is None else row["value"]


def meta_set(connection, key, value):
    """Store one fact about this topic."""
    connection.execute(
        """INSERT INTO meta(key, value) VALUES(?, ?)
           ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
        (key, str(value)),
    )
    connection.commit()
