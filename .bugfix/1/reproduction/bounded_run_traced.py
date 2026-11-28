"""Bounded traced run: launches the wrapper with the issue's CLI flags."""

import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(r"D:\Projects\home-karaoke-system")
CMD = [
    "uv",
    "run",
    "--with",
    "cryptography",
    "python",
    r"D:\Projects\home-karaoke-system\.bugfix\1\reproduction\repro_child_wrapper.py",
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
    import os

    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    proc = subprocess.Popen(CMD, cwd=str(PROJECT_ROOT), stdout=stdout_f, stderr=stderr_f, env=env)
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