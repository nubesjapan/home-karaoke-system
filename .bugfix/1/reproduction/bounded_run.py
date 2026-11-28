"""Bounded execution carrier for the startup-hang reproducer.

Launches the run_cmd from execution_context.json, captures raw stdout/stderr,
waits up to N seconds, and records whether the process exited or was still
alive (killed). No verdict logic: alive-vs-exited is recorded as raw fact.
"""

import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(r"D:\Projects\home-karaoke-system")
CMD = [
    "uv",
    "run",
    "--with",
    "cryptography",
    "pikaraoke",
    "--headless",
    "--enable-phone-mic",
    "--enable-https",
    "--port",
    "5558",
]


def kill_tree(pid: int) -> None:
    try:
        import psutil

        parent = psutil.Process(pid)
        for child in parent.children(recursive=True):
            child.kill()
        parent.kill()
    except Exception:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], check=False)


def main() -> None:
    out_dir = Path(sys.argv[1])
    wait_seconds = int(sys.argv[2])
    out_dir.mkdir(parents=True, exist_ok=True)
    stdout_f = open(out_dir / "stdout.txt", "w", encoding="utf-8", errors="replace")
    stderr_f = open(out_dir / "stderr.txt", "w", encoding="utf-8", errors="replace")
    env = {**__import__("os").environ, "PYTHONUNBUFFERED": "1"}
    proc = subprocess.Popen(
        CMD,
        cwd=str(PROJECT_ROOT),
        stdout=stdout_f,
        stderr=stderr_f,
        env=env,
    )
    try:
        rc = proc.wait(timeout=wait_seconds)
        (out_dir / "exit_code.txt").write_text(str(rc))
    except subprocess.TimeoutExpired:
        (out_dir / "exit_code.txt").write_text(f"TIMEOUT_KILLED_AFTER_{wait_seconds}s")
        kill_tree(proc.pid)
    finally:
        stdout_f.close()
        stderr_f.close()


if __name__ == "__main__":
    main()