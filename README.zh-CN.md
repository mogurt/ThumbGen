# ThumbGen

[English](README.md) · [下载发行版](https://github.com/mogurt/ThumbGen/releases/latest) · [文档目录](docs/README.md) · [CLI 参考](docs/cli.md) · [MCP 服务](docs/mcp.md)

[![Release](https://img.shields.io/github/v/release/mogurt/ThumbGen?label=release)](https://github.com/mogurt/ThumbGen/releases/latest)
[![PyPI](https://img.shields.io/pypi/v/thumbgen-cli?label=pypi)](https://pypi.org/project/thumbgen-cli/)
[![Windows](https://github.com/mogurt/ThumbGen/actions/workflows/windows.yml/badge.svg?branch=main)](https://github.com/mogurt/ThumbGen/actions/workflows/windows.yml)
[![Linux](https://github.com/mogurt/ThumbGen/actions/workflows/linux.yml/badge.svg?branch=main)](https://github.com/mogurt/ThumbGen/actions/workflows/linux.yml)
![Platform](https://img.shields.io/badge/platform-Windows%20x64%20%7C%20Linux%20glibc%202.17%2B-475569)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

**原生 C++ 的速度，OCIO 的颜色，Cryptomatte / Deep EXR / Z 深度的预览能力。**

ThumbGen 是面向影视视效（VFX）、动画与游戏制作管线的独立命令行缩略图生成工具，基于 C++17、OpenImageIO（OIIO）与 OpenColorIO（OCIO）构建。单次解码即可输出多个预览尺寸，在受控内存预算下并行批处理大批序列帧，运行时不需要 Python。

**开箱即用的免编译独立运行包**：提供 Windows x64 与 Linux x86_64（`glibc >= 2.17`，兼容 CentOS 7.9、Rocky Linux 8/9 及主流发行版）预编译包，已随附完整 OIIO / OCIO 动态库闭包，无需配置编译环境。可直接从 [Releases](https://github.com/mogurt/ThumbGen/releases/latest) 下载独立压缩包，或通过 `pip install thumbgen-cli` 一键安装。

## 适用场景

面向既需要高吞吐批量处理，又需要准确读取多层/多 part OpenEXR 通道、AOV、`dataWindow`/`displayWindow` 画布与项目色彩空间（如 `ACEScg`）的制作流程：

- **渲染农场与结果检查**：单次读取批量生成多尺寸帧预览，快速浏览颜色、法线、Z 深度和 Cryptomatte，辅助检查渲染结果与 AOV。
- **美术、合成与技术美术（TA）管线**：按项目 OCIO 配置（`--input-space`、`--display`、`--view`）生成预览，查看多层 EXR、数据通道和受支持的 Deep EXR 内容。
- **资产入库、版本管理与交付**：为 EXR、PSD 合成图、贴图和 HDR 环境图生成列表与详情缩略图，方便检索资产、对比版本和检查交付内容。
- **桌面工具与云端平台集成**：通过 CLI 和流式 JSONL 输出接入文件选择器、发布面板、ShotGrid/AYON/Kitsu 钩子或远程资产库，在文件所在机器就地生成预览，避免浏览时传输数百 MB 的源帧。

## 能做些什么

| 能力 | 可以做什么 |
| --- | --- |
| **快速** | 一次解码输出多个目标尺寸，支持多进程并行批处理与有界扫描线内存控制 |
| **免编译部署** | C++17 + OpenImageIO 独立命令行程序，内置运行库闭包，无 Python 运行时依赖 |
| **[OCIO](docs/color-cms.md)** | 使用项目色彩配置（如 ACES 或工作室 `.ocio`），指定输入空间、Display 和 View |
| **[Cryptomatte](docs/cryptomatte.md)** | 将 Cryptomatte 的 ID 与 coverage 转成稳定配色的总览，支持跨 part EXR |
| **[Deep EXR](docs/public-deep.md)** | 在内存预算内显式展平受支持的 Deep EXR 或生成不透明度预览 |
| **[Z 深度与 AOV](docs/data-preview.md)** | 按固定范围生成灰度深度、法线、矢量与整数 ID 预览，保持序列帧映射一致 |
| **[MCP 服务](docs/mcp.md)** | 零依赖 stdio MCP 服务（`thumbgen-mcp`），让 AI 编码代理直接读取 EXR/HDR/Cryptomatte 元数据并查看 OCIO 预览图 |

PNG、JPEG、TIFF、WebP、TGA、BMP、Radiance HDR、DPX 及受支持的 PSD 合成图同样支持；保留 Alpha 透明度、EXIF 方向、多 part 和多通道选层。需要接入脚本时，直接读取逐文件的 JSONL 进度和结构化结果。

## 速度与格式支持

**快速批量生成预览，避开通用图像工具在生产级 EXR 上的常见痛点。** 使用 `FFmpeg`、`ImageMagick`、`libvips` 或 Pillow 处理生产级 EXR 时，常会遇到高光偏色、`dataWindow` 与 `displayWindow` 画布裁切错位，或无法读取多分辨率、多 part、Cryptomatte 与 Deep EXR；而按尺寸反复调用 `oiiotool` 又会重复解码大图。ThumbGen 对每张源图只解码一次，完整保留显示画布与原始比例，并严格限制内存占用。

![五工具对比：EXR、普通图片与小图批处理的耗时及输出限制](docs/assets/five-tool-overview.svg)

上图中，EXR 和普通图片每张生成小、大两张预览，小图批次每张只生成一张。预览保持原始比例，不拉伸。不同工具的色彩、滤波与压缩设置有所区别。[完整数据、输出尺寸与图片来源 →](docs/benchmarks.md)

## 看看预览效果

### Cryptomatte：看清物体分布与透明边缘

![两个场景的 Cryptomatte 缩略图，展示稳定的 ID 配色、毛发边缘与覆盖率透明度](docs/assets/features/cryptomatte.png)

将 ID 与覆盖率转成稳定配色的总览，方便检查场景中的物体与边缘；不是按名称提取单个 matte。[Cryptomatte 用法 →](docs/cryptomatte.md)

### Depth：数据通道也能直接看

![同一 EXR 的颜色预览与 Z 深度灰度预览，深度范围固定为源单位 9 到 11](docs/assets/features/depth.png)

选择 Z 通道并指定范围，生成直观的灰度预览。连续帧沿用相同范围，远近映射保持一致。[深度与数据预览 →](docs/data-preview.md)

### OpenColorIO：缩略图跟随项目色彩

![同一线性 Rec.709 EXR 在 sRGB 显示下，分别应用 Un-tone-mapped 与 ACES 1.0 SDR Video 变换](docs/assets/features/ocio.png)

使用项目 OCIO 配置，指定输入空间、Display 和 View。上图只切换显示变换，展示不同的高光与色调呈现。[色彩管理 →](docs/color-cms.md)

以上均为 ThumbGen 实际输出，使用可公开分发的 EXR 素材。[素材来源与图片设置 →](docs/public-assets.md#首页预览配图)

## 平台与格式

支持 **Windows x64** 和 **Linux x86_64（`glibc >= 2.17`）**，已在 CentOS 7.9、Rocky Linux 9 与 Ubuntu 等环境验证使用。

可读取 OpenEXR（扫描线、分块、多 part 及受支持的 Deep）、PNG、JPEG、TIFF、WebP、TGA、BMP、Radiance HDR、DPX 和受支持的 PSD 合成图，输出 JPEG、PNG 和有损 WebP。支持有界解码的布局与预算设置见[大图预览](docs/large-previews.md)。可用 `thumbgen capabilities --json` 查看当前程序的格式支持。

## MCP 服务

[![ThumbGen MCP server](https://glama.ai/mcp/servers/mogurt/ThumbGen/badges/score.svg)](https://glama.ai/mcp/servers/mogurt/ThumbGen)

ThumbGen 内置零依赖 stdio MCP 服务（`thumbgen-mcp`），提供 `inspect_image`、`render_preview` 与 `render_batch_previews` 三个工具，让 Claude Code、Cursor、Claude Desktop 等客户端直接读取 EXR / HDR / Cryptomatte / Deep EXR / PSD 元数据并查看经 OCIO 管理的 PNG 预览图。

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

完整客户端配置、工具参数与 OCIO/AOV 示例见 [MCP 配置指南](docs/mcp.md)。

## 快速开始

在已有 Python 的环境中可直接从 [PyPI](https://pypi.org/project/thumbgen-cli/) 安装预编译包（`pip install thumbgen-cli`）；在无 Python 环境部署时，从 [GitHub Releases](https://github.com/mogurt/ThumbGen/releases/latest) 下载对应平台压缩包并完整解压 `ThumbGen` 目录即可（请保留目录内的动态库）。[安装说明 →](docs/installation.md)

```sh
pip install thumbgen-cli
thumbgen convert frame.exr --output preview.jpg --size 960
thumbgen convert frame.exr --output-dir previews --size 425x260 --size 960x960
thumbgen convert frame.exr --output preview.png --background transparent
```

图片保持比例，不放大小图。默认保留已有文件并提示错误，需要覆盖时加 `--existing replace`。

多层 EXR 或项目 OCIO 色彩配置（如 `ACEScg`）：

```sh
thumbgen inspect multilayer.exr --json
thumbgen convert multilayer.exr --output beauty.jpg --channels Beauty
thumbgen convert frame.exr --output preview.jpg --ocio-config config.ocio --input-space ACEScg --display DISPLAY --view VIEW
```

数据通道、Cryptomatte 和 Deep EXR 预览：

```sh
thumbgen convert depth.exr --output depth.png --visualize depth --channels Z --data-range 0,1000
thumbgen convert crypto.exr --output crypto.png --visualize cryptomatte --channels CryptoObject
thumbgen convert deep.exr --output deep.png --deep-mode flatten
```

通道名和深度范围请按实际文件调整。Cryptomatte 生成彩色总览，不按对象名称提取 matte。

## 批量处理

把文件和输出尺寸写进任务清单，然后运行：

```sh
thumbgen batch --manifest jobs.json --json
```

每张图可以生成多个尺寸，也可以并行处理多张图。流式 JSONL 结果方便外部脚本实时跟踪进度。[公开清单示例 →](examples/public/README.zh-CN.md) · [清单协议与结果处理 →](docs/protocol.md)

## 继续了解

[快速上手](docs/getting-started.md) · [命令参考](docs/cli.md) · [色彩管理](docs/color-cms.md) · [全部指南](docs/README.md)

遇到问题，欢迎带上版本、平台、命令和可分享的小素材反馈；保密资产与项目私有色彩配置请留在本地。

## 许可证

ThumbGen 使用 [Apache-2.0](LICENSE) 许可证。第三方依赖保留各自的许可证，相关材料见 [dependencies](dependencies/)。
