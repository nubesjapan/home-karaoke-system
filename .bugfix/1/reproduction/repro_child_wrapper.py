"""Traced reproduction wrapper (execution carrier).

Runs the PiKaraoke CLI entry exactly like the console script, but arms
faulthandler to dump ALL thread stacks to child_stacks.txt every 15 s, so a
startup hang shows precisely where each thread is blocked.
"""

import faulthandler
import sys
from pathlib import Path

STACKS = Path(r"D:\Projects\home-karaoke-system\.bugfix\1\reproduction\attempt2_traced") / "child_stacks.txt"
STACKS.parent.mkdir(parents=True, exist_ok=True)
_f = open(STACKS, "w", encoding="utf-8")
faulthandler.dump_traceback_later(15, repeat=True, file=_f)

sys.argv = ["pikaraoke"] + sys.argv[1:]

from pikaraoke.cli import main

main()