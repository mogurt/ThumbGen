"""Run ThumbGen and read its JSON protocol using only the standard library."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from typing import Any, Callable, Iterator, Optional, Sequence, TextIO, Union

PathLike = Union[str, os.PathLike[str]]
JsonObject = dict[str, Any]


class ThumbGenError(RuntimeError):
    """A native command failure or an invalid response from ThumbGen."""

    def __init__(self, code: str, message: str, returncode: Optional[int]) -> None:
        self.code = code
        self.message = message
        self.returncode = returncode
        super().__init__(f"{code}: {message}")


def binary_path() -> Path:
    """Return the bundled executable, or the executable in THUMBGEN_BINARY."""
    override = os.environ.get("THUMBGEN_BINARY")
    if override:
        path = Path(override).expanduser().absolute()
    else:
        name = "thumbgen.exe" if os.name == "nt" else "thumbgen"
        path = Path(__file__).resolve().parent / "_runtime" / "ThumbGen" / "bin" / name
    if not path.is_file():
        raise FileNotFoundError(
            f"ThumbGen executable missing at {path}. Install a platform wheel "
            "or set THUMBGEN_BINARY to an existing ThumbGen executable."
        )
    return path


def run(
    args: Sequence[PathLike], *, timeout: Optional[float] = None, check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run arbitrary CLI arguments and capture UTF-8 stdout and stderr."""
    return subprocess.run(
        [str(binary_path()), *map(os.fspath, args)],
        capture_output=True, encoding="utf-8", errors="replace", timeout=timeout, check=check,
    )


def _failure(rows: Sequence[JsonObject], returncode: int, stderr: str) -> ThumbGenError:
    for row in rows:
        error = row.get("error")
        if isinstance(error, dict):
            return ThumbGenError(error["code"], error["message"], returncode)
        for output in row.get("outputs", []):
            error = output.get("error")
            if isinstance(error, dict):
                return ThumbGenError(error["code"], error["message"], returncode)
    return ThumbGenError(
        "command_failed", stderr.strip() or f"ThumbGen exited with status {returncode}", returncode,
    )


def _row(line: str) -> JsonObject:
    value = json.loads(line)
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def _json_command(
    args: Sequence[PathLike], timeout: Optional[float] = None, *,
    result_row: bool = False, check: bool = True,
) -> JsonObject:
    process = run([*args, "--json"], timeout=timeout, check=False)
    rows = []
    try:
        for line in process.stdout.split("\n"):
            if line.strip():
                rows.append(_row(line))
    except ValueError as error:
        if not process.returncode:
            raise ThumbGenError("invalid_response", str(error), 0) from error
    if check and process.returncode:
        raise _failure(rows, process.returncode, process.stderr)
    for row in rows:
        if not result_row or row.get("type") in {"result", "error"}:
            return row
    if process.returncode:
        error = _failure(rows, process.returncode, process.stderr)
        return {"type": "error", "error": {"code": error.code, "message": error.message}}
    raise ThumbGenError("invalid_response", "ThumbGen did not return a JSON result", 0)


def version() -> JsonObject:
    return _json_command(["--version"])


def capabilities() -> JsonObject:
    return _json_command(["capabilities"])


def inspect(
    input_path: PathLike, *, extra_args: Sequence[PathLike] = (), timeout: Optional[float] = None,
) -> JsonObject:
    return _json_command(["inspect", os.path.abspath(input_path), *extra_args], timeout)


def convert(
    input_path: PathLike, *,
    output: Optional[PathLike] = None,
    output_dir: Optional[PathLike] = None,
    sizes: Sequence[Union[int, str, tuple[int, int]]] = (),
    format: Optional[str] = None,
    quality: Optional[int] = None,
    background: Optional[str] = None,
    existing: Optional[str] = None,
    channels: Optional[str] = None,
    part: Optional[int] = None,
    part_name: Optional[str] = None,
    visualize: Optional[str] = None,
    data_range: Optional[Union[str, tuple[float, float]]] = None,
    deep_mode: Optional[str] = None,
    ocio_config: Optional[PathLike] = None,
    input_space: Optional[str] = None,
    display: Optional[str] = None,
    view: Optional[str] = None,
    preset: Optional[str] = None,
    threads: Optional[int] = None,
    extra_args: Sequence[PathLike] = (),
    timeout: Optional[float] = None,
    check: bool = True,
) -> JsonObject:
    args = ["convert", os.path.abspath(input_path)]
    if isinstance(data_range, tuple):
        data_range = ",".join(map(str, data_range))
    options = {
        "output": output, "output-dir": output_dir, "format": format,
        "quality": quality, "background": background, "existing": existing,
        "channels": channels, "part": part, "part-name": part_name, "visualize": visualize,
        "data-range": data_range, "deep-mode": deep_mode, "ocio-config": ocio_config,
        "input-space": input_space, "display": display, "view": view,
        "preset": preset, "threads": threads,
    }
    for option, value in options.items():
        if value is not None:
            args.extend((f"--{option}", str(value)))
    for size in sizes:
        args.extend(("--size", "x".join(map(str, size)) if isinstance(size, tuple) else str(size)))
    return _json_command([*args, *extra_args], timeout, result_row=True, check=check)


