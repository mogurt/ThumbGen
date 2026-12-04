"""Serve local ThumbGen previews over MCP stdio using the standard library."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import traceback
from typing import Any, BinaryIO

from . import ThumbGenError, __version__, batch, convert, inspect

JsonObject = dict[str, Any]
SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
MAX_FRAME_BYTES = 1024 * 1024
MAX_JSONRPC_BATCH_SIZE = 16
MAX_REJECTION_CHUNK_BYTES = 16 * 1024
MAX_INLINE_IMAGE_BYTES = 8 * 1024 * 1024
NATIVE_CLEANUP_GRACE_SECONDS = 5
MIME_TYPES = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp"}


def _field(kind: str, description: str, **schema: Any) -> JsonObject:
    return {"type": kind, "description": description, **schema}


def _choice(description: str, *choices: str, **schema: Any) -> JsonObject:
    return _field("string", description, enum=list(choices), **schema)


PATH = _field("string", "Path to a local source image.", minLength=1)
PREVIEW_OPTIONS = {
    "background": _choice("Alpha compositing background.", "black", "white", "transparent"),
    "channels": _field("string", "Channel selection passed to ThumbGen."),
    "part": _field(
        "integer", "Zero-based image part index. Use either part or part_name.", minimum=0, maximum=2147483647,
    ),
    "part_name": _field("string", "Image part name. Use either part or part_name.", minLength=1),
    "visualize": _choice(
        "How to visualize the selected channels.", "auto", "colour", "depth", "normal",
        "vector", "id", "id_rgb", "cryptomatte", default="auto",
    ),
    "data_range": _field(
        "array", "Increasing [min, max] for depth, normal, vector or id_rgb.",
        items={"type": "number"}, minItems=2, maxItems=2,
    ),
    "deep_mode": _choice("Deep image handling.", "reject", "flatten"),
    "ocio_config": _field("string", "Local OpenColorIO configuration path or ocio:// URI."),
    "input_space": _field("string", "Override the source color space.", minLength=1),
    "display": _field("string", "OCIO display. Provide view as well."),
    "view": _field("string", "OCIO view. Provide display as well."),
    "max_decode_mib": _field(
        "integer", "Decoded source buffer limit in MiB.", minimum=1, maximum=2048, default=512,
    ),
}
QUALITY = _field("integer", "Output encoder quality.", minimum=1, maximum=100)


def _preview_fields(size: int, max_size: int, format: str, preset: str, **fields: Any) -> JsonObject:
    return {
        **PREVIEW_OPTIONS,
        "size": _field("integer", "Longest preview edge in pixels.", minimum=64, maximum=max_size, default=size),
        "format": _choice("Output image encoding.", *MIME_TYPES, default=format),
        "preset": _choice("Rendering preset.", "fast", "balanced", "quality", default=preset),
        **fields,
    }


def _timeout(default: int, maximum: int = 60) -> JsonObject:
    return _field("number", "Native process timeout in seconds.", minimum=1, maximum=maximum, default=default)


def _tool(name: str, description: str, required: str, properties: JsonObject, **rules: Any) -> JsonObject:
    writes = "output_path" in properties
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object", "required": [required],
            "properties": properties, "additionalProperties": False, **rules,
        },
        "annotations": {
            "readOnlyHint": not writes, "destructiveHint": writes,
            "idempotentHint": not writes, "openWorldHint": False,
        },
    }


PREVIEW_RULES = {
    "not": {"required": ["part", "part_name"]},
    "dependentRequired": {"display": ["view"], "view": ["display"]},
}
TOOLS = {
    tool["name"]: tool for tool in (
        _tool(
            "inspect_image", "Inspect local image dimensions, layers, channels and metadata.",
            "path", {"path": PATH, "timeout_seconds": _timeout(15)},
        ),
        _tool(
            "render_preview",
            "Render one local image preview. Supplying output_path can write to disk.",
            "path",
            _preview_fields(
                768, 1024, "png", "balanced", path=PATH, quality=QUALITY, timeout_seconds=_timeout(30),
                output_path=_field("string", "Save to this path with an extension matching format.", minLength=1),
                existing=_choice(
                    "Existing file policy for output_path. Defaults to error.",
                    "error", "skip", "replace", default="error",
                ),
            ),
            **{**PREVIEW_RULES, "dependentRequired": {
                **PREVIEW_RULES["dependentRequired"], "existing": ["output_path"],
            }},
        ),
        _tool(
            "render_batch_previews", "Render temporary previews and return a status for each input.",
            "inputs",
            _preview_fields(
                384, 512, "jpeg", "fast", quality={**QUALITY, "default": 85}, timeout_seconds=_timeout(60, 120),
                inputs=_field("array", "Local source paths in report order.", items=PATH, minItems=1, maxItems=16),
                workers=_field("integer", "Worker and thread budget.", minimum=1, maximum=4, default=2),
                include_images=_field("boolean", "Include an image and label for each success.", default=True),
            ),
            **PREVIEW_RULES,
        ),
    )
}


class InvalidParams(ValueError):
    """A malformed MCP method or tool argument."""


def _finite(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _validate(value: Any, schema: JsonObject, name: str) -> None:
    kind = schema["type"]
    if kind == "string":
        valid = isinstance(value, str) and "\0" not in value and len(value) >= schema.get("minLength", 0)
        if valid:
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                valid = False
    elif kind == "array":
        valid = isinstance(value, list) and schema["minItems"] <= len(value) <= schema["maxItems"]
        if valid:
            for index, item in enumerate(value):
                _validate(item, schema["items"], f"{name}[{index}]")
    elif kind == "boolean":
        valid = type(value) is bool
    else:
        valid = (type(value) is int if kind == "integer" else _finite(value))
        valid = valid and schema.get("minimum", -math.inf) <= value <= schema.get("maximum", math.inf)
    if not valid or ("enum" in schema and value not in schema["enum"]):
        raise InvalidParams(f"Invalid value for {name}")


def _tool_arguments(schema: JsonObject, arguments: JsonObject) -> JsonObject:
    fields = schema["properties"]
    for key, value in arguments.items():
        if key not in fields:
            raise InvalidParams(f"Unknown argument: {key}")
        _validate(value, fields[key], key)
    for key in schema["required"]:
        if key not in arguments:
            raise InvalidParams(f"Missing required argument: {key}")
    if "part" in arguments and "part_name" in arguments:
        raise InvalidParams("part and part_name are mutually exclusive")
    for key, dependencies in schema.get("dependentRequired", {}).items():
        for dependency in dependencies:
            if key in arguments and dependency not in arguments:
                raise InvalidParams(f"{key} requires {dependency}")
    if "data_range" in arguments:
        low, high = map(float, arguments["data_range"])
        if high <= low or not math.isfinite(high - low):
            raise InvalidParams("data_range must be strictly increasing with a finite span")
    return {**{key: field["default"] for key, field in fields.items() if "default" in field}, **arguments}


def _text(value: JsonObject) -> JsonObject:
    return {"type": "text", "text": json.dumps(value, indent=2, ensure_ascii=False)}


def _image(data: bytes, format: str) -> JsonObject:
    return {"type": "image", "mimeType": MIME_TYPES[format], "data": base64.b64encode(data).decode("ascii")}


@dataclass
class _InlineBudget:
    remaining: int

    def image(self, data: bytes, format: str) -> JsonObject:
        content = _image(data, format)
        self.remaining -= len(data)
        return content


def _same_image(left: os.stat_result, right: os.stat_result) -> bool:
    return (os.path.samestat(left, right) and left.st_size == right.st_size
            and left.st_mtime_ns == right.st_mtime_ns and left.st_ctime_ns == right.st_ctime_ns)


def _read_inline_image(path: Path, remaining_bytes: int) -> tuple[int, bytes | None]:
    planned = path.lstat()
    if not stat.S_ISREG(planned.st_mode):
        raise ThumbGenError("invalid_output", "Preview output must be a regular file", None)
    with path.open("rb", buffering=0) as image:
        before = os.fstat(image.fileno())
        if not _same_image(planned, before):
            raise ThumbGenError("output_changed", "Preview output changed before it could be read", None)
        if before.st_size > remaining_bytes:
            return before.st_size, None
        data = image.read(before.st_size)
        after = os.fstat(image.fileno())
        if before.st_size != len(data) or not _same_image(before, after):
            raise ThumbGenError("output_changed", "Preview output changed while being read", None)
        return len(data), data


def _tool_error(code: str, message: str) -> JsonObject:
    return {"content": [_text({"error": {"code": code, "message": message}})], "isError": True}


def _inspect_image(options: JsonObject, _budget: _InlineBudget) -> JsonObject:
    metadata = inspect(options["path"], timeout=options["timeout_seconds"])
    return {"content": [_text(metadata)]}


def _render_to(path: Path, options: JsonObject) -> JsonObject:
    source = options["path"]
    format = options["format"]
    timeout = options["timeout_seconds"]
    native_timeout_ms = str(int(timeout * 1000))
    specific = {
        key: options[key] for key in (
            "quality", "background", "channels", "part", "part_name", "visualize", "deep_mode",
            "ocio_config", "input_space", "display", "view", "preset",
        ) if key in options
    }
    result = convert(
        source, output=path, sizes=[options["size"]], format=format, threads=2,
        timeout=timeout + NATIVE_CLEANUP_GRACE_SECONDS, existing="error",
        data_range=tuple(options["data_range"]) if "data_range" in options else None,
        extra_args=[
            "--max-decode-mib", str(options["max_decode_mib"]),
            "--startup-timeout-ms", native_timeout_ms, "--task-timeout-ms", native_timeout_ms,
        ],
        **specific,
    )
    output = result["outputs"][0]
    return {
        "source_path": source, "format": format, "status": output["status"],
        "warnings": list(result.get("warnings", [])),
        "selected": result.get("selection", {}).get("chosen"),
        "width": output["width"], "height": output["height"],
    }


def _preview_bytes(path: Path, summary: JsonObject, budget: _InlineBudget) -> bytes | None:
    summary["byte_size"], data = _read_inline_image(path, budget.remaining)
    if data is None:
        summary["warnings"].append(
            f"Inline image omitted because the file exceeds the remaining inline budget of {budget.remaining} bytes"
        )
    return data


def _preview_result(summary: JsonObject, data: bytes | None, budget: _InlineBudget) -> JsonObject:
    content = [_text(summary)]
    if data is not None:
        content.append(budget.image(data, summary["format"]))
    return {"content": content}


def _matches_format(data: bytes, format: str) -> bool:
    if format == "png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if format == "jpeg":
        return data.startswith(b"\xff\xd8\xff")
    return data.startswith(b"RIFF") and data[8:12] == b"WEBP"


def _existing_output(path: Path, source: Path) -> bool:
    try:
        target = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(target.st_mode):
        raise ThumbGenError("output_symlink", "Output must not be a symbolic link", None)
    if not stat.S_ISREG(target.st_mode):
        raise ThumbGenError("output_not_regular", "Existing output must be a regular file", None)
    try:
        source_info = source.stat()
    except FileNotFoundError:
        return True
    if os.path.samestat(target, source_info):
        raise ThumbGenError("output_aliases_input", "Output aliases the input file", None)
    return True


def _skipped_preview(path: Path, options: JsonObject, budget: _InlineBudget, deadline: float) -> JsonObject:
    format = options["format"]
    summary = {
        "source_path": options["path"], "format": format, "output_path": str(path),
        "status": "skipped", "reason": "output_exists", "warnings": [], "selected": None,
    }
    try:
        data = _preview_bytes(path, summary, budget)
    except FileNotFoundError:
        summary["warnings"].append("The existing output disappeared before it could be read")
        data = None
    if data is None:
        return _preview_result(summary, data, budget)
    if not _matches_format(data, format):
        return _tool_error("format_mismatch", f"The existing output is not a {format} image")
    with tempfile.TemporaryDirectory(prefix="thumbgen-existing-preview-") as temp:
        snapshot = Path(temp) / f"preview{path.suffix}"
        snapshot.write_bytes(data)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired("thumbgen", options["timeout_seconds"])
        part = inspect(snapshot, timeout=remaining)["parts"][0]
    width, height = part["width"], part["height"]
    summary.update(width=width, height=height)
    if max(width, height) > options["size"]:
        summary["warnings"].append(
            f"Inline image omitted because the existing image exceeds the {options['size']} px edge limit"
        )
        data = None
    return _preview_result(summary, data, budget)


def _publish_new_file(staged: Path, destination: Path) -> None:
    try:
        os.link(staged, destination)
    except OSError as error:
        if os.name != "nt" or getattr(error, "winerror", None) not in (1, 50):
            raise
        # Windows rename also fails atomically if the destination exists.
        os.rename(staged, destination)


def _render_preview(options: JsonObject, budget: _InlineBudget) -> JsonObject:
    format = options["format"]
    if "output_path" not in options:
        with tempfile.TemporaryDirectory(prefix="thumbgen-preview-") as temp:
            stage = Path(temp) / f"preview.{format}"
            summary = _render_to(stage, options)
            return _preview_result(summary, _preview_bytes(stage, summary, budget), budget)

    destination = Path(options["output_path"]).absolute()
    source = Path(options["path"])
    policy = options["existing"]
    deadline = time.monotonic() + options["timeout_seconds"] + NATIVE_CLEANUP_GRACE_SECONDS
    extension = destination.suffix.lower().removeprefix(".")
    if ("jpeg" if extension == "jpg" else extension) != format:
        raise ThumbGenError("invalid_request", "Format disagrees with output extension", None)
    if destination.resolve() == source.resolve():
        raise ThumbGenError("output_aliases_input", "Output aliases the input file", None)
    if _existing_output(destination, source):
        if policy == "error":
            return _tool_error("output_exists", "Output already exists")
        if policy == "skip":
            return _skipped_preview(destination, options, budget, deadline)
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Keep the native controller and any scratch files inside our staging directory
    # so Python owns cleanup even when the controller is killed.
    with tempfile.TemporaryDirectory(prefix=".thumbgen-mcp-", dir=destination.parent) as temp:
        stage = Path(temp) / f"preview.{format}"
        summary = _render_to(stage, options)
        data = _preview_bytes(stage, summary, budget)
        if policy == "replace":
            _existing_output(destination, source)
            os.replace(stage, destination)
        else:
            try:
                _publish_new_file(stage, destination)
            except FileExistsError:
                if policy == "error":
                    return _tool_error("output_exists", "Output appeared before commit")
                _existing_output(destination, source)
                return _skipped_preview(destination, options, budget, deadline)
        summary["output_path"] = str(destination)
        return _preview_result(summary, data, budget)


def _batch_memory_budget(max_decode_mib: int, workers: int, input_count: int) -> int:
    # Match execution_configuration in src/isolated.cpp. The requested worker
    # count also sets the total thread budget.
    active_workers = min(workers, input_count)
    fixed_reserve = 128 + active_workers * (128 + 8 * (workers // active_workers))
    return min(fixed_reserve + 2 * max_decode_mib, 4096)


def _render_batch_previews(options: JsonObject, budget: _InlineBudget) -> JsonObject:
    inputs = options["inputs"]
    format = options["format"]
    workers = options["workers"]
    timeout = options["timeout_seconds"]
    defaults = {key: options[key] for key in (*PREVIEW_OPTIONS, "preset", "format", "quality", "size") if key in options}
    defaults["visualization"] = defaults.pop("visualize")
    with tempfile.TemporaryDirectory(prefix="thumbgen-batch-preview-") as temp:
        outputs = {str(index): Path(temp) / f"{index}.{format}" for index in range(len(inputs))}
        manifest = {
            "schema_version": 1, "defaults": defaults, "jobs": [
                {"id": str(index), "input": source, "outputs": [{"path": str(outputs[str(index)])}]}
                for index, source in enumerate(inputs)
            ],
        }
        errors = []

        def collect_error(event: JsonObject) -> None:
            if event.get("type") == "error":
                errors.append(event["error"])

        result = batch(
            manifest, jobs=workers, threads=workers,
            memory_limit_mb=_batch_memory_budget(options["max_decode_mib"], workers, len(inputs)),
            task_timeout_ms=int(timeout * 1000), timeout=timeout, check=False, on_event=collect_error,
        )
        counts = result["summary"]
        if not counts:
            error = errors[0] if errors else {
                "code": "command_failed", "message": f"ThumbGen exited with status {result['returncode']}",
            }
            return _tool_error(error["code"], error["message"])
        by_id = {row["id"]: row for row in result["results"]}
        items = []
        images = []
        for job in manifest["jobs"]:
            job_id = job["id"]
            row = by_id.get(job_id, {})
            output, = row.get("outputs") or [{}]
            item = {"source_path": job["input"], "status": row.get("status", "not_attempted"),
                    "warnings": list(row.get("warnings", []))}
            error = row.get("error") or output.get("error")
            if error:
                item["error"] = error
            items.append(item)
            if options["include_images"] and output.get("status") == "success":
                _, data = _read_inline_image(outputs[job_id], budget.remaining)
                if data is None:
                    item["warnings"].append(
                        f"Inline image omitted because it exceeds the remaining batch budget of {budget.remaining} bytes"
                    )
                    continue
                images.extend([
                    {"type": "text", "text": f"{int(job_id) + 1}. {Path(job['input']).name}"},
                    budget.image(data, format),
                ])
        summary = {key: counts.get(key, 0) for key in ("total", "success", "partial", "failed", "skipped", "cancelled")}
        return {"content": [_text({"summary": summary, "items": items}), *images], "isError": summary["success"] == 0}


HANDLERS = {
    "inspect_image": _inspect_image,
    "render_preview": _render_preview,
    "render_batch_previews": _render_batch_previews,
}


def _call_tool(params: JsonObject, budget: _InlineBudget) -> JsonObject:
    if params.keys() - {"name", "arguments", "_meta"}:
        raise InvalidParams("Unexpected tools/call parameter")
    if "_meta" in params and not isinstance(params["_meta"], dict):
        raise InvalidParams("_meta must be an object")
    name = params.get("name")
    if not isinstance(name, str) or name not in TOOLS:
        raise InvalidParams("Expected a known tool name")
    arguments = params.get("arguments", {})
    if not isinstance(arguments, dict):
        raise InvalidParams("Tool arguments must be an object")
    options = _tool_arguments(TOOLS[name]["inputSchema"], arguments)
    try:
        return HANDLERS[name](options, budget)
    except ThumbGenError as error:
        return _tool_error(error.code, error.message)
    except subprocess.TimeoutExpired:
        return _tool_error("timeout", f"ThumbGen exceeded the {options['timeout_seconds']} second timeout")
    except FileNotFoundError as error:
        return _tool_error("file_not_found", str(error))
    except OSError as error:
        return _tool_error("io_error", str(error))


def _rpc_error(request_id: Any, code: int, message: str) -> JsonObject:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _reject_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


@dataclass
class _Session:
    protocol_version: str | None = None

    def initialize(self, params: JsonObject) -> JsonObject:
        version = params.get("protocolVersion")
        capabilities = params.get("capabilities")
        client = params.get("clientInfo")
        if not isinstance(version, str) or not version:
            raise InvalidParams("protocolVersion must be a non-empty string")
        if not isinstance(capabilities, dict):
            raise InvalidParams("capabilities must be an object")
        if not isinstance(client, dict) or not isinstance(client.get("name"), str) or not client["name"]:
            raise InvalidParams("clientInfo must be an object with a non-empty name")
        if not isinstance(client.get("version"), str):
            raise InvalidParams("clientInfo.version must be a string")
        self.protocol_version = (
            version if version in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
        )
        return {
            "protocolVersion": self.protocol_version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "thumbgen-mcp", "version": __version__},
        }


@dataclass
class _RejectedBatch:
    entries: list[Any]


def _response(line: bytes, session: _Session | None = None) -> JsonObject | list[JsonObject] | _RejectedBatch | None:
    try:
        payload = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return _rpc_error(None, -32700, "Parse error")
    if session is None:
        session = _Session()
    budget = _InlineBudget(MAX_INLINE_IMAGE_BYTES)
    if isinstance(payload, list):
        if not payload:
            return _rpc_error(None, -32600, "Invalid Request")
        if len(payload) > MAX_JSONRPC_BATCH_SIZE:
            return _RejectedBatch(payload)
        replies = []
        for request in payload:
            reply = _dispatch(request, session, budget, in_batch=True)
            if reply is not None:
                replies.append(reply)
        return replies or None
    return _dispatch(payload, session, budget)


def _dispatch(
    request: Any, session: _Session, budget: _InlineBudget, *, in_batch: bool = False,
) -> JsonObject | None:
    if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str)):
        return _rpc_error(None, -32600, "Invalid Request")
    method = request["method"]
    params = request.get("params", {})
    if "id" not in request:
        if not isinstance(params, (dict, list)):
            return _rpc_error(None, -32600, "Invalid Notification")
        return None
    request_id = request["id"]
    if type(request_id) not in (int, str):
        return _rpc_error(None, -32600, "Invalid Request ID")
    try:
        if method not in ("initialize", "ping", "tools/list", "tools/call"):
            return _rpc_error(request_id, -32601, "Method not found")
        if not isinstance(params, dict):
            raise InvalidParams("Request params must be an object")
        if method == "initialize":
            if in_batch:
                return _rpc_error(request_id, -32600, "Initialize must be sent outside a batch")
            result = session.initialize(params)
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": list(TOOLS.values())}
        else:
            result = _call_tool(params, budget)
    except InvalidParams as error:
        return _rpc_error(request_id, -32602, str(error))
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return _rpc_error(request_id, -32603, "Internal error")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _write_rejected_batch(stdout: BinaryIO, batch: _RejectedBatch) -> None:
    message = f"Request batch exceeds {MAX_JSONRPC_BATCH_SIZE} entries"
    error = json.dumps({"code": -32600, "message": message}, separators=(",", ":")).encode("ascii")
    prefix = b'{"jsonrpc":"2.0","id":'
    suffix = b',"error":' + error + b"}"
    uncorrelated = prefix + b"null" + suffix
    buffer = bytearray()
    # An ASCII JSON escape can use 12 bytes for a single Unicode code point.
    id_slice = MAX_REJECTION_CHUNK_BYTES // 12

    def append(chunk: bytes) -> None:
        if len(buffer) + len(chunk) > MAX_REJECTION_CHUNK_BYTES:
            stdout.write(buffer)
            stdout.flush()
            buffer.clear()
        buffer.extend(chunk)

    started = False
    for item in batch.entries:
        if (isinstance(item, dict) and "id" not in item and item.get("jsonrpc") == "2.0"
                and isinstance(item.get("method"), str) and isinstance(item.get("params", {}), (dict, list))):
            continue
        append(b"," if started else b"[")
        started = True
        request_id = item.get("id") if isinstance(item, dict) else None
        if isinstance(request_id, str):
            append(prefix + b'"')
            for offset in range(0, len(request_id), id_slice):
                fragment = json.dumps(request_id[offset:offset + id_slice], ensure_ascii=True)
                append(fragment[1:-1].encode("ascii"))
            append(b'"' + suffix)
        elif type(request_id) is int:
            append(prefix)
            digits = str(request_id)
            for offset in range(0, len(digits), id_slice):
                append(digits[offset:offset + id_slice].encode("ascii"))
            append(suffix)
        else:
            append(uncorrelated)
    if started:
        append(b"]\n")
        stdout.write(buffer)
        stdout.flush()


def _serve(stdin: BinaryIO, stdout: BinaryIO) -> None:
    session = _Session()
    while True:
        line = stdin.readline(MAX_FRAME_BYTES + 1)
        if not line:
            return
        if len(line) > MAX_FRAME_BYTES and not line.endswith(b"\n"):
            # Discard the rest of this frame without buffering it.
            chunk = stdin.readline(64 * 1024)
            while chunk and not chunk.endswith(b"\n"):
                chunk = stdin.readline(64 * 1024)
            response = _rpc_error(None, -32600, "Request frame exceeds maximum size")
        else:
            response = _response(line, session)
        if isinstance(response, _RejectedBatch):
            _write_rejected_batch(stdout, response)
        elif response is not None:
            stdout.write((json.dumps(response, separators=(",", ":")) + "\n").encode("utf-8"))
            stdout.flush()


def main() -> int:
    _serve(sys.stdin.buffer, sys.stdout.buffer)
    return 0
