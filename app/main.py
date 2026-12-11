#!/usr/bin/env python3
"""教材用の小さなお知らせポータル（架空）。

ページには「公開」と「限定公開」がある。限定公開は特定の事業者グループ向けのページ。
このブランチ（solution）は、次の4層で限定公開ページを守る。
  1. 索引制御層：サイトマップ・トップに載せず、ページと添付に noindex を付ける
  2. アクセス制御層：事業者トークンとページのグループを照合する（添付も同じ）
  3. 掲載前点検層：zip の中まで確かめ、個人情報があれば掲載しない
  4. アクセス記録層：ページ・添付の許可と拒否をトークン抜きで記録する（DB 側は追記だけ）
"""
import hashlib
import html
import io
import json
import os
import re
import sys
import time
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit

import psycopg

from seed_files import seed_attachments

SERVICE = "jusnity-unlisted-portal-lab"
VARIANT = "hardened-solution"
DSN = os.environ["DATABASE_URL"]
MAX_UPLOAD = 5 * 1024 * 1024
MAX_INNER_TOTAL = 20 * 1024 * 1024
MAX_ARCHIVE_DEPTH = 2
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
SLUG_RE = re.compile(r"^/pages/([a-z0-9-]{1,64})$")
FILE_RE = re.compile(r"^/files/(\d{1,9})/([^/]{1,200})$")
UPLOAD_RE = re.compile(r"^/admin/api/pages/([a-z0-9-]{1,64})/attachments$")

# 1. 索引制御層：限定公開の応答（拒否の応答を含む）に付けるヘッダー
LIMITED_HEADERS = {
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
}
ROBOTS_META = "<meta name=\"robots\" content=\"noindex, nofollow, noarchive\">"

# 3. 掲載前点検層：個人情報とみなす記載（値そのものは応答・記録に出さない）
PII_RULES = [
    ("phone_number", re.compile(r"(?<!\d)0\d{1,4}-\d{1,4}-\d{3,4}(?!\d)")),
    ("email_address", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")),
    ("name_column", re.compile(r"氏名|(?:^|[,\t])氏(?:[,\t\r]|$)", re.M)),
    ("seal_impression", re.compile(r"印影")),
]


class Uninspectable(Exception):
    pass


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


def decode_text(data):
    for enc in ("utf-8", "cp932"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def scan_text(text):
    return {label for label, rx in PII_RULES if rx.search(text)}


def find_pii(filename, data, depth=0):
    """ファイルの中身から個人情報の記載を探す。確かめられないものは Uninspectable。"""
    found = scan_text(filename)
    is_zip = data[:4] == b"PK\x03\x04" or filename.lower().endswith(".zip")
    if is_zip:
        if depth >= MAX_ARCHIVE_DEPTH:
            raise Uninspectable("nested_archive_too_deep")
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
            total = 0
            for info in zf.infolist():
                if info.is_dir():
                    continue
                if info.flag_bits & 0x1:
                    raise Uninspectable("encrypted_archive")
                total += info.file_size
                if total > MAX_INNER_TOTAL:
                    raise Uninspectable("archive_too_large")
                found |= find_pii(info.filename, zf.read(info), depth + 1)
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError, zlib.error, EOFError):
            raise Uninspectable("broken_archive")
        return found
    if data[:5] == b"%PDF-":
        texts = [data.decode("latin-1")]
        for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, re.S):
            try:
                texts.append(decode_text(zlib.decompress(m.group(1))))
            except zlib.error:
                continue
        for t in texts:
            found |= scan_text(t)
        return found
    return found | scan_text(decode_text(data))


