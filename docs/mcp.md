# ThumbGen MCP 服务

[文档目录](README.md) · [English](en/mcp.md)

`thumbgen-mcp` 通过标准输入输出与 MCP 客户端通信，可查看本地图像的元数据，并为 OpenEXR、PSD、HDR 等 ThumbGen 支持的格式生成预览。

## 安装与连接

服务随 Windows x64 和 Linux x86_64 的 [ThumbGen Wheel 包](installation.md) 提供。使用 uv 启动：

```sh
uvx --from thumbgen-cli thumbgen-mcp
```

也可安装后直接启动：

```sh
pip install thumbgen-cli
thumbgen-mcp
```

程序启动后会等待客户端发来消息。安装后也可使用 `python -m thumbgen_cli.mcp` 启动。

以下客户端可使用同一份 JSON 配置。如果配置文件中已有 `mcpServers`，只需添加 `thumbgen` 条目。

- **Claude Code。** 添加到项目根目录的 `.mcp.json`。[Claude Code MCP 配置](https://code.claude.com/docs/en/mcp-quickstart)
- **Cursor。** 添加到项目根目录的 `.cursor/mcp.json`，或添加到 `~/.cursor/mcp.json` 供所有项目使用。[Cursor MCP 配置](https://cursor.com/docs/mcp)
- **Claude Desktop。** 打开 **Settings → Developer → Edit Config** 编辑 `claude_desktop_config.json`，保存后退出并重新启动。[Claude Desktop 本地服务配置](https://modelcontextprotocol.io/docs/develop/connect-local-servers)

```json
{
  "mcpServers": {
    "thumbgen": {
      "command": "uvx",
      "args": ["--from", "thumbgen-cli", "thumbgen-mcp"]
    }
  }
}
```

通过 pip 安装后，也可将配置改为 `"command": "thumbgen-mcp"` 和 `"args": []`。若客户端找不到启动命令，请在 `command` 中填写其绝对路径。客户端与终端的工作目录可能不同，调用工具时请传入图片的绝对路径。

## 工具与限制

| 工具 | 返回内容 | 默认值与范围 |
| --- | --- | --- |
| `inspect_image` | 单张图像 `path` 的元数据 JSON，包括尺寸、图层和通道 | 默认超时 15 秒，可设为 1–60 秒 |
| `render_preview` | 单张图像 `path` 的摘要 JSON 和预览图 | 默认 PNG、长边 768 像素、balanced 预设、2 个线程、超时 30 秒。尺寸 64–1024 像素，超时 1–60 秒 |
| `render_batch_previews` | 统计和每个输入的处理结果，成功项附带标签和预览图。可用 `include_images: false` 仅返回汇总 | 可接收 1–16 个 `inputs`。默认 JPEG 质量 85、长边 384 像素、fast 预设、2 个工作进程、超时 60 秒。尺寸 64–512 像素，工作进程 1–4 个，超时 1–120 秒 |

两种预览工具均支持 PNG、JPEG 和 WebP，可选择通道或图层，并支持[数据预览](data-preview.md)、[Deep EXR 展平](public-deep.md)和 [OCIO 色彩设置](color-cms.md)。`part` 和 `part_name` 只能选用其一，`display` 和 `view` 需同时提供。源图像解码缓冲区默认上限为 512 MiB，可通过 `max_decode_mib` 设为 1–2048 MiB。批处理调度的内存预算为固定预留加解码上限的两倍，总计最高 4096 MiB。固定预留包括控制进程的 128 MiB、每个实际工作进程的 128 MiB，以及每个分配线程的 8 MiB。

ThumbGen 会在读取后清理临时预览。若要保存单张预览，请提供 `output_path`，并让扩展名与 `format` 一致。ThumbGen 会创建缺失的父目录，在目标旁的临时目录中生成预览，并以原子方式将成品写入目标路径。目标文件已存在时默认报错。设置 `existing` 为 `"replace"` 可覆盖文件，设为 `"skip"` 则保留已有文件。已有图片符合请求的长边限制且未超过剩余内联预算时会内联返回。摘要会标记跳过，并说明是否因大小限制省略了图片。单张预览超时后，最多额外等待 5 秒供原生程序清理文件。

每个 JSON-RPC 响应的内联图片在 Base64 编码前总计最多 8 MiB。一个 JSON-RPC 批次最多接收 16 个条目（含通知），批次内的所有工具调用共享此预算。服务按调用顺序和图片输入顺序尝试附带图片，超过剩余预算的图片会在摘要中标记为省略。即使省略了内联图片，指定保存的预览仍会写入磁盘。

## 本地隐私

ThumbGen 在本机读取和处理素材，通过标准输入输出将结果返回给 MCP 客户端，原始素材保留在本地。如果通过客户端将预览或检查结果发给云端模型，这些内容会离开本机。服务对文件的访问权限取决于运行客户端的账户。
