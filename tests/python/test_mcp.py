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
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[2] / "python" / "src"
sys.path.insert(0, str(SOURCE))

from thumbgen_cli import ThumbGenError, __version__, _mcp


def request(method, request_id=1, **params):
    return json.dumps({"jsonrpc": "2.0", "method": method, "id": request_id, "params": params}).encode("utf-8")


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
        for offered, agreed in (
            ("2025-03-26", "2025-03-26"), ("2024-11-05", "2024-11-05"),
            ("2020-01-01", "2024-11-05"), ("unknown", "2024-11-05"),
        ):
            with self.subTest(offered=offered):
                self.assertEqual(_mcp._response(request("initialize", protocolVersion=offered))["result"], {
                    "protocolVersion": agreed, "capabilities": {"tools": {}},
                    "serverInfo": {"name": "thumbgen-mcp", "version": __version__},
                })
        self.assertEqual(_mcp._response(request("ping", "client-1")),
                         {"jsonrpc": "2.0", "id": "client-1", "result": {}})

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
                    request("initialize", 1, protocolVersion="2025-03-26") + b"\n"
                    b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
                    + request("tools/call", 2, name="inspect_image", arguments={"path": source}) + b"\n"
                )
                process.stdin.flush()
                # The replies must arrive while the input stream is still open.
                initialize, inspected = (json.loads(replies.get(timeout=5)) for _ in range(2))
                self.assertEqual(initialize["id"], 1)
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
        self.assertEqual(options["extra_args"], ["--max-decode-mib", "512"])
        self.assertEqual((options["threads"], options["sizes"], options["timeout"]), (2, [96], 30))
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
            if not output.exists() or existing == "replace":
                output.write_bytes(png)
                return {"outputs": [{"status": "success", "width": 32, "height": 16}]}
            if existing == "error":
                raise ThumbGenError("output_exists", "Output already exists", 4)
            return {"outputs": [{"status": "skipped", "reason": "output_exists"}]}

        with tempfile.TemporaryDirectory() as directory, patch.object(_mcp, "convert", side_effect=convert):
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
            result = call("render_preview", **arguments, existing="replace")["result"]
            self.assertEqual(first_text(result)["status"], "success")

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


if __name__ == "__main__":
    unittest.main()
