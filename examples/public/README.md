# Batch manifest examples

[简体中文](README.zh-CN.md) · [Home](../../README.md)

These manifests demonstrate multi-size thumbnails, frame sequences, AOV data channels and Cryptomatte overviews. Replace `input` with your own files and adjust the `outputs` paths before running; relative paths are resolved against the manifest's directory.

| Manifest | Use case |
| --- | --- |
| [colour.jobs.json](colour.jobs.json) | Two preview sizes from a single source image |
| [sequence.jobs.json](sequence.jobs.json) | Consistent layer selection across an image sequence |
| [data.jobs.json](data.jobs.json) | Depth, normal, vector and integer ID previews |
| [cryptomatte.jobs.json](cryptomatte.jobs.json) | Stable-color overview of a full Cryptomatte family |

```sh
thumbgen batch --manifest examples/public/colour.jobs.json --json
```

Existing output targets raise an error by default. Set `defaults.existing` to `skip` or `replace` for reruns; see [files and reruns](../../docs/en/files.md).

If a channel name differs in your EXR, inspect it first with `thumbgen inspect INPUT --json`. Publicly redistributable test EXRs are listed in [sample images](../../docs/en/public-assets.md), and full manifest fields are documented in [batch processing](../../docs/en/protocol.md).
