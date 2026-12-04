<script setup>
import { computed } from "vue";
import { useData, withBase } from "vitepress";
import DefaultTheme from "vitepress/theme";

const { page, lang } = useData();
const chinese = computed(() => lang.value.startsWith("zh"));
const counterpart = computed(() => {
  const path = page.value.relativePath
    .replace(/^zh\//, "")
    .replace(/index\.md$/, "")
    .replace(/\.md$/, "");
  return withBase((chinese.value ? "/" : "/zh/") + path);
});
</script>
<template>
  <DefaultTheme.Layout>
    <template #nav-bar-content-after
      ><a
        v-if="!page.isNotFound"
        class="language-link"
        :href="counterpart"
        :lang="chinese ? 'en' : 'zh-CN'"
        >{{ chinese ? "English" : "简体中文" }}</a
      ></template
    >
  </DefaultTheme.Layout>
</template>
