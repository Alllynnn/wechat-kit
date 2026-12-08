"""公众号文章正文提取与 Markdown 导出 — 支持 mp.weixin.qq.com 文章与图文贴"""

from __future__ import annotations

import datetime
import html as html_lib
import os
import re
import sys
import urllib.error
import urllib.request
from html.parser import HTMLParser

import click

from ..output.formatter import output_json, output_text

_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class _ArticleHTMLToMarkdown(HTMLParser):
    """Lightweight zero-dependency HTML -> clean Markdown converter for WeChat articles."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._images: list[str] = []
        self._skip_depth = 0
        self._in_pre = False
        self._link_stack: list[str] = []

    def handle_starttag(self, tag: str, attrs):
        tag = tag.lower()
        attr_map = dict(attrs)
        if tag in ("script", "style", "noscript", "svg"):
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        if tag in ("h1", "h2", "h3", "h4"):
            level = int(tag[1])
            self._parts.append(f"\n\n{'#' * level} ")
        elif tag in ("p", "section", "div", "blockquote"):
            if tag == "blockquote":
                self._parts.append("\n\n> ")
            else:
                self._parts.append("\n")
        elif tag == "br":
            self._parts.append("\n")
        elif tag == "li":
            self._parts.append("\n- ")
        elif tag == "pre":
            self._in_pre = True
            self._parts.append("\n```\n")
        elif tag == "code" and not self._in_pre:
            self._parts.append("`")
        elif tag == "img":
            src = (attr_map.get("data-src") or attr_map.get("src") or "").strip()
            if src and src.startswith("http"):
                self._images.append(src)
                self._parts.append(f"\n![]({src})\n")
        elif tag == "a":
            href = (attr_map.get("href") or "").strip()
            self._link_stack.append(href)

    def handle_endtag(self, tag: str):
        tag = tag.lower()
        if tag in ("script", "style", "noscript", "svg"):
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return

        if tag in ("h1", "h2", "h3", "h4", "p", "blockquote"):
            self._parts.append("\n")
        elif tag == "pre":
            self._in_pre = False
            self._parts.append("\n```\n")
        elif tag == "code" and not self._in_pre:
            self._parts.append("`")
        elif tag == "a" and self._link_stack:
            href = self._link_stack.pop()
            if href and href.startswith("http"):
                self._parts.append(f" ({href})")

    def handle_data(self, data: str):
        if self._skip_depth > 0:
            return
        if self._in_pre:
            self._parts.append(data)
        else:
            cleaned = re.sub(r"[ \t\r\f\v]+", " ", data)
            if cleaned.strip():
                self._parts.append(cleaned)

    def result(self) -> tuple[str, list[str]]:
        raw = "".join(self._parts)
        lines = [line.rstrip() for line in raw.splitlines()]
        compact: list[str] = []
        blank_run = 0
        for line in lines:
            if not line.strip():
                blank_run += 1
                if blank_run <= 1 and compact:
                    compact.append("")
            else:
                blank_run = 0
                compact.append(line)
        return "\n".join(compact).strip(), self._images


def _unescape_js_decode(val: str) -> str:
    val = (
        val.replace("\\x26amp;", "&")
        .replace("\\x26lt;", "<")
        .replace("\\x26gt;", ">")
        .replace("\\x26quot;", '"')
        .replace("\\x26#39;", "'")
        .replace("\\x0a", "\n")
        .replace("\\x0d", "")
        .replace("\\'", "'")
        .replace('\\"', '"')
    )
    return html_lib.unescape(val).strip()


def _extract_div_by_id(html: str, div_id: str) -> str:
    m = re.search(rf'<div\b[^>]*\bid=["\']{re.escape(div_id)}["\'][^>]*>', html, re.I)
    if not m:
        return ""
    pos = m.end()
    depth = 1
    token_re = re.compile(r"<(/?)div\b[^>]*>", re.I)
    for tm in token_re.finditer(html, pos):
        if tm.group(1) == "/":
            depth -= 1
            if depth == 0:
                return html[pos : tm.start()]
        else:
            depth += 1
    return html[pos:]


def parse_wechat_article_html(html: str, url: str = "") -> dict:
    """解析 mp.weixin.qq.com HTML 页面为结构化元数据与 Markdown 正文。"""
    if "wappoc_appmsgcaptcha" in html or ("环境异常" in html and "完成验证" in html):
        raise RuntimeError(
            "微信公众平台触发了访问验证（CAPTCHA / 环境异常）。"
            "请勿绕过验证，建议在浏览器打开该链接完成人工查看。"
        )

    def _first(patterns: list[str]) -> str:
        for pat in patterns:
            m = re.search(pat, html, re.S | re.I)
            if m and m.group(1).strip():
                return html_lib.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip()
        return ""

    title = _first(
        [
            r'id=["\']activity-name["\'][^>]*>(.*?)</h1>',
            r'<meta\s+property=["\']og:title["\']\s+content=["\']([^"\']+)["\']',
            r'var\s+msg_title\s*=\s*[\'"]([^\'"]+)[\'"]',
        ]
    )
    account = _first(
        [
            r'id=["\']js_name["\'][^>]*>(.*?)</a>',
            r'var\s+nickname\s*=\s*htmlDecode\(["\']([^"\']+)["\']\)',
            r'nick_name\s*:\s*(?:JsDecode\()?[\'"]([^\'"]+)[\'"]\)?',
        ]
    )
    author = _first(
        [
            r'<meta\s+name=["\']author["\']\s+content=["\']([^"\']+)["\']',
            r'author\s*:\s*(?:JsDecode\()?[\'"]([^\'"]+)[\'"]\)?',
        ]
    )
    digest = _first(
        [
            r'<meta\s+property=["\']og:description["\']\s+content=["\']([^"\']+)["\']',
            r'var\s+msg_desc\s*=\s*htmlDecode\(["\']([^"\']+)["\']\)',
        ]
    )

    pub_ts = 0
    m_ct = re.search(r'\bvar\s+ct\s*=\s*["\']?(\d{9,11})["\']?', html) or re.search(
        r'create_time\s*:\s*JsDecode\([\'"]([^\'"]+)[\'"]\)', html
    )
    if m_ct:
        raw_ct = m_ct.group(1).strip()
        if raw_ct.isdigit():
            pub_ts = int(raw_ct)

    content_html = _extract_div_by_id(html, "js_content")
    markdown = ""
    images: list[str] = []

    if content_html.strip():
        conv = _ArticleHTMLToMarkdown()
        conv.feed(content_html)
        markdown, images = conv.result()

    if not markdown:
        m_cne = re.search(
            r"content_noencode\s*:\s*(?:JsDecode\()?'((?:\\.|[^'])*)'\)?",
            html,
            re.S,
        )
        if m_cne:
            markdown = _unescape_js_decode(m_cne.group(1))
        for pic_m in re.finditer(
            r"cdn_url\s*:\s*(?:JsDecode\()?'(https?://[^']+)'\)?",
            html,
        ):
            u = _unescape_js_decode(pic_m.group(1))
            if u not in images:
                images.append(u)

    pub_time_str = (
        datetime.datetime.fromtimestamp(pub_ts).strftime("%Y-%m-%d %H:%M:%S")
        if pub_ts
        else ""
    )

    return {
        "title": title,
        "account_name": account,
        "author": author,
        "digest": digest,
        "publish_timestamp": pub_ts,
        "publish_time": pub_time_str,
        "url": url,
        "image_count": len(images),
        "images": images,
        "content_markdown": markdown,
    }


def fetch_wechat_article(url: str, timeout: float = 20.0) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            html = resp.read().decode("utf-8", errors="replace")
            final_url = resp.geturl()
    except urllib.error.URLError as exc:
        raise RuntimeError(f"抓取公众号文章失败: {exc}") from exc
    return parse_wechat_article_html(html, url=final_url or url)


def format_article_markdown(art: dict) -> str:
    lines = [f"# {art['title'] or '无标题'}", ""]
    meta = []
    if art["account_name"]:
        meta.append(f"- 公众号：{art['account_name']}")
    if art["author"]:
        meta.append(f"- 作者：{art['author']}")
    if art["publish_time"]:
        meta.append(f"- 发布时间：{art['publish_time']}")
    if art["url"]:
        meta.append(f"- 原文链接：{art['url']}")
    if meta:
        lines.extend(meta)
        lines.append("")
        lines.append("---")
        lines.append("")
    lines.append(art["content_markdown"] or art["digest"] or "")
    return "\n".join(lines).strip() + "\n"


@click.command("biz-read")
@click.argument("url")
@click.option("--save", "save_path", default=None, help="将文章保存为指定 Markdown 文件路径")
@click.option("--format", "fmt", type=click.Choice(["json", "markdown"]), default="json")
def biz_read(url, save_path, fmt):
    """抓取指定公众号文章（mp.weixin.qq.com）的正文与图片，支持导出 Markdown。"""
    try:
        art = fetch_wechat_article(url)
    except RuntimeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)

    md_text = format_article_markdown(art)
    if save_path:
        abs_path = os.path.abspath(os.path.expanduser(save_path))
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        with open(abs_path, "w", encoding="utf-8") as f:
            f.write(md_text)
        art["saved_to"] = abs_path

    if fmt == "markdown":
        output_text(md_text)
    else:
        output_json(art)
