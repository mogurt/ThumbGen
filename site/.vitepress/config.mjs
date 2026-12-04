import { defineConfig } from "vitepress";
import { readFileSync } from "node:fs";

function navigation(zh) {
  const prefix = zh ? "/zh/" : "/";
  const index = readFileSync(
    new URL(
      zh ? "../../docs/README.md" : "../../docs/en/README.md",
      import.meta.url,
    ),
    "utf8",
  );
  const items = [...index.matchAll(/^\| \[([^\]]+)\]\(([^)]+)\.md\)/gm)].map(
    ([, text, path]) => ({ text, link: prefix + path }),
  );
  const entry = (text, path) => ({ text, link: prefix + path });
  return {
    nav: [
      entry(zh ? "文档" : "Guides", "guides"),
      entry(zh ? "性能对比" : "Benchmarks", "benchmarks"),
    ],
    sidebar: [
      { text: zh ? "入门与命令" : "Getting started", items: items.slice(0, 4) },
      { text: zh ? "图层与色彩" : "Layers & color", items: items.slice(4, 9) },
      {
        text: zh ? "管线集成" : "Pipeline integration",
        items: [
          ...items.slice(9),
          entry(zh ? "清单示例" : "Manifest examples", "examples"),
        ],
      },
    ],
    ...(zh && {
      outline: { label: "本页目录" },
      docFooter: { prev: "上一页", next: "下一页" },
      sidebarMenuLabel: "目录",
      returnToTopLabel: "返回顶部",
      darkModeSwitchLabel: "外观",
    }),
  };
}

const description =
  "Portable OpenEXR thumbnail generation for VFX pipelines with OCIO views, Cryptomatte coverage and fixed-range depth.";
export default defineConfig({
  title: "ThumbGen",
  description,
  srcDir: "src",
  outDir: "dist",
  base: "/ThumbGen/",
  cleanUrls: true,
  appearance: { initialValue: "dark" },
  sitemap: { hostname: "https://mogurt.github.io/ThumbGen/" },
  head: [
    ["link", { rel: "icon", href: "/ThumbGen/favicon.png" }],
    [
      "meta",
      { property: "og:title", content: "ThumbGen | OpenEXR preview tools" },
    ],
    ["meta", { property: "og:description", content: description }],
    [
      "meta",
      {
        property: "og:image",
        content:
          "https://mogurt.github.io/ThumbGen/assets/branding/social-preview.png",
      },
    ],
    ["meta", { name: "twitter:card", content: "summary_large_image" }],
  ],
  locales: {
    root: { label: "English", lang: "en", themeConfig: navigation(false) },
    zh: {
      label: "简体中文",
      lang: "zh-CN",
      description: "面向视效管线的便携式 OpenEXR 缩略图工具。",
      themeConfig: navigation(true),
    },
  },
  themeConfig: {
    logo: "/favicon.png",
    socialLinks: [
      { icon: "github", link: "https://github.com/mogurt/ThumbGen" },
    ],
    search: {
      provider: "local",
      options: {
        locales: {
          zh: {
            translations: {
              button: { buttonText: "搜索", buttonAriaLabel: "搜索文档" },
              modal: {
                displayDetails: "显示详情",
                resetButtonTitle: "清除搜索",
                backButtonTitle: "返回",
                noResultsText: "未找到相关结果",
                footer: {
                  selectText: "选择",
                  navigateText: "切换",
                  closeText: "关闭",
                },
              },
            },
          },
        },
      },
    },
  },
});
