<script setup>
import { computed, ref } from "vue";
import { useData, withBase } from "vitepress";
import Inspector from "./Inspector.vue";
import benchmarkEN from "../../../docs/en/benchmarks.md?raw";
import benchmarkZH from "../../../docs/benchmarks.md?raw";

const { lang } = useData();
const zh = computed(() => lang.value.startsWith("zh"));
const t = (en, cn) => (zh.value ? cn : en);
const link = (path) => withBase((zh.value ? "/zh/" : "/") + path);
const features = computed(() => [
  [
    "large-previews",
    t("Multi-size decoding", "多尺寸解码"),
    t(
      "Decode once per image. Distribute frames across a worker pool with bounded scanline memory.",
      "每张图片只解码一次。多进程并行处理帧，扫描线解码限制内存用量。",
    ),
  ],
  [
    "color-cms",
    t("OCIO / ACES views", "OCIO / ACES 视图"),
    t(
      "Carry the project input space, display and view into every color preview.",
      "按项目的输入色彩空间、显示设备和视图生成预览。",
    ),
  ],
  [
    "cryptomatte",
    "Cryptomatte",
    t(
      "Inspect ID families and subpixel coverage across multipart EXRs.",
      "查看多 part EXR 中的 ID 系列与亚像素覆盖率。",
    ),
  ],
  [
    "public-deep",
    "Deep EXR",
    t(
      "Flatten supported deep samples or preview opacity within a memory budget.",
      "在内存预算内展平支持的深度样本，或生成不透明度预览。",
    ),
  ],
  [
    "selection",
    t("Sequence selection", "序列选层"),
    t(
      "Lock an AOV across frames and hold the Z-depth range steady.",
      "跨帧锁定 AOV，并沿用固定的 Z 深度范围。",
    ),
  ],
  [
    "cli",
    t("Asset ingestion", "素材入库"),
    t(
      "Index PSD merged composites, textures and HDR environments alongside renders.",
      "为 PSD 合成图、贴图、HDR 环境图和渲染帧建立预览索引。",
    ),
  ],
  [
    "protocol",
    t("Streaming batches", "流式批处理"),
    t(
      "Read per-file JSONL results as previews finish on the farm.",
      "每个预览完成后，即可在农场管线中读取对应的 JSONL 结果。",
    ),
  ],
]);
const rows = computed(() =>
  t(benchmarkEN, benchmarkZH)
    .split("\n")
    .filter((l) => /^\|.*\| [14] × [14] \|/.test(l))
    .map((l) =>
      l
        .trim()
        .slice(1, -1)
        .split("|")
        .map((c) => c.trim()),
    ),
);
const selected = ref(4);
const row = computed(() => rows.value[selected.value]);
const names = ["ThumbGen", "libvips linear", "FFmpeg", "ImageMagick", "Pillow"];
const max = computed(() =>
  Math.max(...row.value.slice(2).map((v) => parseFloat(v) || 0)),
);
</script>
<template>
  <main class="studio">
    <div class="hero">
      <header class="thesis">
        <p class="eyebrow">
          <i class="signal"></i>
          {{ t("OpenEXR preview engine", "OpenEXR 预览引擎") }}
        </p>
        <h1>
          {{ t("One frame.", "一帧图像，") }}<br /><em>{{
            t("Every pass.", "逐层呈现。")
          }}</em>
        </h1>
        <p class="intro">
          {{
            t(
              "Turn production renders into color-managed thumbnails. Inspect layers, depth and coverage with a portable C++ command-line tool.",
              "用便携式 C++ 命令行工具将制作级渲染帧转换为色彩管理缩略图，查看图层、深度与覆盖率。",
            )
          }}
        </p>
        <div class="actions">
          <a
            class="download"
            href="https://github.com/mogurt/ThumbGen/releases/latest"
            >↓ &nbsp; {{ t("Download latest release", "下载最新版本") }}</a
          ><a :href="link('getting-started')"
            >{{ t("Quick start", "快速开始") }} →</a
          >
        </div>
        <p class="platform">
          pip install thumbgen-cli<br />Windows x64 · Linux x86_64 · glibc ≥ 2.17
        </p>
      </header>
      <Inspector :zh="zh" />
    </div>
    <section class="section">
      <div class="section-title">
        <h2>{{ t("Pipeline capabilities", "制作管线能力") }}</h2>
        <a :href="link('guides')">{{ t("All guides", "全部指南") }} ↗</a>
      </div>
      <div class="matrix">
        <a
          v-for="[path, name, detail] in features"
          :key="path"
          :href="link(path)"
          ><strong>{{ name }}</strong
          ><span>{{ detail }}</span
          ><i>↗</i></a
        >
      </div>
    </section>
    <section class="section bench">
      <div>
        <p class="eyebrow">i7-13700K / Windows</p>
        <h2>{{ t("On the clock", "实测耗时") }}</h2>
        <p>
          {{
            t(
              "Four CPU cores. Five-round medians in seconds. Shorter bars indicate faster runs.",
              "四个 CPU 核心，五轮运行取耗时中位数，单位为秒。条形越短，运行越快。",
            )
          }}
        </p>
        <a :href="link('benchmarks')"
          >{{ t("Measurements & conditions", "完整数据与测试条件") }} ↗</a
        >
      </div>
      <div class="plot">
        <label for="workload">{{ t("Workload", "测试任务") }}</label
        ><select id="workload" v-model="selected">
          <option v-for="(r, i) in rows" :key="i" :value="i">
            {{ r[0] }} · {{ r[1] }}
          </option>
        </select>
        <div v-for="(name, i) in names" :key="name" class="bar-row">
          <span>{{ name }}</span>
          <div>
            <i
              :style="{
                width: ((parseFloat(row[i + 2]) || 0) / max) * 100 + '%',
              }"
            ></i>
          </div>
          <b>{{ row[i + 2] }}</b>
        </div>
        <p v-if="selected === 4 || selected === 5">
          *
          {{
            t(
              "6/7 · multiresolution EXR unreadable. † libvips highlight color issue.",
              "6/7 · 多分辨率 EXR 无法读取。† libvips 高光偏色。",
            )
          }}
        </p>
        <p v-if="selected === 6">
          †
          {{
            t("Beachball canvas mismatch.", "Beachball 输出画布尺寸不一致。")
          }}
        </p>
        <p>
          {{
            t(
              "Color, filtering and compression settings vary by tool.",
              "各工具的色彩、滤波和压缩设置存在差异。",
            )
          }}
        </p>
      </div>
    </section>
    <footer class="section foot">
      <h2>{{ t("Run your first batch", "运行首个批次") }}</h2>
      <a :href="link('examples')">{{ t("Manifest examples", "清单示例") }} ↗</a
      ><a :href="link('cli')">{{ t("CLI reference", "命令参考") }} ↗</a>
    </footer>
  </main>
</template>
