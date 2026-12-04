"""Exercise a wheel installed into a clean virtual environment."""

import argparse
import base64
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import zlib


def write_png(path: Path) -> None:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0)
    pixels = (b"\x00" + b"\x48\x80\xb0" * 8) * 8
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""),
    )


def smoke_mcp(source: Path, expected_version: str) -> None:
    launcher = Path(sys.executable).with_name("thumbgen-mcp.exe" if os.name == "nt" else "thumbgen-mcp")
    saved = source.with_name("mcp-saved.png")

    def message(method, request_id=None, **params):
        request = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            request["id"] = request_id
        return json.dumps(request) + "\n"

    session = subprocess.run(
        [str(launcher)], check=True, capture_output=True, encoding="utf-8", timeout=40,
        input="".join([
            message("initialize", 1, protocolVersion="2025-03-26", capabilities={},
                    clientInfo={"name": "wheel-smoke", "version": "1"}),
            message("notifications/initialized"),
            message("tools/list", 2),
            message("tools/call", 3, name="inspect_image", arguments={"path": str(source)}),
            message("tools/call", 4, name="render_preview",
                    arguments={"path": str(source), "size": 64, "format": "png"}),
            message("tools/call", 5, name="render_batch_previews",
                    arguments={"inputs": [str(source), str(source.with_name("missing.png"))],
                               "size": 64, "format": "png", "max_decode_mib": 64}),
            message("tools/call", 6, name="render_preview",
                    arguments={"path": str(source), "output_path": str(saved)}),
            message("tools/call", 7, name="render_preview",
                    arguments={"path": str(source), "output_path": str(saved)}),
            message("tools/call", 8, name="render_preview",
                    arguments={"path": str(source), "output_path": str(saved), "existing": "skip"}),
        ]),
    )
    replies = [json.loads(line) for line in session.stdout.splitlines()]
    assert not session.stderr, session.stderr
    assert [row["id"] for row in replies] == list(range(1, 9)), replies
    assert all(row["jsonrpc"] == "2.0" for row in replies), replies
    init, tools, inspection, preview, batch, created, collision, skipped = (row["result"] for row in replies)
    assert init["protocolVersion"] == "2025-03-26" and init["capabilities"] == {"tools": {}}, init
    assert init["serverInfo"] == {"name": "thumbgen-mcp", "version": expected_version}, init
    assert {tool["name"] for tool in tools["tools"]} == {
        "inspect_image", "render_preview", "render_batch_previews",
    }, tools
    assert json.loads(inspection["content"][0]["text"])["ok"], inspection
    summary_item, image = preview["content"]
    assert summary_item["type"] == "text", summary_item
    summary = json.loads(summary_item["text"])
    assert image["type"] == "image" and image["mimeType"] == "image/png", image
    data = base64.b64decode(image["data"], validate=True)
    assert data.startswith(b"\x89PNG\r\n\x1a\n"), data[:8]
    assert len(data) == summary["byte_size"], summary
    assert struct.unpack_from(">II", data, 16) == (summary["width"], summary["height"]), summary
    assert "output_path" not in summary, summary

    batch_summary, label, batch_image = batch["content"]
    report = json.loads(batch_summary["text"])
    assert not batch["isError"] and report["summary"]["success"] == report["summary"]["failed"] == 1, report
    assert [item["status"] for item in report["items"]] == ["success", "failed"], report
    assert report["items"][1]["error"]["code"], report
    assert source.name in label["text"], label
    assert batch_image["type"] == "image" and batch_image["mimeType"] == "image/png", batch_image
    assert base64.b64decode(batch_image["data"], validate=True).startswith(b"\x89PNG\r\n\x1a\n")
    assert json.loads(created["content"][0]["text"])["output_path"] == str(saved), created
    assert collision["isError"] and json.loads(collision["content"][0]["text"])["error"]["code"] == "output_exists"
    assert json.loads(skipped["content"][0]["text"])["status"] == "skipped", skipped
    assert base64.b64decode(skipped["content"][1]["data"], validate=True) == saved.read_bytes()


def smoke(expected_version: str) -> None:
    import thumbgen_cli as thumbgen

    launcher = Path(sys.executable).with_name("thumbgen.exe" if os.name == "nt" else "thumbgen")

    def cli(*args: str) -> dict:
        return json.loads(subprocess.check_output([*args, "--json"], encoding="utf-8", timeout=30))

    assert cli(str(launcher), "--version")["version"] == expected_version
    assert cli(str(launcher), "capabilities")["version"] == expected_version
    assert cli(sys.executable, "-m", "thumbgen_cli", "--version")["version"] == expected_version
    assert cli(str(thumbgen.binary_path()), "--version")["version"] == expected_version
    assert thumbgen.version()["version"] == thumbgen.__version__ == expected_version
    assert thumbgen.capabilities()["version"] == expected_version

    with tempfile.TemporaryDirectory(prefix="thumbgen smoke ") as temp:
        directory = Path(temp)
        source = directory / "source.png"
        write_png(source)
        smoke_mcp(source, expected_version)
        assert thumbgen.inspect(source, timeout=30)["ok"]
        converted = directory / "converted.png"
        result = thumbgen.convert(source, output=converted, sizes=[(4, 4)], timeout=30)
        assert result["status"] == "success" and converted.is_file(), result
        assert struct.unpack_from(">II", converted.read_bytes(), 16) == (4, 4)

        manifest = {
            "schema_version": 1,
            "jobs": [{
                "id": "smoke", "input": source.name,
                "outputs": [{"path": "batch.png", "size": [4, 4]}],
            }],
        }
        path = directory / "jobs.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        events = []
        batch = thumbgen.batch(path, jobs=1, threads=1, memory_limit_mb=2048,
                               task_timeout_ms=10000, on_event=events.append, timeout=30)
        assert batch["returncode"] == 0 and batch["summary"]["success"] == 1, batch
        assert batch["results"][0]["id"] == "smoke" and (directory / "batch.png").is_file()
        assert events == [*batch["results"], batch["summary"]]

        previous_directory = Path.cwd()
        try:
            os.chdir(directory)
            manifest["jobs"][0]["outputs"][0]["path"] = "dict-batch.png"
            batch = thumbgen.batch(manifest, timeout=30)
            assert batch["summary"]["success"] == 1 and Path("dict-batch.png").is_file(), batch
        finally:
            os.chdir(previous_directory)

        result = thumbgen.convert(source, output=converted, check=False, timeout=30)
        assert result["status"] == "failed", result
        try:
            thumbgen.convert(source, output=converted, timeout=30)
        except thumbgen.ThumbGenError as error:
            assert error.returncode == 4 and error.code == "output_exists", vars(error)
        else:
            raise AssertionError("Expected output_exists")
        assert thumbgen.batch(path, check=False, timeout=30)["returncode"] == 4
        try:
            thumbgen.batch(path, timeout=30)
        except thumbgen.ThumbGenError as error:
            assert error.returncode == 4 and error.code == "output_exists", vars(error)
        else:
            raise AssertionError("Expected batch output_exists")

    print(f"ThumbGen {expected_version} installed wheel smoke test passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    smoke(parser.parse_args().version)
