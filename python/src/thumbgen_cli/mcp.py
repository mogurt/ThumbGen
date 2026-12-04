"""Launch the ThumbGen MCP server with python -m thumbgen_cli.mcp."""

from ._mcp import main

if __name__ == "__main__":
    raise SystemExit(main())