def _absolutize(record: Any, key: str, directory: Path) -> None:
    if not isinstance(record, dict):
        return
    value = record.get(key)
    if isinstance(value, str) and value and not (key == "ocio_config" and value.startswith("ocio://")):
        record[key] = os.path.abspath(directory / value)


@contextmanager
def _manifest_path(
    manifest: Union[PathLike, JsonObject], execution: dict[str, int],
) -> Iterator[Path]:
    if isinstance(manifest, dict):
        document = copy.deepcopy(manifest)
        directory = Path.cwd()
    else:
        path = Path(manifest).absolute()
        if not execution:
            yield path
            return
        document = json.loads(path.read_text(encoding="utf-8"))
        directory = path.parent
    # The native CLI resolves paths relative to the manifest. Preserve that
    # base while writing the temporary copy in a writable directory.
    if isinstance(document, dict):
        if execution:
            settings = document.setdefault("execution", {})
            if isinstance(settings, dict):
                settings.update(execution)
        _absolutize(document.get("defaults"), "ocio_config", directory)
        for job in _objects(document.get("jobs")):
            _absolutize(job, "input", directory)
            _absolutize(job.get("options"), "ocio_config", directory)
            for output in _objects(job.get("outputs")):
                _absolutize(output, "path", directory)
    with tempfile.TemporaryDirectory(prefix="thumbgen-") as temp:
        path = Path(temp) / "manifest.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        yield path


def _objects(value: Any) -> Iterator[JsonObject]:
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))


def _stream(
    args: list[str], on_event: Optional[Callable[[JsonObject], None]], timeout: Optional[float],
) -> tuple[list[JsonObject], int, str]:
    events: Queue[Optional[str]] = Queue()
    rows = []

    def read_stdout(stdout: TextIO) -> None:
        try:
            for line in stdout:
                events.put(line)
        finally:
            events.put(None)

    deadline = None if timeout is None else time.monotonic() + timeout

    def remaining() -> Optional[float]:
        if deadline is None:
            return None
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise subprocess.TimeoutExpired(args, timeout)
        return seconds

    with tempfile.TemporaryFile() as stderr, subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=stderr, encoding="utf-8", errors="replace",
    ) as process:
        assert process.stdout is not None
        reader = Thread(target=read_stdout, args=(process.stdout,))
        reader.start()
        try:
            while True:
                try:
                    line = events.get(timeout=remaining())
                except Empty:
                    raise subprocess.TimeoutExpired(args, timeout) from None
                if line is None:
                    break
                if line.strip():
                    try:
                        row = _row(line)
                    except ValueError as error:
                        raise ThumbGenError("invalid_response", str(error), process.poll()) from error
                    rows.append(row)
                    if on_event is not None:
                        on_event(row)
            returncode = process.wait(timeout=remaining())
        finally:
            if process.poll() is None:
                process.kill()
            reader.join()
        stderr.seek(0)
        return rows, returncode, stderr.read().decode("utf-8", "replace")


def batch(
    manifest: Union[PathLike, JsonObject], *,
    jobs: Optional[int] = None,
    threads: Optional[int] = None,
    memory_limit_mb: Optional[int] = None,
    task_timeout_ms: Optional[int] = None,
    on_event: Optional[Callable[[JsonObject], None]] = None,
    extra_args: Sequence[PathLike] = (),
    timeout: Optional[float] = None,
    check: bool = True,
) -> JsonObject:
    """Run a batch, forwarding each JSONL event in completion order."""
    options = {
        "workers": jobs, "thread_budget": threads, "memory_budget_mib": memory_limit_mb,
        "task_timeout_ms": task_timeout_ms,
    }
    execution = {key: value for key, value in options.items() if value is not None}
    with _manifest_path(manifest, execution) as path:
        args = [str(binary_path()), "batch", "--manifest", str(path), *map(os.fspath, extra_args), "--json"]
        rows, returncode, stderr = _stream(args, on_event, timeout)
    if check and returncode:
        raise _failure(rows, returncode, stderr)
    summary = next((row for row in rows if row.get("type") == "summary"), {})
    if not returncode and not summary:
        raise ThumbGenError("invalid_response", "ThumbGen did not return a batch summary", 0)
    return {
        "results": [row for row in rows if row.get("type") == "result"],
        "summary": summary,
        "returncode": returncode,
    }
