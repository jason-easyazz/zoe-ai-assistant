"""Test helper (not a test file): ONE real writer process for tests/test_record_lock.py. It calls
runner._private_write on a file, optionally pausing at a named runner._window (file gates in DIR: `<name>-ready`
written when it reaches the window, then it waits for `<name>-go`), optionally failing its write after half the bytes
(so it rolls back), optionally without the lock (the negative control). Prints one line: `ok` or the exception type.

usage: lockwriter.py DIR PATH TEXT_FILE [--append] [--gate NAME] [--fail-write] [--no-lock] [--timeout S]"""
import contextlib
import os
import sys
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runner  # noqa: E402


def gate(d: Path, name: str) -> None:
    (d / f"{name}-ready").write_text("")
    deadline = time.monotonic() + 60
    while not (d / f"{name}-go").exists():
        if time.monotonic() > deadline:
            raise SystemExit("gate never opened")
        time.sleep(0.005)


def main(argv: list[str]) -> int:
    d, path, text = Path(argv[0]), Path(argv[1]), Path(argv[2]).read_text()
    opts = argv[3:]
    if "--gate" in opts:
        want, fired = opts[opts.index("--gate") + 1], []

        def window(name):
            if name == want and not fired:
                fired.append(1)
                gate(d, want)
        runner._window = window
    if "--timeout" in opts:
        runner.LOCK_TIMEOUT_S = float(opts[opts.index("--timeout") + 1])
    if "--no-lock" in opts:
        runner._file_lock = lambda p: contextlib.nullcontext()
    if "--fail-write" in opts:
        real = os

        def write(fd, data):
            real.write(fd, data[: len(data) // 2])
            raise OSError("disk full")
        ns = types.SimpleNamespace(**{k: getattr(real, k) for k in dir(real) if not k.startswith("__")})
        ns.write = write
        runner.os = ns
    try:
        runner._private_write(path, text, append="--append" in opts)
    except OSError as exc:
        print(type(exc).__name__, flush=True)
        return 1
    print("ok", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
