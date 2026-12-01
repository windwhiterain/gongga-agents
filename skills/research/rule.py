"""One boolean expression over a paper, and nothing else.

Contract: a topic states `filter` once -- `(harness OR agent) AND NOT safety`,
`cat:cs.*` -- and this file decides whether a paper is the topic's kind. There is no
second gate anywhere: the title check, the abstract check, the category check and the
refusals are all the same expression.

    expr   := term (OR term)*
    term   := factor (AND factor)*
    factor := NOT factor | '(' expr ')' | atom
    atom   := word | cat:pattern

`AND` binds tighter than `OR`, as it does everywhere else. A word matches its synonym
family anywhere in the title or the abstract; `cat:` matches **every** category the paper
carries, so `cat:cs.*` means the paper is filed in computer science and nowhere else.
A field the caller does not have -- a reference has no categories -- is not a refusal: an
unknown is left to the caller that can check it.
"""

import re

TOKEN = re.compile(
    r"""\s*(
        \(|\)|
        \bAND\b|\bOR\b|\bNOT\b|
        cat:[A-Za-z0-9.*_-]+|
        [A-Za-z0-9][A-Za-z0-9_.*_-]*
    )""",
    re.X,
)


class Rule(ValueError):
    """A filter that does not parse, said as what was expected instead."""


def tokens(text):
    """The expression's tokens, in order."""
    out = []
    position = 0
    source = str(text or "")
    while position < len(source):
        if not source[position:].strip():
            break
        match = TOKEN.match(source, position)
        if match is None:
            raise Rule(f"{source[position:].strip()[:20]!r} is not a term of a filter")
        out.append(match.group(1))
        position = match.end()
    if not out:
        raise Rule("a filter is an expression: `(word OR word) AND NOT word`")
    return out


class _Parser:
    def __init__(self, items):
        self.items = items
        self.at = 0

    def peek(self):
        return self.items[self.at] if self.at < len(self.items) else ""

    def take(self):
        item = self.peek()
        self.at += 1
        return item

    def expression(self):
        parts = [self.term()]
        while self.peek() == "OR":
            self.take()
            parts.append(self.term())
        return parts[0] if len(parts) == 1 else ("or", parts)

    def term(self):
        parts = [self.factor()]
        while self.peek() == "AND":
            self.take()
            parts.append(self.factor())
        return parts[0] if len(parts) == 1 else ("and", parts)

    def factor(self):
        item = self.take()
        if item == "NOT":
            return ("not", self.factor())
        if item == "(":
            inner = self.expression()
            if self.take() != ")":
                raise Rule("a filter needs a closing parenthesis")
            return inner
        if not item:
            raise Rule("a filter ends with an operator")
        if item.startswith("cat:"):
            return ("cat", item[4:].lower())
        return ("word", item.lower())


def parse(text):
    """A filter's expression tree."""
    parser = _Parser(tokens(text))
    node = parser.expression()
    if parser.at != len(parser.items):
        raise Rule(f"{parser.peek()!r} comes after a complete expression")
    return node


def family(word, synonyms):
    """The word and every synonym the topic says names the same thing."""
    members = {word}
    for group in synonyms or []:
        lowered = {str(member).lower() for member in group}
        if word in lowered:
            members |= lowered
    return members


def evaluate(node, paper, synonyms=()):
    """Whether a paper satisfies the expression.

    `paper` is `{"text": ..., "categories": [...]}`. A missing `categories` means the
    caller has not seen them; that atom is then true, so an expression never refuses a
    paper for a field nobody looked at.
    """
    kind = node[0]
    if kind == "or":
        return any(evaluate(child, paper, synonyms) for child in node[1])
    if kind == "and":
        return all(evaluate(child, paper, synonyms) for child in node[1])
    if kind == "not":
        return not evaluate(node[1], paper, synonyms)
    if kind == "cat":
        rooms = paper.get("categories")
        if rooms is None:
            return True
        pattern = node[1]
        if pattern.endswith("*"):
            stem = pattern[:-1]
            return all(str(room).lower().startswith(stem) for room in rooms)
        return all(str(room).lower() == pattern for room in rooms)
    text = str(paper.get("text") or "").lower()
    return any(member in text for member in family(node[1], synonyms))
