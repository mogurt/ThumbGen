<script setup>
import { computed, ref, watch } from "vue";
import { withBase } from "vitepress";
import provenance from "../../../docs/assets/features/sources.json";

const props = defineProps({ zh: Boolean });
const t = (en, cn) => (props.zh ? cn : en);
const modes = [
  {
    image: "ocio",
    label: "OCIO",
    pair: ["ocio-untonemapped", "ocio-aces"],
    pass: ["Un-tone-mapped", "ACES 1.0 - SDR Video"],
  },
  {
    image: "cryptomatte",
    label: "Cryptomatte",
    pair: ["crypto-room", "crypto-bunny"],
    pass: ["uCryptoWildcard", "uCryptoAsset"],
  },
  {
    image: "depth",
    label: "Z-depth",
    pair: ["depth-colour", "depth-z"],
    pass: ["RGB", "Z [9.0..11.0]"],
  },
];
const mode = ref(0);
const side = ref(1);
const active = computed(() => modes[mode.value]);
const preview = computed(() =>
  provenance.previews.find((p) => p.name === active.value.pair[side.value]),
);
const command = computed(() =>
  [
    "thumbgen",
    "convert",
    preview.value.source,
    "--output",
    preview.value.name + ".png",
    ...preview.value.options,
    "--existing",
    "replace",
    "--json",
  ]
    .map((v) => (/\s/.test(v) ? '"' + v + '"' : v))
    .join(" "),
);
const message = ref("");
watch(command, () => {
  message.value = "";
});
async function copy() {
  try {
    await navigator.clipboard.writeText(command.value);
    message.value = t("Copied", "已复制");
  } catch {
    message.value = t("Select text to copy", "请选择命令复制");
  }
}
function art(item, b) {
  // render_features.py lays two 690×390 panels at (20,50) and (730,50).
  const height = item.image === "depth" ? 534 : 482;
  return {
    backgroundImage:
      "url(" + withBase("/assets/features/" + item.image + ".png") + ")",
    backgroundSize: (1440 / 690) * 100 + "% " + (height / 390) * 100 + "%",
    backgroundPosition:
      ((b ? 730 : 20) / 750) * 100 + "% " + (50 / (height - 390)) * 100 + "%",
  };
}
const variants = computed(() =>
  mode.value === 0
    ? active.value.pass
    : mode.value === 1
      ? [
          t("Scene ID overview", "场景 ID 总览"),
          t("Fine edges & coverage", "细节边缘与覆盖率"),
        ]
      : [t("Color preview", "彩色预览"), t("Fixed-range Z", "固定范围 Z")],
);
</script>
<template>
  <section
    class="instrument"
    :aria-label="t('EXR pass inspector', 'EXR 通道检查器')"
  >
    <div class="instrument-head">
      <span><i class="signal"></i>{{ t("Pass inspector", "通道检查器") }}</span
      ><small>EXR / PNG</small>
    </div>
    <div class="screen">
      <div
        class="frame"
        role="img"
        :aria-label="variants[side]"
        :style="art(active, side)"
      ></div>
      <span class="frame-id"
        >{{ side ? "B" : "A" }} <b>/</b> {{ active.pass[side] }}</span
      >
    </div>
    <div class="filmstrip">
      <button
        v-for="(item, i) in modes"
        :key="item.image"
        :aria-pressed="mode === i"
        @click="
          mode = i;
          side = 1;
        "
      >
        <span class="swatch" :style="art(item, 1)"></span>{{ item.label }}
      </button>
    </div>
    <div class="controls">
      <button
        v-for="(variant, i) in variants"
        :key="i"
        :aria-pressed="side === i"
        @click="side = i"
      >
        <b>{{ i ? "B" : "A" }}</b> {{ variant }}
      </button>
    </div>
    <div class="metadata">
      {{ preview.source }}
      <span
        >·
        {{
          mode === 1
            ? t("coverage alpha", "覆盖率透明度")
            : t("black background", "黑色背景")
        }}
        · {{ t("fit 800 px", "等比缩放至 800 px") }}</span
      >
    </div>
    <details class="command">
      <summary>
        {{ t("Conversion command", "转换命令") }} <span>CLI</span>
      </summary>
      <code>{{ command }}</code><button @click="copy">
        {{ message || t("Copy command", "复制命令") }}
      </button>
    </details>
  </section>
</template>
