#!/bin/bash
# Execution-only reproducer for issue 1 (startup hang with --enable-phone-mic --enable-https).
# Runs the bounded carrier: launches run_cmd, waits 25 s, captures raw evidence.
uv run python "D:\Projects\home-karaoke-system\.bugfix\1\reproduction\bounded_run.py" "D:\Projects\home-karaoke-system\.bugfix\1\reproduction\attempt1_raw" 25