def publish_attachment(conn, slug, filename, data):
    """掲載処理。中身を確かめてから保存する（掲載 API と起動時の掲載の両方が通る）。"""
    page = conn.execute("SELECT page_id FROM portal_pages WHERE slug = %s", (slug,)).fetchone()
    if not page:
        return {"ok": False, "status": 404, "detail": "page_not_found"}
    try:
        findings = find_pii(filename, data)
    except Uninspectable as e:
        return {"ok": False, "status": 422, "detail": "uninspectable_file", "reason": str(e)}
    if findings:
        return {"ok": False, "status": 422, "detail": "personal_data_detected", "findings": sorted(findings)}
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
                        result = "published" if r["ok"] else f"rejected ({r['detail']} {r.get('findings') or r.get('reason')})"
                        print(f"seed: {slug}/{name} -> {result}", file=sys.stderr, flush=True)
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
        self.send_header("X-Content-Type-Options", "nosniff")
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
            return auth[7:].strip() or None
        return None

    # 2. アクセス制御層：事業者トークン → (partner_ref, partner_group)
    def partner(self, conn):
        token = self.bearer()
        if not token:
            return None
        return conn.execute(
            "SELECT partner_ref, partner_group FROM partner_accounts WHERE token_sha256 = %s", (digest(token),)
        ).fetchone()

    def decide(self, visibility, page_group, who):
        if visibility == "public":
            return "allowed", 200
        if who is None:
            return "denied_unauthenticated", 401
        if who[1] != page_group:
            return "denied_forbidden", 403
        return "allowed", 200

    # 4. アクセス記録層：トークンは残さず、誰が・何を・どう判定したかだけを書く
    def record(self, conn, request_path, who, decision, status):
        conn.execute(
            "INSERT INTO page_access_logs (request_path, actor_ref, decision, status_code, referrer_host) "
            "VALUES (%s, %s, %s, %s, %s)",
            (request_path[:300], who[0] if who else None, decision, status, self.referrer_host()),
        )

    def deny(self, status):
        detail = "authentication_required" if status == 401 else "forbidden"
        headers = dict(LIMITED_HEADERS)
        if status == 401:
            headers["WWW-Authenticate"] = "Bearer realm=\"lab-partner\""
        return self.send_json(status, {"detail": detail}, headers)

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
                return self.file(int(m.group(1)), unquote(m.group(2)), path)
            return self.send(404, page_html("見つかりません", "<h1>見つかりません</h1>"))
        except psycopg.Error as e:
            print(f"db error: {type(e).__name__}", file=sys.stderr, flush=True)
            return self.send_json(500, {"detail": "internal_error"}, {"Cache-Control": "no-store"})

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
        # 1. 索引制御層：サイトマップには公開ページだけを載せる
        with connect() as conn:
            rows = conn.execute(
                "SELECT slug FROM portal_pages WHERE published AND visibility = 'public' ORDER BY page_id"
            ).fetchall()
        host = self.headers.get("Host", "127.0.0.1")
        locs = "".join(f"<url><loc>http://{html.escape(host)}/pages/{html.escape(s)}</loc></url>" for (s,) in rows)
        body = f"<?xml version=\"1.0\" encoding=\"UTF-8\"?><urlset xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\">{locs}</urlset>"
        self.send(200, body, "application/xml; charset=utf-8")

    def page(self, slug):
        request_path = f"/pages/{slug}"
        with connect() as conn:
            page = conn.execute(
                "SELECT page_id, title, body, visibility, partner_group FROM portal_pages WHERE slug = %s AND published",
                (slug,),
            ).fetchone()
            who = self.partner(conn)
            if not page:
                self.record(conn, request_path, who, "not_found", 404)
                return self.send(404, page_html("見つかりません", "<h1>見つかりません</h1>"))
            page_id, title, body, visibility, page_group = page
            decision, status = self.decide(visibility, page_group, who)
            self.record(conn, request_path, who, decision, status)
            if status != 200:
                return self.deny(status)
            atts = conn.execute(
                "SELECT attachment_id, filename FROM page_attachments WHERE page_id = %s ORDER BY attachment_id", (page_id,)
            ).fetchall()
        limited = visibility == "limited"
        label = "<p>限定公開（登録された事業者向け）</p>" if limited else ""
        links = "".join(f"<li><a href=\"/files/{i}/{quote(n)}\">{html.escape(n)}</a></li>" for i, n in atts)
        self.send(
            200,
            page_html(title, f"<h1>{html.escape(title)}</h1>{label}<p>{html.escape(body)}</p><ul>{links}</ul>",
                      ROBOTS_META if limited else ""),
            headers=LIMITED_HEADERS if limited else None,
        )

    def file(self, att_id, filename, request_path):
        with connect() as conn:
            row = conn.execute(
                "SELECT a.filename, a.content_type, a.data, p.visibility, p.partner_group "
                "FROM page_attachments a JOIN portal_pages p ON p.page_id = a.page_id "
                "WHERE a.attachment_id = %s AND p.published",
                (att_id,),
            ).fetchone()
            who = self.partner(conn)
            if not row or row[0] != filename:
                self.record(conn, request_path, who, "not_found", 404)
                return self.send(404, page_html("見つかりません", "<h1>見つかりません</h1>"))
            name, ctype, data, visibility, page_group = row
            # 2. 添付ファイルも、載っているページと同じ判定を通す
            decision, status = self.decide(visibility, page_group, who)
            self.record(conn, request_path, who, decision, status)
        if status != 200:
            return self.deny(status)
        headers = {"Content-Disposition": f"attachment; filename=\"{name}\""}
        if visibility == "limited":
            headers.update(LIMITED_HEADERS)
        self.send(200, bytes(data), ctype, headers)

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
                body = {"detail": r["detail"]}
                if r.get("findings"):
                    body["findings"] = r["findings"]
                print(f"publish rejected: {m.group(1)}/{filename} {r['detail']} {r.get('findings') or r.get('reason')}",
                      file=sys.stderr, flush=True)
                return self.send_json(r["status"], body)
            return self.send_json(201, {"attachment_id": r["attachment_id"], "url": r["url"]})
        except (ValueError, psycopg.Error) as e:
            print(f"upload error: {type(e).__name__}", file=sys.stderr, flush=True)
            return self.send_json(500, {"detail": "internal_error"})


if __name__ == "__main__":
    seed()
    ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
