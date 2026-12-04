"""The entry point the scheduled task runs, with no package machinery in the way.

The task's action is a command line, not an import: this file puts the skill's own
directory on the path and hands the words to `signin.main`, which is the same code the
`claim` function runs.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import signin  # noqa: E402

if __name__ == "__main__":
    sys.exit(signin.main(sys.argv[1:]))
