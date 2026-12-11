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
PUBLIC_ORIGIN = os.environ.get("PUBLIC_ORIGIN", "").rstrip("/")
MAX_UPLOAD = 5 * 1024 * 1024
MAX_INNER_TOTAL = 20 * 1024 * 1024
MAX_ARCHIVE_DEPTH = 2
MAX_ARCHIVE_ENTRIES = 500
ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
SLUG_RE = re.compile(r"^/pages/([a-z0-9-]{1,64})$")
FILE_RE = re.compile(r"^/files/(\d{1,9})/([^/]{1,200})$")
UPLOAD_RE = re.compile(r"^/admin/api/pages/([a-z0-9-]{1,64})/attachments$")
ALLOWED_HOST_RE = re.compile(r"^(?:127\.0\.0\.1|localhost|portal)(?::\d{1,5})?$", re.I)
PDF_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.S)
PDF_FILTER_RE = re.compile(rb"/Filter\b")
PDF_FLATE_ONLY_RE = re.compile(rb"/Filter\s*(?:/FlateDecode|\[\s*/FlateDecode\s*\])(?![A-Za-z0-9_])")
PDF_ENCRYPT_RE = re.compile(rb"/Encrypt\b")

# 1. 索引制御層：限定公開の応答（拒否の応答を含む）に付けるヘッダー
NO_STORE = {"Cache-Control": "no-store"}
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


def decode_text_candidates(data):
    """バイナリ断片を含む文書でも UTF-8 / CP932 / Latin-1 の文字列を取りこぼさず検査する。"""
    return (
        data.decode("utf-8", errors="replace"),
        data.decode("cp932", errors="replace"),
        data.decode("latin-1"),
    )


def scan_text(text):
    return {label for label, rx in PII_RULES if rx.search(text)}


def scan_bytes(data):
    found = set()
    for t in decode_text_candidates(data):
        found |= scan_text(t)
    return found


def read_zip_member(zf, info, budget):
    """ヘッダ自己申告値だけでなく実展開バイト数を全階層通算で上限管理しながら読む。"""
    if info.file_size > MAX_INNER_TOTAL:
        raise Uninspectable("archive_too_large")
    chunks = []
    with zf.open(info, "r") as member:
        while True:
            chunk = member.read(65536)
            if not chunk:
                break
            budget["bytes"] += len(chunk)
            if budget["bytes"] > MAX_INNER_TOTAL:
                raise Uninspectable("archive_too_large")
            chunks.append(chunk)
    return b"".join(chunks)


def scan_pdf(data, budget):
    """PDF の本体とストリームを検査する。未対応フィルタや壊れた圧縮ストリームは拒否（fail-closed）。"""
    if PDF_ENCRYPT_RE.search(data):
        raise Uninspectable("encrypted_pdf")
    found = scan_bytes(data)
    for m in PDF_STREAM_RE.finditer(data):
        prefix = data[max(0, m.start() - 1024):m.start()]
        dict_start = prefix.rfind(b"<<")
        header = prefix[dict_start:] if dict_start != -1 else prefix
        raw_stream = m.group(1)
        if PDF_FILTER_RE.search(header):
            if not PDF_FLATE_ONLY_RE.search(header):
                raise Uninspectable("unsupported_pdf_filter")
            remaining = MAX_INNER_TOTAL - budget["bytes"]
            if remaining < 0:
                raise Uninspectable("archive_too_large")
            try:
                dobj = zlib.decompressobj()
                out = dobj.decompress(raw_stream, remaining + 1)
                if not dobj.eof or dobj.unconsumed_tail:
                    raise Uninspectable("archive_too_large")
                out += dobj.flush()
            except zlib.error:
                raise Uninspectable("unreadable_pdf_stream")
            budget["bytes"] += len(out)
            if budget["bytes"] > MAX_INNER_TOTAL:
                raise Uninspectable("archive_too_large")
            found |= scan_bytes(out)
        else:
            found |= scan_bytes(raw_stream)
    return found


