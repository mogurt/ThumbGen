import base64
import io
import json
import os
from pathlib import Path
from queue import Queue
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import Mock, patch
import zipfile


SOURCE = Path(__file__).resolve().parents[2] / "python" / "src"
WORKFLOWS = SOURCE.parents[1] / ".github" / "workflows"
sys.path.insert(0, str(SOURCE))

from thumbgen_cli import ThumbGenError, __version__, _mcp
if __package__:
    from .smoke_pypi_wheel import write_png
else:
    from smoke_pypi_wheel import write_png


def request(method, request_id=1, **params):
    return json.dumps({"jsonrpc": "2.0", "method": method, "id": request_id, "params": params}).encode("utf-8")


def initialize(version="2025-03-26"):
    return request("initialize", protocolVersion=version, capabilities={},
                   clientInfo={"name": "test-client", "version": "1.0.0"})


def call(name, **arguments):
    return _mcp._response(request("tools/call", name=name, arguments=arguments))


def first_text(result):
    return json.loads(result["content"][0]["text"])


class ProtocolTests(unittest.TestCase):
    def test_parse_errors(self):
        for line in (b"{bad", b"", b'{"id":NaN}', b"\xff"):
            with self.subTest(line=line):
                self.assertEqual(_mcp._response(line), {
                    "jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"},
                })

    def test_invalid_envelopes(self):
        for envelope in (
            [], None, 9, {}, {"jsonrpc": "2.0", "method": []}, {"method": "ping", "id": 1},
            {"jsonrpc": "1.0", "method": "ping", "id": 2},
            {"jsonrpc": "2.0", "method": "ping", "id": True},
            {"jsonrpc": "2.0", "method": "ping", "id": None},
        ):
            with self.subTest(envelope=envelope):
                reply = _mcp._response(json.dumps(envelope).encode())
                self.assertEqual(reply["error"]["code"], -32600)
                self.assertIsNone(reply["id"])

    def test_notifications_and_unknown_method(self):
        for method in ("notifications/initialized", "unknown", "tools/call"):
            raw = json.dumps({"jsonrpc": "2.0", "method": method}).encode()
            self.assertIsNone(_mcp._response(raw))
        self.assertEqual(_mcp._response(request("unknown"))["error"]["code"], -32601)

    def test_initialize_and_ping(self):
        session = _mcp._Session()
        for offered, agreed in (
            ("2025-03-26", "2025-03-26"), ("2024-11-05", "2024-11-05"),
            ("2020-01-01", "2025-03-26"), ("2025-11-25", "2025-03-26"), ("unknown", "2025-03-26"),
        ):
            with self.subTest(offered=offered):
                self.assertEqual(_mcp._response(initialize(offered), session)["result"], {
                    "protocolVersion": agreed, "capabilities": {"tools": {}},
                    "serverInfo": {"name": "thumbgen-mcp", "version": __version__},
                })
                self.assertEqual(session.protocol_version, agreed)
        self.assertEqual(_mcp._response(request("ping", "client-1")),
                         {"jsonrpc": "2.0", "id": "client-1", "result": {}})

    def test_initialize_requires_valid_params_and_keeps_negotiated_version(self):
        session = _mcp._Session()
        _mcp._response(initialize("2024-11-05"), session)
        valid_params = json.loads(initialize())["params"]
        for params in (
            None, [], {},
            {key: value for key, value in valid_params.items() if key != "protocolVersion"},
            {key: value for key, value in valid_params.items() if key != "capabilities"},
            {key: value for key, value in valid_params.items() if key != "clientInfo"},
            {**valid_params, "protocolVersion": ""},
            {**valid_params, "protocolVersion": 1},
            {**valid_params, "capabilities": []},
            {**valid_params, "clientInfo": []},
            {**valid_params, "clientInfo": {}},
            {**valid_params, "clientInfo": {"name": "", "version": "1.0.0"}},
            {**valid_params, "clientInfo": {"name": 5, "version": "1.0.0"}},
            {**valid_params, "clientInfo": {"name": "test-client"}},
            {**valid_params, "clientInfo": {"name": "test-client", "version": 5}},
            {**valid_params, "clientInfo": {"name": "test-client", "version": True}},
            {**valid_params, "clientInfo": {"name": "test-client", "version": None}},
        ):
            with self.subTest(params=params):
                raw = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "initialize", "params": params}).encode()
                self.assertEqual(_mcp._response(raw, session)["error"]["code"], -32602)
                self.assertEqual(session.protocol_version, "2024-11-05")
        missing = b'{"jsonrpc":"2.0","id":9,"method":"initialize"}'
        self.assertEqual(_mcp._response(missing, session)["error"]["code"], -32602)

    def test_initialize_accepts_empty_client_version(self):
        raw = request("initialize", protocolVersion="2025-03-26", capabilities={},
                      clientInfo={"name": "test-client", "version": ""})
        self.assertEqual(_mcp._response(raw)["result"]["protocolVersion"], "2025-03-26")

    def test_jsonrpc_batch_filters_notifications_and_keeps_errors(self):
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        ping = json.loads(request("ping", "batch-ping"))
        unknown = json.loads(request("unknown", 2))
        batch = json.dumps([notification, ping, None, {}, unknown, json.loads(initialize())]).encode()
        stdout = io.BytesIO()
        _mcp._serve(io.BytesIO(initialize() + b"\n" + batch + b"\n"), stdout)
        init, replies = map(json.loads, stdout.getvalue().splitlines())
        self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(replies[0], {"jsonrpc": "2.0", "id": "batch-ping", "result": {}})
        self.assertEqual([item["id"] for item in replies[1:]], [None, None, 2, 1])
        self.assertEqual([item["error"]["code"] for item in replies[1:]], [-32600, -32600, -32601, -32600])
        self.assertIsNone(_mcp._response(json.dumps([notification, notification]).encode()))
        self.assertEqual(_mcp._response(b"[]"), {
            "jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"},
        })

    def test_oversized_jsonrpc_batch_is_rejected_before_dispatch(self):
        allowed = [
            json.loads(request("tools/call", index, name="inspect_image", arguments={"path": "x.exr"}))
            for index in range(_mcp.MAX_JSONRPC_BATCH_SIZE)
        ]
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        extra = {"jsonrpc": "2.0", "method": "ping", "id": "extra"}
        with patch.object(_mcp, "inspect", return_value={"ok": True}) as inspect:
            oversized = [*allowed, notification, extra, False, {}, {**notification, "params": True}]
            stdout = io.BytesIO()
            _mcp._serve(io.BytesIO(json.dumps(oversized).encode() + b"\n"), stdout)
            replies = json.loads(stdout.getvalue())
            expected_ids = list(range(_mcp.MAX_JSONRPC_BATCH_SIZE)) + ["extra", None, None, None]
            self.assertEqual([reply["id"] for reply in replies], expected_ids)
            self.assertTrue(all(reply["error"]["code"] == -32600 for reply in replies))
            inspect.assert_not_called()
            self.assertEqual(len(_mcp._response(json.dumps(allowed).encode())), _mcp.MAX_JSONRPC_BATCH_SIZE)
            self.assertEqual(inspect.call_count, _mcp.MAX_JSONRPC_BATCH_SIZE)

    def test_large_oversized_batch_streams_bounded_chunks_and_preserves_ids(self):
        class RecordingSink(io.BytesIO):
            def __init__(self):
                super().__init__()
                self.write_sizes = []

            def write(self, chunk):
                self.write_sizes.append(len(chunk))
                if len(chunk) > _mcp.MAX_REJECTION_CHUNK_BYTES:
                    raise AssertionError(f"Oversized rejection write: {len(chunk)} bytes")
                return super().write(chunk)

        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        long_id = '🖼\\"\n' * _mcp.MAX_REJECTION_CHUNK_BYTES
        entries = [
            json.loads(request("ping", long_id)), notification, json.loads(request("ping", 37)),
            {}, {**notification, "params": False}, {"id": True}, *([0] * 24000),
        ]
        frame = json.dumps(entries, ensure_ascii=False).encode("utf-8") + b"\n"
        self.assertLess(len(frame), _mcp.MAX_FRAME_BYTES)
        stdout = RecordingSink()
        with patch.object(_mcp, "_dispatch") as dispatch:
            _mcp._serve(io.BytesIO(frame), stdout)
        dispatch.assert_not_called()
        self.assertGreater(len(stdout.write_sizes), 1)
        line = stdout.getvalue().decode("utf-8")
        self.assertTrue(line.endswith("\n"))
        self.assertEqual(line.count("\n"), 1)
        replies = json.loads(line)
        self.assertEqual([reply["id"] for reply in replies], [long_id, 37] + [None] * 24003)
        self.assertTrue(all(reply["jsonrpc"] == "2.0" and reply["error"]["code"] == -32600 for reply in replies))

    def test_oversized_notification_only_batch_is_silent(self):
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        frame = json.dumps([notification] * (_mcp.MAX_JSONRPC_BATCH_SIZE + 1)).encode()
        stdout = io.BytesIO()
        _mcp._serve(io.BytesIO(frame + b"\n"), stdout)
        self.assertEqual(stdout.getvalue(), b"")

    def test_tools_list(self):
        tools = _mcp._response(request("tools/list"))["result"]["tools"]
        self.assertEqual([tool["name"] for tool in tools],
                         ["inspect_image", "render_preview", "render_batch_previews"])
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertFalse(tool["inputSchema"]["additionalProperties"])
            self.assertEqual(set(tool["annotations"]), {
                "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint",
            })
        preview = tools[1]["inputSchema"]
        self.assertEqual(preview["required"], ["path"])
        self.assertEqual(preview["properties"]["size"]["default"], 768)
        for schema in (preview, tools[2]["inputSchema"]):
            self.assertEqual(schema["properties"]["part"]["maximum"], 2147483647)
            self.assertEqual(schema["properties"]["input_space"]["minLength"], 1)
        self.assertTrue(tools[1]["annotations"]["destructiveHint"])
        self.assertTrue(tools[0]["annotations"]["readOnlyHint"])
        self.assertTrue(tools[2]["annotations"]["readOnlyHint"])

    def test_invalid_tool_calls(self):
        for params in (
            {}, {"name": []}, {"name": "missing"}, {"name": "inspect_image", "arguments": None},
            {"name": "inspect_image", "arguments": {"path": "x"}, "extra": 1},
        ):
            with self.subTest(params=params):
                self.assertEqual(_mcp._response(request("tools/call", **params))["error"]["code"], -32602)
        for tool, arguments in (
            ("inspect_image", {}),
            ("inspect_image", {"path": ""}),
            ("inspect_image", {"path": "test\0.png"}),
            ("inspect_image", {"path": "image.exr", "timeout_seconds": 61}),
            ("inspect_image", {"path": "image.exr", "timeout_seconds": True}),
            ("inspect_image", {"path": "image.exr", "timeout_seconds": 10 ** 400}),
            ("render_preview", {"path": "x", "size": 63}),
            ("render_preview", {"path": "x", "size": 1025}),
            ("render_preview", {"path": "x", "size": 64.0}),
            ("render_preview", {"path": "x", "size": True}),
            ("render_preview", {"path": "x", "part": 2147483648}),
            ("render_preview", {"path": "x", "input_space": ""}),
            ("render_preview", {"path": "x", "unknown": 1}),
            ("render_preview", {"path": "x", "format": "jpg"}),
            ("render_preview", {"path": "x", "quality": 0}),
            ("render_preview", {"path": "x", "part": -1}),
            ("render_preview", {"path": "x", "part": 0, "part_name": "beauty"}),
            ("render_preview", {"path": "x", "display": "sRGB"}),
            ("render_preview", {"path": "x", "view": "sRGB"}),
            ("render_preview", {"path": "x", "existing": "replace"}),
            ("render_preview", {"path": "x", "output_path": ""}),
            ("render_preview", {"path": "x", "data_range": [0]}),
            ("render_preview", {"path": "x", "data_range": [0, False]}),
            ("render_preview", {"path": "x", "data_range": [3, 2]}),
            ("render_preview", {"path": "x", "data_range": [-1e308, 1e308]}),
            ("render_preview", {"path": "x", "max_decode_mib": 2049}),
            ("render_batch_previews", {"inputs": []}),
            ("render_batch_previews", {"inputs": ["x"] * 17}),
            ("render_batch_previews", {"inputs": [""]}),
            ("render_batch_previews", {"inputs": "x"}),
            ("render_batch_previews", {"inputs": ["x"], "include_images": 1}),
            ("render_batch_previews", {"inputs": ["x"], "size": 513}),
            ("render_batch_previews", {"inputs": ["x"], "workers": 5}),
            ("render_batch_previews", {"inputs": ["x"], "part": 2147483648}),
            ("render_batch_previews", {"inputs": ["x"], "input_space": ""}),
        ):
            with self.subTest(tool=tool, arguments=arguments):
                self.assertEqual(call(tool, **arguments)["error"]["code"], -32602)

    def test_stdio_json_lines(self):
        raw = b'{"jsonrpc":"2.0","method":"notifications/initialized"}\ninvalid\n' + request("ping") + b"\n"
        stdout = io.BytesIO()
        _mcp._serve(io.BytesIO(raw), stdout)
        parse_error, ping = map(json.loads, stdout.getvalue().splitlines())
        self.assertEqual(parse_error["error"]["code"], -32700)
        self.assertEqual(ping["result"], {})

    def test_oversized_frame_is_drained_in_bounded_reads(self):
        class BoundedInput(io.BytesIO):
            def readline(self, size=-1):
                if not 0 < size <= _mcp.MAX_FRAME_BYTES + 1:
                    raise AssertionError(f"Unbounded read: {size}")
                return super().readline(size)

        ping = request("ping")
        limit = _mcp.MAX_FRAME_BYTES
        exact = ping + b" " * (limit - len(ping))
        oversized = exact + b" " * (3 * 64 * 1024)
        stdout = io.BytesIO()
        _mcp._serve(BoundedInput(exact + b"\n" + oversized + b"\n" + ping + b"\n" + oversized), stdout)
        first, overflow, second, unterminated_overflow = map(json.loads, stdout.getvalue().splitlines())
        self.assertEqual(first, second)
        self.assertEqual(first["result"], {})
        self.assertEqual(overflow, unterminated_overflow)
        self.assertEqual(overflow["error"], {"code": -32600, "message": "Request frame exceeds maximum size"})

    def test_live_stdio_subprocess(self):
        mock_inspection = (
            "import runpy; import thumbgen_cli._mcp as mcp; "
            "mcp.inspect = lambda path, timeout: {'input': path, 'ok': True}; "
            "runpy.run_module('thumbgen_cli.mcp', run_name='__main__')"
        )
        env = {**os.environ, "PYTHONPATH": str(SOURCE)}
        with subprocess.Popen(
            [sys.executable, "-c", mock_inspection], env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as process:
            replies = Queue()

            def read_replies():
                for line in process.stdout:
                    replies.put(line)
                replies.put(None)

            reader = Thread(target=read_replies, daemon=True)
            reader.start()
            try:
                source = "图像.png"
                process.stdin.write(
                    initialize() + b"\n"
                    b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
                    + request("tools/call", 2, name="inspect_image", arguments={"path": source}) + b"\n"
                )
                process.stdin.flush()
                # The replies must arrive while the input stream is still open.
                initialized, inspected = (json.loads(replies.get(timeout=5)) for _ in range(2))
                self.assertEqual(initialized["id"], 1)
                self.assertEqual(inspected["id"], 2)
                self.assertEqual(first_text(inspected["result"]), {"input": source, "ok": True})
                process.stdin.close()
                self.assertIsNone(replies.get(timeout=5))
                self.assertEqual(process.wait(timeout=5), 0)
                self.assertEqual(process.stderr.read(), b"")
            finally:
                if process.poll() is None:
                    process.kill()
                reader.join(timeout=5)


class ToolTests(unittest.TestCase):
    def test_inspect_defaults_and_error_formatting(self):
        metadata = {"ok": True, "parts": [{"width": 8, "height": 8}]}
        with patch.object(_mcp, "inspect", return_value=metadata) as inspect:
            self.assertEqual(first_text(call("inspect_image", path="test.exr")["result"]), metadata)
            inspect.assert_called_once_with("test.exr", timeout=15)
        for failure, code, message in (
            (ThumbGenError("open_failed", "Cannot open image", 2), "open_failed", "Cannot open image"),
            (FileNotFoundError("Missing ThumbGen"), "file_not_found", "Missing ThumbGen"),
            (subprocess.TimeoutExpired("thumbgen", 15), "timeout", "ThumbGen exceeded the 15 second timeout"),
        ):
            with self.subTest(failure=failure), patch.object(_mcp, "inspect", side_effect=failure):
                result = call("inspect_image", path="test.exr")["result"]
                self.assertTrue(result["isError"])
                self.assertEqual(first_text(result), {"error": {"code": code, "message": message}})

    def test_preview_image_and_temporary_cleanup(self):
        def convert(path, **options):
            options["output"].write_bytes(b"preview data")
            return {
                "outputs": [{"status": "success", "width": 96, "height": 48}],
                "warnings": ["sample warning"], "selection": {"chosen": {"part": 0}},
            }

        with patch.object(_mcp, "convert", side_effect=convert) as mock:
            result = call(
                "render_preview", path="test.exr", size=96, format="webp", part_name="beauty",
                visualize="depth", data_range=[0, 2], display="sRGB", view="Film",
            )["result"]
        options = mock.call_args.kwargs
        self.assertEqual(options["extra_args"][:2], ["--max-decode-mib", "512"])
        self.assertEqual((options["threads"], options["sizes"], options["timeout"]), (2, [96], 35))
        self.assertEqual((options["part_name"], options["data_range"]), ("beauty", (0, 2)))
        self.assertFalse(options["output"].parent.exists())
        self.assertEqual(first_text(result), {
            "source_path": "test.exr", "format": "webp", "status": "success",
            "width": 96, "height": 48, "byte_size": 12,
            "warnings": ["sample warning"], "selected": {"part": 0},
        })
        self.assertEqual(result["content"][1], {
            "type": "image", "mimeType": "image/webp", "data": base64.b64encode(b"preview data").decode(),
        })

    def test_temporary_cleanup_on_failed_preview(self):
        def convert(*args, output, **kwargs):
            output.write_bytes(b"unfinished")
            raise ThumbGenError("decode_failed", "Corrupt input", 4)

        with patch.object(_mcp, "convert", side_effect=convert) as mock:
            result = call("render_preview", path="test.exr")["result"]
        self.assertTrue(result["isError"])
        self.assertFalse(mock.call_args.kwargs["output"].parent.exists())

    def test_persisted_preview_and_existing_policy(self):
        png = b"\x89PNG\r\n\x1a\nexisting preview"

        def convert(*args, output, existing, **kwargs):
            self.assertEqual(existing, "error")
            output.write_bytes(png)
            return {"outputs": [{"status": "success", "width": 32, "height": 16}]}

        with tempfile.TemporaryDirectory() as directory, patch.object(_mcp, "convert", side_effect=convert) as render:
            path = Path(directory) / "preview.png"
            arguments = {"path": "test.exr", "output_path": str(path)}
            self.assertEqual(first_text(call("render_preview", **arguments)["result"])["output_path"], str(path))
            self.assertEqual(path.read_bytes(), png)
            error = call("render_preview", **arguments)["result"]
            self.assertTrue(error["isError"])
            self.assertEqual(first_text(error)["error"]["code"], "output_exists")
            with patch.object(_mcp, "inspect", return_value={"parts": [{"width": 32, "height": 16}]}):
                result = call("render_preview", **arguments, existing="skip")["result"]
            self.assertEqual(first_text(result)["status"], "skipped")
            self.assertEqual(base64.b64decode(result["content"][1]["data"], validate=True), png)
            self.assertEqual(render.call_count, 1)
            result = call("render_preview", **arguments, existing="replace")["result"]
            self.assertEqual(first_text(result)["status"], "success")
            self.assertEqual(render.call_count, 2)

    def test_saved_preview_allows_native_timeout_cleanup_before_outer_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "saved.png"
            with patch.object(_mcp, "convert", side_effect=ThumbGenError("worker_timeout", "Deadline", 4)) as convert:
                result = call("render_preview", path="test.exr", output_path=str(path), timeout_seconds=1.25)["result"]
            options = convert.call_args.kwargs
            self.assertEqual(options["output"].parent.parent, path.parent)
            self.assertEqual(options["timeout"], 6.25)
            self.assertEqual(options["extra_args"], [
                "--max-decode-mib", "512", "--startup-timeout-ms", "1250", "--task-timeout-ms", "1250",
            ])
            self.assertTrue(result["isError"])
            self.assertEqual(first_text(result)["error"]["code"], "worker_timeout")
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_saved_preview_removes_owned_staging_after_hard_timeout(self):
        def convert(*args, output, **kwargs):
            subprocess.run([sys.executable, "-c",
                            "from pathlib import Path; import os, sys; "
                            "scratch = Path(sys.argv[1]).parent / '.thumbgen-tmp-worker'; "
                            "scratch.mkdir(); (scratch / 'image.png').write_bytes(b'incomplete'); os._exit(7)",
                            str(output)], timeout=5, check=False)
            self.assertTrue((output.parent / ".thumbgen-tmp-worker" / "image.png").is_file())
            raise subprocess.TimeoutExpired("thumbgen", kwargs["timeout"])

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nested" / "saved.png"
            with patch.object(_mcp, "convert", side_effect=convert):
                result = call("render_preview", path="test.exr", output_path=str(path))["result"]
            self.assertEqual(first_text(result)["error"]["code"], "timeout")
            self.assertEqual(list(path.parent.iterdir()), [])

    def test_saved_preview_inlines_stage_bytes_when_destination_changes(self):
        original_replace = os.replace
        rendered = b"owned image"

        def convert(*args, output, **kwargs):
            output.write_bytes(rendered)
            return {"outputs": [{"status": "success", "width": 32, "height": 16}]}

        def replace(staged, destination):
            self.assertEqual(staged.parent.parent, destination.parent)
            original_replace(staged, destination)
            destination.write_bytes(b"another writer's bytes")

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "saved.png"
            with patch.object(_mcp, "convert", side_effect=convert), patch.object(_mcp.os, "replace", side_effect=replace):
                result = call("render_preview", path="test.exr", output_path=str(path), existing="replace")["result"]
            self.assertEqual(path.read_bytes(), b"another writer's bytes")
            self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertEqual(first_text(result)["byte_size"], len(rendered))
        self.assertEqual(first_text(result)["width"], 32)
        self.assertEqual(base64.b64decode(result["content"][1]["data"]), rendered)

    def test_saved_preview_never_clobbers_an_output_that_appears_during_render(self):
        png = b"\x89PNG\r\n\x1a\nconcurrent writer"
        for policy in ("error", "skip"):
            with self.subTest(policy=policy), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "saved.png"

                def convert(*args, output, **kwargs):
                    path.write_bytes(png)
                    output.write_bytes(b"finished staging preview")
                    return {"outputs": [{"status": "success", "width": 32, "height": 16}]}

                with patch.object(_mcp, "convert", side_effect=convert), patch.object(
                    _mcp, "inspect", return_value={"parts": [{"width": 40, "height": 20}]},
                ):
                    result = call("render_preview", path="test.exr", output_path=str(path), existing=policy)["result"]
                self.assertEqual(path.read_bytes(), png)
                self.assertEqual(list(path.parent.iterdir()), [path])
                if policy == "error":
                    self.assertTrue(result["isError"])
                    self.assertEqual(first_text(result)["error"]["code"], "output_exists")
                else:
                    self.assertEqual(first_text(result)["status"], "skipped")
                    self.assertEqual(base64.b64decode(result["content"][1]["data"]), png)

    def test_saved_preview_rejects_an_existing_output_that_aliases_source(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.png"
            destination = Path(directory) / "alias.png"
            write_png(source)
            os.link(source, destination)
            with patch.object(_mcp, "convert") as convert:
                result = call("render_preview", path=str(source), output_path=str(destination), existing="replace")["result"]
                convert.assert_not_called()
            self.assertTrue(source.samefile(destination))
        self.assertEqual(first_text(result)["error"]["code"], "output_aliases_input")

    def test_skip_oversized_file_reports_byte_limit_without_reading_it(self):
        skipped = {"outputs": [{"status": "skipped", "reason": "output_exists"}]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "oversized.png"
            with path.open("wb") as image:
                image.truncate(_mcp.MAX_INLINE_IMAGE_BYTES + 1)
            with path.open("rb", buffering=0) as file:
                guarded = Mock(wraps=file)
                guarded.read.side_effect = AssertionError("Oversized bytes must not be read")
                with patch.object(Path, "open", return_value=guarded) as opened:
                    guarded.__enter__ = Mock(return_value=guarded)
                    guarded.__exit__ = Mock(return_value=False)
                    with patch.object(_mcp, "convert", return_value=skipped), patch.object(_mcp, "inspect") as inspect:
                        result = call("render_preview", path="test.exr", output_path=str(path), existing="skip")["result"]
                opened.assert_called_once_with("rb", buffering=0)
                guarded.read.assert_not_called()
                inspect.assert_not_called()
        summary = first_text(result)
        self.assertEqual(len(result["content"]), 1)
        self.assertEqual(summary["status"], "skipped")
        self.assertEqual(summary["byte_size"], _mcp.MAX_INLINE_IMAGE_BYTES + 1)
        self.assertIn("file exceeds", summary["warnings"][0])

    def test_skip_oversized_dimensions_checks_only_bounded_image(self):
        skipped = {"outputs": [{"status": "skipped"}]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "large.png"
            write_png(path)
            with patch.object(_mcp, "convert", return_value=skipped) as convert, patch.object(
                _mcp, "inspect", return_value={"parts": [{"width": 1025, "height": 16}]},
            ) as inspect:
                result = call("render_preview", path="test.exr", size=1024,
                              output_path=str(path), existing="skip")["result"]
            convert.assert_not_called()
            snapshot, = inspect.call_args.args
            self.assertNotEqual(snapshot, path)
            self.assertFalse(snapshot.parent.exists())
            self.assertTrue(path.exists())
        summary = first_text(result)
        self.assertEqual(len(result["content"]), 1)
        self.assertEqual(summary["width"], 1025)
        self.assertIn("1024 px edge limit", summary["warnings"][0])

    def test_skip_inspects_private_snapshot_even_when_destination_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "existing.png"
            write_png(path)
            original = path.read_bytes()

            def inspect(snapshot, *, timeout):
                self.assertNotEqual(snapshot, path)
                self.assertEqual(snapshot.suffix, path.suffix)
                self.assertGreater(timeout, 0)
                path.write_bytes(b"changed during inspection")
                self.assertEqual(snapshot.read_bytes(), original)
                return {"parts": [{"width": 8, "height": 8}]}

            with patch.object(_mcp, "inspect", side_effect=inspect) as inspector:
                result = call("render_preview", path="test.exr", output_path=str(path), existing="skip")["result"]
            inspector.assert_called_once()
            snapshot, = inspector.call_args.args
            self.assertFalse(snapshot.parent.exists())
            self.assertEqual(path.read_bytes(), b"changed during inspection")
        summary = first_text(result)
        self.assertEqual((summary["width"], summary["height"]), (8, 8))
        self.assertEqual(result["content"][1]["mimeType"], "image/png")
        self.assertEqual(base64.b64decode(result["content"][1]["data"], validate=True), original)

    def test_batch_defaults_partial_success_and_cleanup(self):
        def batch(manifest, **options):
            good, bad = manifest["jobs"]
            target = Path(good["outputs"][0]["path"])
            target.write_bytes(b"batch image")
            return {
                "summary": {"total": 2, "success": 1, "failed": 1}, "returncode": 3,
                "results": [
                    {"id": bad["id"], "status": "failed", "warnings": ["decode warning"],
                     "outputs": [{"status": "failed", "error": {"code": "decode_failed", "message": "Corrupt"}}]},
                    {"id": good["id"], "status": "success", "outputs": [{"status": "success"}]},
                ],
            }

        with patch.object(_mcp, "batch", side_effect=batch) as mock:
            result = call("render_batch_previews", inputs=["test.exr", "dud.exr"], max_decode_mib=2048)["result"]
        manifest, = mock.call_args.args
        options = mock.call_args.kwargs
        self.assertEqual(manifest["schema_version"], 1)
        self.assertEqual(manifest["defaults"], {
            "visualization": "auto", "max_decode_mib": 2048, "preset": "fast",
            "format": "jpeg", "quality": 85, "size": 384,
        })
        self.assertEqual((options["jobs"], options["threads"], options["memory_limit_mb"]), (2, 2, 4096))
        self.assertEqual((options["task_timeout_ms"], options["timeout"], options["check"]), (60000, 60, False))
        self.assertFalse(Path(manifest["jobs"][0]["outputs"][0]["path"]).parent.exists())
        summary = first_text(result)
        self.assertEqual(summary["summary"]["success"], 1)
        self.assertEqual([item["status"] for item in summary["items"]], ["success", "failed"])
        self.assertEqual(summary["items"][1]["error"]["code"], "decode_failed")
        self.assertFalse(result["isError"])
        self.assertEqual(result["content"][1], {"type": "text", "text": "1. test.exr"})
        self.assertEqual(result["content"][2]["mimeType"], "image/jpeg")

    def test_batch_memory_reserve_matches_native_workers_and_thread_budget(self):
        for requested, count, expected in ((1, 1, 392), (2, 1, 400), (2, 2, 528), (4, 3, 664), (4, 4, 800)):
            with self.subTest(workers=requested, count=count):
                self.assertEqual(_mcp._batch_memory_budget(64, requested, count), expected)
        self.assertEqual(_mcp._batch_memory_budget(2048, 4, 16), 4096)

    def test_batch_image_budget_omits_oversized_item_and_keeps_later_small_items(self):
        data = (b"123456", b"too big", b"7890")

        def batch(manifest, **options):
            rows = []
            for job, contents in zip(manifest["jobs"], data):
                Path(job["outputs"][0]["path"]).write_bytes(contents)
                rows.append({"id": job["id"], "status": "success", "outputs": [{"status": "success"}]})
            return {"summary": {"total": 3, "success": 3}, "results": rows, "returncode": 0}

        with patch.object(_mcp, "MAX_INLINE_IMAGE_BYTES", 10), patch.object(_mcp, "batch", side_effect=batch):
            result = call("render_batch_previews", inputs=["first.png", "second.png", "third.png"])["result"]
        summary = first_text(result)
        self.assertEqual(summary["summary"]["success"], 3)
        self.assertIn("remaining batch budget of 4 bytes", summary["items"][1]["warnings"][0])
        self.assertEqual(summary["items"][1]["status"], "success")
        self.assertEqual([item["text"] for item in result["content"][1::2]], ["1. first.png", "3. third.png"])
        self.assertEqual([base64.b64decode(item["data"]) for item in result["content"][2::2]], [data[0], data[2]])

    def test_jsonrpc_batch_shares_image_budget_across_preview_and_batch_tools(self):
        def convert(*args, output, **kwargs):
            output.write_bytes(b"x" * 6)
            return {"outputs": [{"status": "success", "width": 8, "height": 8}]}

        def batch(manifest, **kwargs):
            job, = manifest["jobs"]
            Path(job["outputs"][0]["path"]).write_bytes(b"x" * 4)
            return {"summary": {"total": 1, "success": 1}, "returncode": 0,
                    "results": [{"id": job["id"], "status": "success", "outputs": [{"status": "success"}]}]}

        preview = json.loads(request("tools/call", 1, name="render_preview", arguments={"path": "first.exr"}))
        frames = json.loads(request("tools/call", 2, name="render_batch_previews", arguments={"inputs": ["second.exr"]}))
        last = json.loads(request("tools/call", 3, name="render_preview", arguments={"path": "last.exr"}))
        with patch.object(_mcp, "MAX_INLINE_IMAGE_BYTES", 10), patch.object(
            _mcp, "convert", side_effect=convert,
        ), patch.object(_mcp, "batch", side_effect=batch):
            replies = _mcp._response(json.dumps([preview, frames, last]).encode())
            separate = _mcp._response(json.dumps(last).encode())["result"]
        first_result, batch_result, last_result = (reply["result"] for reply in replies)
        self.assertEqual([len(result["content"]) for result in (first_result, batch_result, last_result)], [2, 3, 1])
        self.assertIn("remaining inline budget of 0 bytes", first_text(last_result)["warnings"][0])
        self.assertEqual(len(separate["content"]), 2)

    def test_batch_all_failed_and_summary_only(self):
        for successes in (0, 1):
            with self.subTest(successes=successes), patch.object(_mcp, "batch", return_value={
                "summary": {"total": 1, "success": successes, "failed": 1 - successes},
                "results": [{"id": "0", "status": "success" if successes else "failed",
                             "outputs": [{"status": "success" if successes else "failed"}]}],
                "returncode": 0 if successes else 4,
            }):
                result = call("render_batch_previews", inputs=["test.exr"], include_images=False)["result"]
                self.assertEqual(result["isError"], not successes)
                self.assertEqual(len(result["content"]), 1)

    def test_batch_reports_native_preflight_error(self):
        def batch(manifest, *, on_event, **options):
            on_event({"type": "error", "error": {"code": "invalid_request", "message": "Invalid output"}})
            return {"returncode": 2, "summary": {}, "results": []}

        with patch.object(_mcp, "batch", side_effect=batch):
            result = call("render_batch_previews", inputs=["test.exr"])["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(first_text(result)["error"], {"code": "invalid_request", "message": "Invalid output"})


class NativeBatchTests(unittest.TestCase):
    def test_real_batch_with_64_mib_decode_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            binary = os.environ.get("THUMBGEN_BINARY")
            archive_dir = os.environ.get("THUMBGEN_RELEASE_ARCHIVE_DIR")
            if not binary and archive_dir and os.name == "nt":
                version = os.environ.get("THUMBGEN_RELEASE_VERSION", "").removeprefix("v")
                candidates = (version,) if version else ("0.1.9", "0.1.8")
                for candidate in candidates:
                    archive = Path(archive_dir) / f"thumbgen-{candidate}-windows-x64.zip"
                    if archive.is_file():
                        with zipfile.ZipFile(archive) as release:
                            release.extractall(directory, [member for member in release.namelist()
                                                           if member.startswith("ThumbGen/bin/")])
                        binary = str(directory / "ThumbGen/bin/thumbgen.exe")
                        break
            if not binary:
                self.skipTest("Set THUMBGEN_BINARY or supply Windows release archives for native coverage")
            paths = [directory / f"source-{index}.png" for index in range(2)]
            for path in paths:
                write_png(path)
            with patch.dict(os.environ, {"THUMBGEN_BINARY": binary}):
                result = call("render_batch_previews", inputs=list(map(str, paths)), size=64,
                              format="png", max_decode_mib=64)["result"]
        self.assertFalse(result["isError"], first_text(result))
        self.assertEqual(first_text(result)["summary"]["success"], 2)
        self.assertEqual(len(result["content"]), 5)


class WorkflowTests(unittest.TestCase):
    def load_workflow(self, name):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML is required for workflow validation")
        return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))

    def test_pypi_build_exports_release_commit_and_windows_smoke_checks_out_that_sha(self):
        jobs = self.load_workflow("pypi.yml")["jobs"]
        for job, ref in (
            ("build", "refs/tags/${{ github.event.release.tag_name || inputs.tag }}"),
            ("smoke-windows", "${{ needs.build.outputs.commit }}"),
        ):
            with self.subTest(job=job):
                checkout, = [step for step in jobs[job]["steps"]
                             if step.get("uses", "").startswith("actions/checkout@")]
                self.assertEqual(checkout["with"]["ref"], ref)
        self.assertEqual(jobs["build"]["outputs"]["commit"], "${{ steps.release.outputs.commit }}")
        release, = [step for step in jobs["build"]["steps"] if step.get("id") == "release"]
        self.assertIn('COMMIT="$(git rev-parse HEAD)"', release["run"])
        self.assertIn('--commit "$COMMIT"', release["run"])
        self.assertIn('echo "commit=$COMMIT" >> "$GITHUB_OUTPUT"', release["run"])
        self.assertEqual(jobs["publish"]["permissions"], {"id-token": "write"})

    def test_pages_write_permissions_are_scoped_to_deploy(self):
        workflow = self.load_workflow("pages.yml")
        build, deploy = (workflow["jobs"][name] for name in ("build", "deploy"))
        self.assertEqual(workflow["permissions"], {})
        self.assertEqual(build["permissions"], {"contents": "read", "pages": "read"})
        self.assertEqual(deploy["permissions"], {"pages": "write", "id-token": "write"})
        self.assertEqual(deploy["needs"], "build")
        self.assertTrue(any(step.get("uses") == "actions/configure-pages@v5" for step in build["steps"]))


if __name__ == "__main__":
    unittest.main()
