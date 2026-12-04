"""Console entry point for the native ThumbGen command."""

import os
import signal
import subprocess
import sys

from ._api import binary_path


def main() -> int:
    try:
        exe = binary_path()
        args = [str(exe), *sys.argv[1:]]
        if os.name != "nt":
            os.execv(str(exe), args)
        # Windows delivers console control events to both processes. Let the
        # native handler finish cancellation and return its own exit status.
        previous = {}
        try:
            for event in (signal.SIGINT, signal.SIGBREAK):
                previous[event] = signal.signal(event, lambda *_: None)
            return subprocess.call(args)
        finally:
            for event, handler in previous.items():
                signal.signal(event, handler)
    except OSError as error:
        print(f"thumbgen: {error}", file=sys.stderr)
        return 1
