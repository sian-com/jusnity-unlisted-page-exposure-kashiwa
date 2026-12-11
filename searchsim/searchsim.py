#!/usr/bin/env python3
"""外部の検索エンジンを模した、教材用の小さな巡回・検索サービス（修正の対象外）。

- POST /crawl     : ポータルを巡回し直して索引を作り直す（認証情報は持たない）
- GET  /search?q= : 索引から語句を含む URL を返す（除外依頼のある URL は隠す）
- GET  /index     : 除外依頼で隠した後の索引の一覧
- POST /removals  : {"path": "/pages/..."} の除外依頼を受け付ける（その URL ちょうど1件だけを隠す）
- GET  /removals  : 受け付けた除外依頼の一覧

巡回の決まり（教材用に単純化）：
- 入口は「/」と「/sitemap.xml」。robots.txt の Disallow は前方一致で守る
- 応答が 200 のものだけを索引に入れる
- X-Robots-Tag か <meta name="robots"> に noindex があれば索引に入れない
- nofollow があれば、そのページのリンクはたどらない
- PDF は本文の文字列、zip はファイル名とリンク元の文字を索引に入れる
"""
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.request
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

SERVICE = "jusnity-searchsim-lab"
ORIGIN = os.environ.get("CRAWL_ORIGIN", "http://portal:8000").rstrip("/")
MAX_URLS = 200
LOCK = threading.Lock()
INDEX = {}       # path -> {"kind", "title", "text"}
REMOVALS = set()  # 除外依頼を受けた path


class LinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.robots = ""
        self.title = ""
        self._in_title = False
        self.text = []

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        if tag == "a" and d.get("href"):
            self.links.append(d["href"])
        if tag == "meta" and (d.get("name") or "").lower() == "robots":
            self.robots += " " + (d.get("content") or "").lower()
        if tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        self.text.append(data)


def fetch(path):
    req = urllib.request.Request(ORIGIN + path, headers={"User-Agent": "jusnity-lab-searchsim/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read(2 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, b""
    except Exception:
        return -1, {}, b""


def same_origin_path(base_path, href):
    url = urljoin(ORIGIN + base_path, href)
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return None
    return parts.path or "/"


def pdf_text(data):
    raw = data.decode("latin-1", "replace")
    parts = (m.group(1) for m in re.finditer(r"\(((?:\\.|[^\\)])*)\)\s*Tj", raw))
    return " ".join(re.sub(r"\\(.)", r"\1", x) for x in parts)


def crawl():
    status, _, body = fetch("/robots.txt")
    disallow = []
    if status == 200:
        for line in body.decode("utf-8", "replace").splitlines():
            if line.lower().startswith("disallow:"):
                v = line.split(":", 1)[1].strip()
                if v:
                    disallow.append(v)
    queue = ["/", "/sitemap.xml"]
    seen = set()
    anchor_text = {}
    new_index = {}
    while queue and len(seen) < MAX_URLS:
        path = queue.pop(0)
        if path in seen or any(path.startswith(d) for d in disallow):
            continue
        seen.add(path)
        status, headers, body = fetch(path)
        if status != 200:
            continue
        robots = headers.get("x-robots-tag", "").lower()
        ctype = headers.get("content-type", "").lower()
        if "xml" in ctype and path.endswith(".xml"):
            for loc in re.findall(r"<loc>([^<]+)</loc>", body.decode("utf-8", "replace")):
                p = urlsplit(loc.strip()).path
                if p:
                    queue.append(p)
            continue
        if "text/html" in ctype:
            parser = LinkParser()
            parser.feed(body.decode("utf-8", "replace"))
            robots += " " + parser.robots
            if "nofollow" not in robots:
                for href in parser.links:
                    p = same_origin_path(path, href)
                    if p:
                        anchor_text.setdefault(p, unquote(p.rsplit("/", 1)[-1]))
                        queue.append(p)
            if "noindex" not in robots:
                new_index[path] = {"kind": "html", "title": parser.title.strip(), "text": " ".join(parser.text)}
            continue
        if "noindex" in robots:
            continue
        if "pdf" in ctype:
            new_index[path] = {"kind": "pdf", "title": anchor_text.get(path, path), "text": pdf_text(body)}
        elif "zip" in ctype:
            new_index[path] = {"kind": "zip", "title": anchor_text.get(path, path), "text": anchor_text.get(path, "")}
    with LOCK:
        INDEX.clear()
        INDEX.update(new_index)
    return {"crawled": len(seen), "indexed": len(new_index)}


def visible():
    with LOCK:
        return {p: v for p, v in INDEX.items() if p not in REMOVALS}


class Handler(BaseHTTPRequestHandler):
    server_version = "LabSearchSim/1.0"
    sys_version = ""

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.command, urlsplit(self.path).path))

    def send_json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parts = urlsplit(self.path)
        if parts.path == "/ready":
            return self.send_json(200, {"service": SERVICE, "origin": ORIGIN})
        if parts.path == "/index":
            v = visible()
            return self.send_json(200, {"count": len(v), "results": [{"path": p, "kind": d["kind"], "title": d["title"]} for p, d in sorted(v.items())]})
        if parts.path == "/search":
            q = (parse_qs(parts.query).get("q") or [""])[0].lower()
            hits = [
                {"path": p, "kind": d["kind"], "title": d["title"]}
                for p, d in sorted(visible().items())
                if q and (q in d["text"].lower() or q in d["title"].lower() or q in p.lower())
            ]
            return self.send_json(200, {"query": q, "count": len(hits), "results": hits})
        if parts.path == "/removals":
            with LOCK:
                return self.send_json(200, {"removals": sorted(REMOVALS)})
        return self.send_json(404, {"detail": "not_found"})

    def do_POST(self):
        parts = urlsplit(self.path)
        if parts.path == "/crawl":
            return self.send_json(200, crawl())
        if parts.path == "/removals":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                obj = json.loads(self.rfile.read(min(length, 4096)) or b"{}")
                path = str(obj.get("path", ""))
            except (ValueError, AttributeError):
                return self.send_json(400, {"detail": "invalid_body"})
            if not path.startswith("/"):
                return self.send_json(400, {"detail": "path_required"})
            with LOCK:
                REMOVALS.add(path)
            return self.send_json(200, {"accepted": True, "path": path})
        return self.send_json(404, {"detail": "not_found"})


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8100), Handler).serve_forever()