def find_pii(filename, data, depth=0, budget=None):
    """ファイルの中身から個人情報の記載を探す。確かめられないものは Uninspectable。"""
    if budget is None:
        budget = {"bytes": 0, "entries": 0}
    found = scan_text(filename)
    is_zip = (
        data[:4] in ZIP_MAGICS
        or filename.lower().endswith(".zip")
        or zipfile.is_zipfile(io.BytesIO(data))
    )
    is_pdf = data[:5] == b"%PDF-" or filename.lower().endswith(".pdf")
    if is_zip:
        if depth >= MAX_ARCHIVE_DEPTH:
            raise Uninspectable("nested_archive_too_deep")
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    budget["entries"] += 1
                    if budget["entries"] > MAX_ARCHIVE_ENTRIES:
                        raise Uninspectable("too_many_archive_entries")
                    if info.flag_bits & 0x1:
                        raise Uninspectable("encrypted_archive")
                    inner = read_zip_member(zf, info, budget)
                    found |= find_pii(info.filename, inner, depth + 1, budget)
        except Uninspectable:
            raise
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError, zlib.error, EOFError, OSError):
            raise Uninspectable("broken_archive")
    if is_pdf:
        if data[:5] != b"%PDF-":
            raise Uninspectable("invalid_pdf")
        found |= scan_pdf(data, budget)
    if not is_zip and not is_pdf:
        found |= scan_bytes(data)
    return found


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


class PortalServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    server_version = "LabPortal/1.0"
    sys_version = ""
    timeout = 10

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
        if self.command != "HEAD":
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

    def sitemap_origin(self):
        if PUBLIC_ORIGIN:
            return PUBLIC_ORIGIN
        host = (self.headers.get("Host") or "").strip()
        if ALLOWED_HOST_RE.match(host):
            return f"http://{host}"
        return "http://127.0.0.1"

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

    # ---- GET / HEAD ----
    def do_HEAD(self):
        return self.do_GET()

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
            return self.send(404, page_html("見つかりません", "<h1>見つかりません</h1>"), headers=NO_STORE)
        except psycopg.Error as e:
            print(f"db error: {type(e).__name__}", file=sys.stderr, flush=True)
            return self.send_json(500, {"detail": "internal_error"}, NO_STORE)

    def ready(self):
        with connect() as conn:
            n_pages = conn.execute("SELECT count(*) FROM portal_pages").fetchone()[0]
            n_atts = conn.execute("SELECT count(*) FROM page_attachments").fetchone()[0]
        self.send_json(200, {"service": SERVICE, "variant": VARIANT, "pages": n_pages, "attachments": n_atts}, NO_STORE)

    def top(self):
        with connect() as conn:
            rows = conn.execute(
                "SELECT slug, title FROM portal_pages WHERE published AND visibility = 'public' ORDER BY page_id"
            ).fetchall()
        items = "".join(f"<li><a href=\"/pages/{html.escape(s)}\">{html.escape(t)}</a></li>" for s, t in rows)
        self.send(200, page_html("サンプル市 お知らせポータル（教材）", f"<h1>サンプル市 お知らせポータル（教材）</h1><ul>{items}</ul>"))

    def sitemap(self):
        # 1. 索引制御層：サイトマップには公開ページだけを載せる（Host ヘッダは許可済みのみ採用）
        with connect() as conn:
            rows = conn.execute(
                "SELECT slug FROM portal_pages WHERE published AND visibility = 'public' ORDER BY page_id"
            ).fetchall()
        origin = self.sitemap_origin()
        locs = "".join(f"<url><loc>{html.escape(origin)}/pages/{html.escape(s)}</loc></url>" for (s,) in rows)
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
                return self.send(404, page_html("見つかりません", "<h1>見つかりません</h1>"), headers=NO_STORE)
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

    def file(self, att_id, filename):
        request_path = f"/files/{att_id}/{filename}"
        with connect() as conn:
            row = conn.execute(
                "SELECT a.filename, a.content_type, a.data, p.visibility, p.partner_group "
                "FROM page_attachments a JOIN portal_pages p ON p.page_id = a.page_id "
                "WHERE a.attachment_id = %s AND p.published",
                (att_id,),
            ).fetchone()
            who = self.partner(conn)
            if not row:
                self.record(conn, request_path, who, "not_found", 404)
                return self.send(404, page_html("見つかりません", "<h1>見つかりません</h1>"), headers=NO_STORE)
            name, ctype, data, visibility, page_group = row
            # 2. 添付ファイルはファイル名照合より先に公開範囲・認可を判定する（ファイル名存在オラクル防止）
            decision, status = self.decide(visibility, page_group, who)
            if status != 200:
                self.record(conn, request_path, who, decision, status)
                return self.deny(status)
            if name != filename:
                self.record(conn, request_path, who, "not_found", 404)
                return self.send(
                    404,
                    page_html("見つかりません", "<h1>見つかりません</h1>"),
                    headers=LIMITED_HEADERS if visibility == "limited" else NO_STORE,
                )
            self.record(conn, request_path, who, decision, status)
        headers = {"Content-Disposition": f"attachment; filename=\"{name}\""}
        if visibility == "limited":
            headers.update(LIMITED_HEADERS)
        self.send(200, bytes(data), ctype, headers)

    # ---- POST（職員の掲載 API）----
    def do_POST(self):
        parts = urlsplit(self.path)
        m = UPLOAD_RE.match(parts.path)
        if not m:
            return self.send_json(404, {"detail": "not_found"}, NO_STORE)
        try:
            token = self.bearer()
            with connect() as conn:
                staff = None
                if token:
                    staff = conn.execute(
                        "SELECT staff_ref FROM staff_accounts WHERE token_sha256 = %s", (digest(token),)
                    ).fetchone()
                if not staff:
                    self.record(conn, parts.path, None, "upload_denied_unauthenticated", 401)
                    headers = dict(NO_STORE)
                    headers["WWW-Authenticate"] = "Bearer"
                    return self.send_json(401, {"detail": "authentication_required"}, headers)
                filename = (parse_qs(parts.query).get("filename") or [""])[0]
                if not SAFE_NAME.match(filename):
                    self.record(conn, parts.path, staff, "upload_invalid_filename", 400)
                    return self.send_json(400, {"detail": "invalid_filename"}, NO_STORE)
                raw_len = self.headers.get("Content-Length")
                try:
                    length = int(raw_len) if raw_len is not None else 0
                except ValueError:
                    self.record(conn, parts.path, staff, "upload_invalid_content_length", 400)
                    return self.send_json(400, {"detail": "invalid_content_length"}, NO_STORE)
                if length <= 0 or length > MAX_UPLOAD:
                    self.record(conn, parts.path, staff, "upload_invalid_size", 413)
                    return self.send_json(413, {"detail": "invalid_size"}, NO_STORE)
                try:
                    data = self.rfile.read(length)
                except TimeoutError:
                    self.record(conn, parts.path, staff, "upload_timeout", 408)
                    return self.send_json(408, {"detail": "request_timeout"}, NO_STORE)
                if len(data) != length:
                    self.record(conn, parts.path, staff, "upload_incomplete_body", 400)
                    return self.send_json(400, {"detail": "incomplete_body"}, NO_STORE)
                r = publish_attachment(conn, m.group(1), filename, data)
                if not r["ok"]:
                    self.record(conn, parts.path, staff, f"upload_{r['detail']}", r["status"])
                else:
                    self.record(conn, parts.path, staff, "upload_allowed", 201)
            if not r["ok"]:
                body = {"detail": r["detail"]}
                if r.get("findings"):
                    body["findings"] = r["findings"]
                print(f"publish rejected: {m.group(1)}/{filename} {r['detail']} {r.get('findings') or r.get('reason')}",
                      file=sys.stderr, flush=True)
                return self.send_json(r["status"], body, NO_STORE)
            return self.send_json(201, {"attachment_id": r["attachment_id"], "url": r["url"]}, NO_STORE)
        except psycopg.Error as e:
            print(f"upload error: {type(e).__name__}", file=sys.stderr, flush=True)
            return self.send_json(500, {"detail": "internal_error"}, NO_STORE)


if __name__ == "__main__":
    seed()
    PortalServer(("0.0.0.0", 8000), Handler).serve_forever()
