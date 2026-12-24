# /// script
# requires-python = ">=3.11"
# dependencies = ["markdownify>=1.2"]
# ///
"""A page's markup on stdin, the same page as markdown on stdout.

# Contract

The dependency is declared here and nowhere else: this header is what `uv run`
builds an environment from, so the conversion needs nothing installed in the
home's runner and no other skill pays for it. Both ends are UTF-8 bytes, so the
console's code page never reaches the text.

# Invariant

What is dropped is dropped whole, text included: `markdownify`'s own `strip` takes
the tag and leaves the words inside it, so the elements are decomposed from the
tree first. `head` goes with them -- what the page is called is the caller's to
state, and a body that opens with its own title is a title said twice.
"""

import sys

from bs4 import BeautifulSoup  # ty: ignore[unresolved-import]  # inline uv script dependency, not in check venv
from markdownify import markdownify  # ty: ignore[unresolved-import]  # inline uv script dependency, not in check venv

#: Elements whose content is the page's behaviour or its metadata, never its text.
DROPPED = ("script", "style", "noscript", "template", "svg", "head")

parsed = BeautifulSoup(sys.stdin.buffer.read().decode("utf-8", "replace"), "html.parser")
for element in parsed(DROPPED):
    element.decompose()
sys.stdout.buffer.write(
    markdownify(str(parsed.body or parsed), heading_style="ATX").encode("utf-8")
)
