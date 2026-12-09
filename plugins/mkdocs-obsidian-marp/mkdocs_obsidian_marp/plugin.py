import fnmatch
import hashlib
import logging
import os
import posixpath
import re
import shutil
import subprocess
import unicodedata
from urllib.parse import quote

from mkdocs.config import config_options
from mkdocs.plugins import BasePlugin
from mkdocs.structure.nav import (
    Section,
    _add_previous_and_next_links,
    _get_by_type,
)
from mkdocs.structure.pages import Page

log = logging.getLogger("mkdocs.plugins.obsidian_marp")

RENDERER_VERSION = "v2"

WIKILINK_EMBED_RE = re.compile(r"!\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
WIKILINK_RE = re.compile(r"(?<!!)\[\[([^\]]+)\]\]")
FENCE_BEFORE_HR_RE = re.compile(r"(^```[ \t]*\r?\n)(---[ \t]*\r?$)", re.MULTILINE)
MARP_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---", re.DOTALL)
MARP_TRUE_RE = re.compile(r"^\s*marp\s*:\s*true\s*$", re.MULTILINE | re.IGNORECASE)
TITLE_SPLIT_RE = re.compile(r"\s+[—–-]\s+", re.UNICODE)
NATURAL_SPLIT_RE = re.compile(r"(\d+)")

MARP_MERMAID_SCRIPT = """
<script src="https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js"></script>
<script>
(function () {
  async function initMarpMermaid() {
    if (!window.mermaid) return;
    window.mermaid.initialize({
      startOnLoad: false,
      securityLevel: "loose",
      theme: "default"
    });

    var codeBlocks = Array.from(document.querySelectorAll("code.language-mermaid"));
    if (!codeBlocks.length) return;

    for (var idx = 0; idx < codeBlocks.length; idx++) {
      var code = codeBlocks[idx];
      var host = code.closest("marp-pre, pre") || code.parentElement;
      if (!host) continue;

      var src = (code.textContent || "").trim();
      var box = document.createElement("div");
      box.className = "marp-mermaid-box";
      box.style.display = "flex";
      box.style.justifyContent = "center";
      box.style.alignItems = "center";
      box.style.width = "100%";
      box.style.margin = "0.4em 0";

      try {
        var result = await window.mermaid.render("marp-mermaid-" + idx + "-" + Date.now(), src);
        box.innerHTML = result.svg;
        var svg = box.querySelector("svg");
        if (svg) {
          svg.removeAttribute("height");
          svg.style.width = "100%";
          svg.style.maxWidth = "100%";
          svg.style.maxHeight = "540px";
          svg.style.height = "auto";
        }
        host.replaceWith(box);
      } catch (err) {
        console.error("Mermaid render error:", err);
      }
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initMarpMermaid);
  } else {
    initMarpMermaid();
  }
})();
</script>
"""


def _matches_any(filename, patterns):
    return any(fnmatch.fnmatch(filename, pat) for pat in patterns)


def _encode_rel_url(rel_path):
    return "/".join(quote(part, safe="") for part in rel_path.split("/"))


def _write_if_changed(path, data_bytes):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        with open(path, "rb") as f:
            if f.read() == data_bytes:
                return False
    with open(path, "wb") as f:
        f.write(data_bytes)
    return True


def _convert_obsidian_markdown(text, known_md_stems):
    def replace_embed(match):
        target = unicodedata.normalize("NFC", match.group(1).strip())
        alt = (match.group(2) or "").strip()
        encoded = quote(target, safe="/")
        return "![{}]({})".format(alt, encoded)

    def replace_wikilink(match):
        inner = match.group(1)
        # Support both [[Target|Alias]] and table-escaped [[Target\|Alias]]
        if "\\|" in inner:
            target, alias = inner.split("\\|", 1)
        elif "|" in inner:
            target, alias = inner.split("|", 1)
        else:
            target, alias = inner, inner

        target = unicodedata.normalize("NFC", target.strip())
        alias = alias.strip()

        anchor = ""
        if "#" in target:
            target_part, anchor_part = target.split("#", 1)
            target = target_part.strip()
            anchor = "#" + quote(anchor_part.strip().lower().replace(" ", "-"), safe="-")

        if target in known_md_stems:
            filename = target + ".md"
        elif target.endswith(".md"):
            filename = target
        else:
            return match.group(0)

        return "[{}]({}{})".format(alias, quote(filename, safe="/"), anchor)

    text = WIKILINK_EMBED_RE.sub(replace_embed, text)
    text = WIKILINK_RE.sub(replace_wikilink, text)
    text = FENCE_BEFORE_HR_RE.sub(r"\1\n\2", text)
    return text


def _inject_mermaid_into_marp_html(html_text):
    if "language-mermaid" not in html_text:
        return html_text
    if "</body>" in html_text:
        return html_text.replace("</body>", MARP_MERMAID_SCRIPT + "\n</body>", 1)
    return html_text + MARP_MERMAID_SCRIPT


def _natural_key(text):
    return [
        (0, int(tok)) if tok.isdigit() else (1, tok.lower())
        for tok in NATURAL_SPLIT_RE.split(text)
    ]


def _is_marp_source(abs_src_path):
    try:
        with open(abs_src_path, "r", encoding="utf-8") as f:
            head = f.read(2048)
    except OSError:
        return False
    m = MARP_FRONTMATTER_RE.match(head)
    return bool(m and MARP_TRUE_RE.search(m.group(1)))


def _presentation_title(stem, current_title=None):
    if "발표용" in stem:
        return stem
    base = current_title or stem
    return base if "발표용" in base else "{} - 발표용".format(base)


class ObsidianMarpPlugin(BasePlugin):
    config_scheme = (
        ("sync_folders", config_options.Type(list, default=[])),
        ("marp_cache_dir", config_options.Type(str, default=".cache/marp")),
        ("marp_cmd", config_options.Type(list, default=["npx", "-y", "@marp-team/marp-cli"])),
        ("convert_wikilinks", config_options.Type(bool, default=True)),
        ("slides_subdir", config_options.Type(str, default="slides")),
    )

    def __init__(self):
        super().__init__()
        self._generated_slides = []

    def _collect_source_files(self, src_dir, include_patterns, recursive):
        matched = {}
        if recursive:
            for root, dirnames, filenames in os.walk(src_dir):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for fname in filenames:
                    if fname.startswith("."):
                        continue
                    if _matches_any(fname, include_patterns):
                        abs_path = os.path.join(root, fname)
                        rel_path = unicodedata.normalize(
                            "NFC", os.path.relpath(abs_path, src_dir)
                        )
                        matched[rel_path] = abs_path
        else:
            for entry in sorted(os.listdir(src_dir)):
                if entry.startswith("."):
                    continue
                abs_path = os.path.join(src_dir, entry)
                if os.path.isfile(abs_path) and _matches_any(entry, include_patterns):
                    rel_path = unicodedata.normalize("NFC", entry)
                    matched[rel_path] = abs_path
        return matched

    def _sync_obsidian_folders(self, config):
        docs_dir = config["docs_dir"]
        convert_wikilinks = self.config["convert_wikilinks"]

        for entry in self.config["sync_folders"]:
            src_dir = os.path.expanduser(entry["source"])
            target_rel = entry["target"]
            include_patterns = entry.get(
                "include", ["*.md", "*.png", "*.jpg", "*.jpeg", "*.webp", "*.svg"]
            )
            recursive = bool(entry.get("recursive", False))

            if not os.path.isdir(src_dir):
                log.info(
                    "obsidian-marp: source folder not found (%s); using existing docs/%s",
                    src_dir,
                    target_rel,
                )
                continue

            dst_dir = os.path.join(docs_dir, target_rel)
            os.makedirs(dst_dir, exist_ok=True)

            source_files = self._collect_source_files(src_dir, include_patterns, recursive)
            known_md_stems = {
                os.path.splitext(os.path.basename(rel))[0]
                for rel in source_files
                if rel.lower().endswith(".md")
            }

            updated_count = 0
            for rel_path, abs_src in source_files.items():
                dst_path = os.path.join(dst_dir, rel_path)
                if rel_path.lower().endswith(".md"):
                    with open(abs_src, "r", encoding="utf-8") as f:
                        content = f.read()
                    if convert_wikilinks:
                        content = _convert_obsidian_markdown(content, known_md_stems)
                    if _write_if_changed(dst_path, content.encode("utf-8")):
                        updated_count += 1
                else:
                    with open(abs_src, "rb") as f:
                        data = f.read()
                    if _write_if_changed(dst_path, data):
                        updated_count += 1

            # Remove stale synced files that were deleted from source_dir
            existing_dst = self._collect_source_files(dst_dir, include_patterns, recursive)
            removed_count = 0
            for rel_path, abs_dst in existing_dst.items():
                if rel_path not in source_files:
                    os.unlink(abs_dst)
                    removed_count += 1

            if updated_count or removed_count:
                log.info(
                    "obsidian-marp: synced %s -> docs/%s (updated=%d, removed=%d)",
                    src_dir,
                    target_rel,
                    updated_count,
                    removed_count,
                )

    def on_pre_build(self, config):
        self._generated_slides = []
        self._sync_obsidian_folders(config)

    def _sort_nav_items(self, items):
        has_presentation = False
        page_flags = {}

        for item in items:
            if isinstance(item, Section):
                self._sort_nav_items(item.children)
            elif isinstance(item, Page):
                stem = os.path.splitext(os.path.basename(item.file.src_path))[0]
                is_pres = _is_marp_source(item.file.abs_src_path) or ("발표용" in stem)
                page_flags[id(item)] = (stem, is_pres)
                if is_pres:
                    has_presentation = True
                    item.title = _presentation_title(stem, item.title)

        if not has_presentation:
            return

        def sort_key(item):
            if isinstance(item, Page):
                stem, is_pres = page_flags[id(item)]
                base = TITLE_SPLIT_RE.split(stem, maxsplit=1)[0].strip()
                return (0, _natural_key(base), 1 if is_pres else 0, _natural_key(stem))
            return (1, _natural_key(getattr(item, "title", "") or ""), 0, [])

        items.sort(key=sort_key)

    def on_nav(self, nav, config, files):
        self._sort_nav_items(nav.items)
        nav.pages = _get_by_type(nav.items, Page)
        _add_previous_and_next_links(nav.pages)
        return nav

    def on_serve(self, server, config, builder):
        for entry in self.config["sync_folders"]:
            src_dir = os.path.expanduser(entry["source"])
            if not os.path.isdir(src_dir):
                continue
            include_patterns = entry.get(
                "include", ["*.md", "*.png", "*.jpg", "*.jpeg", "*.webp", "*.svg"]
            )
            for pat in include_patterns:
                server.watch(os.path.join(src_dir, pat), builder)
            log.info("obsidian-marp: watching %s", src_dir)
        return server

    def _build_marp_slide(self, abs_src_path, config):
        with open(abs_src_path, "rb") as f:
            raw_bytes = f.read()

        digest = hashlib.sha256(raw_bytes + RENDERER_VERSION.encode("utf-8")).hexdigest()[:16]
        project_root = os.path.dirname(config["config_file_path"])
        cache_dir = os.path.join(project_root, self.config["marp_cache_dir"])
        os.makedirs(cache_dir, exist_ok=True)
        cache_html = os.path.join(cache_dir, "{}.html".format(digest))

        if os.path.exists(cache_html):
            return cache_html

        tmp_html = cache_html + ".tmp"
        cmd = list(self.config["marp_cmd"]) + [
            "--html",
            "--allow-local-files",
            "--no-stdin",
            abs_src_path,
            "-o",
            tmp_html,
        ]
        log.info("obsidian-marp: rendering Marp slide for %s", os.path.basename(abs_src_path))
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            if os.path.exists(tmp_html):
                os.unlink(tmp_html)
            raise RuntimeError(
                "marp-cli failed for {}: {}\n{}".format(
                    abs_src_path, result.stdout, result.stderr
                )
            )

        with open(tmp_html, "r", encoding="utf-8") as f:
            html_text = f.read()
        html_text = _inject_mermaid_into_marp_html(html_text)
        with open(cache_html, "w", encoding="utf-8") as f:
            f.write(html_text)
        os.unlink(tmp_html)
        return cache_html

    def on_page_markdown(self, markdown, page, config, files):
        if not page.meta or not page.meta.get("marp"):
            return markdown

        abs_src_path = page.file.abs_src_path
        cache_html = self._build_marp_slide(abs_src_path, config)

        src_dir_rel = posixpath.dirname(page.file.src_path.replace(os.sep, "/"))
        stem = os.path.splitext(os.path.basename(page.file.src_path))[0]
        slides_subdir = self.config["slides_subdir"].strip("/")
        slide_rel_path = posixpath.join(src_dir_rel, slides_subdir, stem + ".html").lstrip("/")

        self._generated_slides.append((cache_html, slide_rel_path))

        page_dest_dir = posixpath.dirname(page.file.dest_path.replace(os.sep, "/"))
        rel_href = posixpath.relpath(slide_rel_path, page_dest_dir or ".")
        encoded_href = _encode_rel_url(rel_href)

        title = _presentation_title(stem, page.title)
        page.title = title
        return (
            "# {title}\n\n"
            '<div style="position:relative;width:100%;padding-top:56.25%;'
            'border:1px solid #d0d7de;border-radius:8px;overflow:hidden;'
            'box-shadow:0 2px 8px rgba(0,0,0,0.08);background:#fff;">\n'
            '  <iframe src="{href}" title="{title}" allowfullscreen '
            'style="position:absolute;top:0;left:0;width:100%;height:100%;border:0;"></iframe>\n'
            "</div>\n\n"
            '<p style="margin-top:0.75rem;display:flex;justify-content:space-between;'
            'align-items:center;flex-wrap:wrap;gap:0.5rem;font-size:0.85rem;color:#57606a;">\n'
            "  <span>키보드 <code>←</code> / <code>→</code>로 슬라이드 이동, <code>f</code>로 전체화면 전환</span>\n"
            '  <a href="{href}" target="_blank" rel="noopener">새 탭에서 슬라이드 열기 ↗</a>\n'
            "</p>\n"
        ).format(title=title, href=encoded_href)

    def on_post_build(self, config):
        site_dir = config["site_dir"]
        for cache_html, slide_rel_path in self._generated_slides:
            dst_path = os.path.join(site_dir, slide_rel_path.replace("/", os.sep))
            os.makedirs(os.path.dirname(dst_path), exist_ok=True)
            shutil.copy2(cache_html, dst_path)

