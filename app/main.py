#!/usr/bin/env python3
"""教材用の小さなお知らせポータル（架空）。

ページには「公開」と「限定公開」がある。限定公開は特定の事業者グループ向けのページ。
このブランチ（main）は、限定公開を「URL を知らない人は来ない」という前提だけで扱う脆弱な構成。
"""
import hashlib
import html
import json
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit

import psycopg

from seed_files import seed_attachments

SERVICE = "jusnity-unlisted-portal-lab"
VARIANT = "vulnerable-main"
DSN = os.environ["DATABASE_URL"]
MAX_UPLOAD = 5 * 1024 * 1024
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
SLUG_RE = re.compile(r"^/pages/([a-z0-9-]{1,64})$")
FILE_RE = re.compile(r"^/files/(\d{1,9})/([^/]{1,200})$")
UPLOAD_RE = re.compile(r"^/admin/api/pages/([a-z0-9-]{1,64})/attachments$")


def connect():
    return psycopg.connect(DSN, autocommit=True)


def digest(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def content_type_for(name):
    low = name.lower()
    if low.endswith(".pdf"):
        return "application/pdf"
    if low.endswith(".zip"):
        return "application/zip"
    return "application/octet-stream"


def publish_attachment(conn, slug, filename, data):
    """掲載処理。main では中身を確かめずにそのまま保存する。"""
    page = conn.execute("SELECT page_id FROM portal_pages WHERE slug = %s", (slug,)).fetchone()
    if not page:
        return {"ok": False, "status": 404, "detail": "page_not_found"}
    att_id = conn.execute(
        "INSERT INTO page_attachments (page_id, filename, content_type, data) VALUES (%s, %s, %s, %s) RETURNING attachment_id",
        (page[0], filename, content_type_for(filename), data),
    ).fetchone()[0]
    return {"ok": True, "attachment_id": att_id, "url": f"/files/{att_id}/{quote(filename)}"}


def seed():
    for _ in range(60):
        try:
            with connect() as conn:
                with conn.transaction():
                    conn.execute("SELECT pg_advisory_xact_lock(15301)")
                    if conn.execute("SELECT count(*) FROM page_attachments").fetchone()[0] > 0:
                        return
                    for slug, name, data in seed_attachments():
                        r = publish_attachment(conn, slug, name, data)
                        print(f"seed: {slug}/{name} -> {r.get('detail') or 'published'}", file=sys.stderr, flush=True)
            return
        except psycopg.OperationalError:
            time.sleep(1)
    raise SystemExit("database not reachable")


def page_html(title, body_html, robots_meta=""):
    return (
        "<!doctype html><html lang=\"ja\"><head><meta charset=\"utf-8\">"
        f"{robots_meta}<title>{html.escape(title)}</title></head><body>"
        f"{body_html}<p><a href=\"/\">トップへ戻る</a></p></body></html>"
    )


class Handler(BaseHTTPRequestHandler):
    server_version = "LabPortal/1.0"
    sys_version = ""

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.command, urlsplit(self.path).path))

    # ---- 応答の共通処理 ----
    def send(self, status, body, ctype="text/html; charset=utf-8", headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, obj, headers=None):
        self.send(status, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8", headers)

    def referrer_host(self):
        ref = self.headers.get("Referer", "")
        try:
            host = urlsplit(ref).hostname
        except ValueError:
            host = None
        return host[:255] if host else None

    def bearer(self):
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and len(auth) < 300:
            return auth[7:].strip()
        return None

    # ---- GET ----
    def do_GET(self):
        path = urlsplit(self.path).path
        try:
            if path == "/ready":
                return self.ready()
            if path == "/":
                return self.top()
            if path == "/robots.txt":
                return self.send(200, "User-agent: *\nAllow: /\nSitemap: /sitemap.xml\n", "text/plain; charset=utf-8")
            if path == "/sitemap.xml":
                return self.sitemap()
            m = SLUG_RE.match(path)
            if m:
                return self.page(m.group(1))
            m = FILE_RE.match(path)
            if m:
                return self.file(int(m.group(1)), unquote(m.group(2)))
            return self.send(404, page_html("見つかりません", "<h1>見つかりません</h1>"))
        except psycopg.Error as e:
            print(f"db error: {type(e).__name__}", file=sys.stderr, flush=True)
            return self.send_json(500, {"detail": "internal_error"})

    def ready(self):
        with connect() as conn:
            n_pages = conn.execute("SELECT count(*) FROM portal_pages").fetchone()[0]
            n_atts = conn.execute("SELECT count(*) FROM page_attachments").fetchone()[0]
        self.send_json(200, {"service": SERVICE, "variant": VARIANT, "pages": n_pages, "attachments": n_atts})

    def top(self):
        with connect() as conn:
            rows = conn.execute(
                "SELECT slug, title FROM portal_pages WHERE published AND visibility = 'public' ORDER BY page_id"
            ).fetchall()
        items = "".join(f"<li><a href=\"/pages/{html.escape(s)}\">{html.escape(t)}</a></li>" for s, t in rows)
        self.send(200, page_html("サンプル市 お知らせポータル（教材）", f"<h1>サンプル市 お知らせポータル（教材）</h1><ul>{items}</ul>"))

    def sitemap(self):
        # CMS の既定動作：公開状態のページをすべてサイトマップに載せる（限定公開も含む）
        with connect() as conn:
            rows = conn.execute("SELECT slug FROM portal_pages WHERE published ORDER BY page_id").fetchall()
        host = self.headers.get("Host", "127.0.0.1")
        locs = "".join(f"<url><loc>http://{html.escape(host)}/pages/{html.escape(s)}</loc></url>" for (s,) in rows)
        body = f"<?xml version=\"1.0\" encoding=\"UTF-8\"?><urlset xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\">{locs}</urlset>"
        self.send(200, body, "application/xml; charset=utf-8")

    def page(self, slug):
        with connect() as conn:
            page = conn.execute(
                "SELECT page_id, title, body, visibility FROM portal_pages WHERE slug = %s AND published", (slug,)
            ).fetchone()
            if not page:
                return self.send(404, page_html("見つかりません", "<h1>見つかりません</h1>"))
            page_id, title, body, visibility = page
            # 限定公開＝「URL を知っている人だけが見る」前提。誰が来ても同じ中身を返す
            atts = conn.execute(
                "SELECT attachment_id, filename FROM page_attachments WHERE page_id = %s ORDER BY attachment_id", (page_id,)
            ).fetchall()
            # アクセス記録はページの表示だけ。添付ファイルの取得は記録しない
            conn.execute(
                "INSERT INTO page_access_logs (request_path, actor_ref, decision, status_code, referrer_host) "
                "VALUES (%s, NULL, 'served', 200, %s)",
                (f"/pages/{slug}", self.referrer_host()),
            )
        label = "<p>限定公開（URL を知っている事業者向け）</p>" if visibility == "limited" else ""
        links = "".join(
            f"<li><a href=\"/files/{i}/{quote(n)}\">{html.escape(n)}</a></li>" for i, n in atts
        )
        self.send(200, page_html(title, f"<h1>{html.escape(title)}</h1>{label}<p>{html.escape(body)}</p><ul>{links}</ul>"))

    def file(self, att_id, filename):
        with connect() as conn:
            row = conn.execute(
                "SELECT filename, content_type, data FROM page_attachments WHERE attachment_id = %s", (att_id,)
            ).fetchone()
        if not row or row[0] != filename:
            return self.send(404, page_html("見つかりません", "<h1>見つかりません</h1>"))
        # 添付ファイルは載っているページの公開範囲を見ずに、そのまま返す
        self.send(200, bytes(row[2]), row[1], {"Content-Disposition": f"attachment; filename=\"{row[0]}\""})

    # ---- POST（職員の掲載 API）----
    def do_POST(self):
        parts = urlsplit(self.path)
        m = UPLOAD_RE.match(parts.path)
        if not m:
            return self.send_json(404, {"detail": "not_found"})
        try:
            token = self.bearer()
            with connect() as conn:
                staff = None
                if token:
                    staff = conn.execute(
                        "SELECT staff_ref FROM staff_accounts WHERE token_sha256 = %s", (digest(token),)
                    ).fetchone()
                if not staff:
                    return self.send_json(401, {"detail": "authentication_required"}, {"WWW-Authenticate": "Bearer"})
                filename = (parse_qs(parts.query).get("filename") or [""])[0]
                if not SAFE_NAME.match(filename):
                    return self.send_json(400, {"detail": "invalid_filename"})
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0 or length > MAX_UPLOAD:
                    return self.send_json(413, {"detail": "invalid_size"})
                data = self.rfile.read(length)
                r = publish_attachment(conn, m.group(1), filename, data)
            if not r["ok"]:
                return self.send_json(r["status"], {"detail": r["detail"]})
            return self.send_json(201, {"attachment_id": r["attachment_id"], "url": r["url"]})
        except (ValueError, psycopg.Error) as e:
            print(f"upload error: {type(e).__name__}", file=sys.stderr, flush=True)
            return self.send_json(500, {"detail": "internal_error"})


if __name__ == "__main__":
    seed()
    ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
