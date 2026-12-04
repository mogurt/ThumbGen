import { cp, mkdir, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { dirname, basename, resolve, relative, join, sep } from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("../../", import.meta.url));
const src = join(root, "site/src");
const publicDir = join(src, "public");
await rm(src, { recursive: true, force: true });
await mkdir(publicDir, { recursive: true });

const pages = new Map();
for (const [folder, prefix, example] of [
  ["docs/en", "", "README.md"],
  ["docs", "zh/", "README.zh-CN.md"],
]) {
  for (const file of (await readdir(join(root, folder)))
    .filter((f) => f.endsWith(".md"))
    .sort()) {
    pages.set(
      folder + "/" + file,
      prefix + (file === "README.md" ? "guides.md" : file),
    );
  }
  pages.set("examples/public/" + example, prefix + "examples.md");
  await mkdir(join(src, prefix), { recursive: true });
  await writeFile(
    join(src, prefix, "index.md"),
    "---\nlayout: page\nsidebar: false\naside: false\ntitle: ThumbGen\n---\n\n<StudioHome />\n",
  );
}

for (const dir of ["assets", "performance"]) {
  await cp(join(root, "docs", dir), join(publicDir, dir), {
    recursive: true,
    filter: (p) => !p.endsWith(".md"),
  });
}
await cp(
  join(root, "resources/icons/32x32/thumbgen.png"),
  join(publicDir, "favicon.png"),
);
for (const file of await readdir(join(root, "examples/public"))) {
  if (file.endsWith(".jobs.json"))
    await cp(
      join(root, "examples/public", file),
      join(publicDir, "manifests", file),
    );
}

function rewrite(source, url) {
  if (/^(?:https?:|mailto:|#)/.test(url)) return url;
  const [path, hash] = url.split("#");
  const target = relative(root, resolve(root, dirname(source), path))
    .split(sep)
    .join("/");
  let route = pages.get(target);
  if (!route && /^docs\/(assets|performance)\//.test(target))
    route = target.slice(5);
  if (!route && target.endsWith(".jobs.json"))
    route = "manifests/" + basename(target);
  if (!route) throw new Error("Unmapped link in " + source + ": " + url);
  return "/" + route + (hash ? "#" + hash : "");
}

for (const [source, destination] of pages) {
  const markdown = (await readFile(join(root, source), "utf8")).replace(
    /\r\n/g,
    "\n",
  );
  const lines = markdown.split("\n");
  if (/^\[.* · \[/.test(lines[2])) lines.splice(2, 2);
  const staged = lines
    .join("\n")
    .replace(/\]\(([^)\s]+)\)/g, (_, url) => "](" + rewrite(source, url) + ")");
  await writeFile(join(src, destination), staged);
}
