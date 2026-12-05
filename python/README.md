# ThumbGen CLI

ThumbGen generates thumbnails from production images and inspects their layers,
channels, and metadata. It supports OpenEXR, Cryptomatte, PSD, HDR, and common
image formats, with OpenColorIO color management.

The wheel bundles the ThumbGen executable and its runtime libraries. It requires
Python 3.9 or later and runs on x86-64 Windows or x86-64 Linux with glibc 2.17
or later. It has no Python runtime dependencies.

## Install and run

```sh
pip install thumbgen-cli
thumbgen convert frame.exr --output preview.jpg --size 960
thumbgen inspect frame.exr --json
thumbgen batch --manifest jobs.json --json
```

For a one-off run, use `uvx --from thumbgen-cli thumbgen inspect frame.exr --json`.
The installed package also supports `python -m thumbgen_cli`.

## MCP server

<!-- mcp-name: io.github.mogurt/thumbgen-cli -->

Run `uvx --from thumbgen-cli thumbgen-mcp` or use the installed `thumbgen-mcp`
command to inspect local images and render previews from an MCP client.
See the [MCP setup guide](https://mogurt.github.io/ThumbGen/mcp).

## Python API

```python
import thumbgen_cli

print(thumbgen_cli.version()["version"])
print(thumbgen_cli.inspect("frame.exr"))
result = thumbgen_cli.convert("frame.exr", output="preview.jpg", sizes=[960])
batch = thumbgen_cli.batch("jobs.json", on_event=print)
```

`convert` returns the conversion result and `batch` returns its result rows,
summary, and return code. Use `check=False` to inspect failed conversions or
batches directly, or catch `ThumbGenError` for its `code`, `message`, and
`returncode`. For an in-memory batch manifest, relative paths start at the
current working directory. For a manifest file, they start at its parent directory.

Use `run([...])` for other CLI arguments and `binary_path()` for the executable
path. Set `THUMBGEN_BINARY` to use a locally built executable during development.

See the [ThumbGen documentation](https://mogurt.github.io/ThumbGen/) for CLI
options, supported formats, and the batch manifest schema.
