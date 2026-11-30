"""The topic file: one file, many topics, each with its own period.

Contract: `~/.agents/research/interests.toml` maps a topic name to the words that find
it, the categories it lives in, and how often it is asked. It is the user's file, so it
lives outside every repository: a research direction is not code.

    [harness-exp]
    period = "24h"
    queries = ['all:"agent harness"', 'abs:"context compaction"']
    categories = ["cs.AI", "cs.CL"]
    seed_ids = ["2606.17799"]
"""

import calendar
import os
import time
import tomllib

#: Where a topic's own rows and artifacts live. `RESEARCH_HOME` moves the whole tree,
#: which is how a verification run keeps its hands off the user's index.
HOME = os.environ.get("RESEARCH_HOME") or os.path.join(
    os.path.expanduser("~"), ".agents", "research"
)

#: The topic file itself.
FILE = os.path.join(HOME, "interests.toml")

#: A topic that states no period is asked once a day.
DEFAULT_PERIOD = "24h"

#: What a period may be spelled in.
UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def root():
    """The directory every topic lives under."""
    return HOME


def path():
    """The topic file this process reads."""
    return FILE


def plain(topic):
    """A topic name as one directory name.

    # Invariant

    A topic is a name, never a path: a call that could spell `..` or a separator would
    read and write outside the root, and the root is the user's whole research tree.
    """
    name = str(topic or "").strip()
    if not name:
        raise ValueError("a topic needs a name")
    if name in (".", "..") or "/" in name or "\\" in name or ":" in name:
        raise ValueError(f"{name!r} is not a topic name: no separators, no dots")
    return name


def directory(topic):
    """Where one topic's index and artifacts live."""
    return os.path.join(HOME, plain(topic))


def floor(topic):
    """The oldest paper this topic wants, as seconds since the epoch; 0 when it wants all.

    Contract: `since` is a date and `window` is how far back from now; the later of the
    two is the floor. A topic that states neither has no floor, which is the only way to
    ask for the whole archive, and it is never the default of a direction that is being
    followed forward.
    """
    stamps = []
    stated = topic.get("since")
    if stated:
        try:
            stamps.append(calendar.timegm(time.strptime(str(stated).strip(), "%Y-%m-%d")))
        except ValueError:
            raise ValueError(
                f"since {stated!r} is not a date: spell it like `2026-11-01`"
            ) from None
    span = topic.get("window")
    if span:
        stamps.append(int(time.time()) - seconds(span))
    return max(stamps) if stamps else 0


def seconds(spelling):
    """A period as a number of seconds: `24h`, `7d`, `90m`, or a plain count of seconds."""
    text = str(DEFAULT_PERIOD if spelling is None else spelling).strip().lower()
    if not text:
        raise ValueError("a period needs a value")
    unit = UNITS.get(text[-1])
    number = text[:-1] if unit else text
    scale = unit or 1
    try:
        value = float(number)
    except ValueError:
        raise ValueError(
            f"{spelling!r} is not a period: spell it like `24h`, `7d`, `90m` or `3600`"
        ) from None
    if value <= 0:
        raise ValueError(f"{spelling!r} is not a period: it must be longer than nothing")
    return int(value * scale)


def load():
    """Every topic, with its period already in seconds and its words already listed."""
    try:
        with open(FILE, "rb") as handle:
            document = tomllib.load(handle)
    except FileNotFoundError:
        raise ValueError(
            f"no topic file at {FILE}: write one `[topic]` section per field to watch"
        ) from None
    except tomllib.TOMLDecodeError as broken:
        raise ValueError(f"{FILE} is not readable as TOML: {broken}") from None
    topics = {}
    for name, body in document.items():
        if not isinstance(body, dict):
            raise ValueError(f"{FILE}: `{name}` is a topic, so it is a table of keys")
        topics[plain(name)] = {
            "name": name,
            "period": seconds(body.get("period")),
            "queries": [str(word) for word in body.get("queries") or []],
            "categories": [str(word) for word in body.get("categories") or []],
            "seed_ids": [str(word) for word in body.get("seed_ids") or []],
            "since": body.get("since"),
            "window": body.get("window"),
            "must": [
                [str(member).lower() for member in (family if isinstance(family, list) else [family])]
                for family in body.get("must") or []
                if family
            ],
            "reject": [str(word).lower() for word in body.get("reject") or []],
            "primary": [str(room) for room in body.get("primary") or []],
            "within": [str(room) for room in body.get("within") or []],
            "brief": str(body.get("brief") or "").strip(),
            "synonyms": [
                [str(member).lower() for member in family]
                for family in body.get("synonyms") or []
                if family
            ],
        }
    if not topics:
        raise ValueError(f"{FILE} names no topic")
    return topics


def topic(name):
    """One topic, or a refusal that lists the ones the file does have."""
    topics = load()
    wanted = plain(name)
    found = topics.get(wanted)
    if found is None:
        raise ValueError(
            f"{FILE} has no `[{wanted}]`; it has {', '.join(sorted(topics))}"
        )
    return found
