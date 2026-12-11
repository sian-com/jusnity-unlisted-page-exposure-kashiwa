#!/usr/bin/env bash
# 修正済みの構成（solution）を、4つの層ごとに独立して確かめる。
# どれか1層でも修正を戻すと、その層の検査で止まる。正常な使い方が壊れていないことも確かめる。
set -euo pipefail

cd "$(dirname "$0")/.."
PORT="${LAB_PORT:-23700}"
SEARCH_PORT="${LAB_SEARCH_PORT:-23701}"
BASE_URL="http://127.0.0.1:${PORT}"
SEARCH_URL="http://127.0.0.1:${SEARCH_PORT}"

TMP_DIR="$(mktemp -d)"
cleanup() {
  docker compose exec -T db psql -U postgres -d lab_portal -q \
    -c "DELETE FROM page_attachments WHERE filename = 'lab_clean_items.zip';" >/dev/null 2>&1 || true
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

# 各段で使う HTTP の小道具（リダイレクトは追わない）
cat > "$TMP_DIR/labhttp.py" <<'PY'
import io, json, re, sys, urllib.error, urllib.request, zipfile

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

_OPENER = urllib.request.build_opener(_NoRedirect)
BASE = sys.argv[1]
LIMITED = "/pages/partner-notice-x7k2q9"
OTHER_LIMITED = "/pages/partner-memo-m4p8r1"
PUBLIC = "/pages/city-news"
ALPHA, BRAVO, STAFF, BAD = "tok_partner_alpha", "tok_partner_bravo", "tok_staff_editor", "tok_partner_invalid"
SEARCH_REF = "https://search.example.invalid/search?q=lab"
PII_MARKERS = ("山田 太郎", "佐藤 花子", "鈴木 一郎", "高橋 次郎", "田中 三郎", "伊藤 美咲", "中村 彩",
               "サンプル一丁目", "サンプル三丁目", "090-0000-00", "@example.invalid", "印影", "氏名")

def req(path, token=None, referer=None, method="GET", data=None, base=None, extra_headers=None):
    r = urllib.request.Request((base or BASE) + path, data=data, method=method)
    if token:
        r.add_header("Authorization", "Bearer " + token)
    if referer:
        r.add_header("Referer", referer)
    if data is not None:
        r.add_header("Content-Type", "application/octet-stream")
    for k, v in (extra_headers or {}).items():
        r.add_header(k, v)
    try:
        with _OPENER.open(r, timeout=10) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()

def fail(msg):
    sys.exit("FAIL: " + msg)

def links(html_bytes):
    html = html_bytes.decode("utf-8", "replace")
    return [h for h in re.findall(r'href="([^"]+)"', html) if h.startswith("/files/")]

def all_text(data, depth=0):
    """zip は中のファイルまで開いて、文字として読めるものを全部つなげる"""
    if data[:4] == b"PK\x03\x04" and depth < 3:
        out = []
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for n in zf.namelist():
                out.append(n)
                out.append(all_text(zf.read(n), depth + 1))
        return "\n".join(out)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")

def make_zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content if isinstance(content, bytes) else content.encode("utf-8"))
    return buf.getvalue()

def has_noindex(headers):
    return "noindex" in headers.get("x-robots-tag", "").lower()
PY

wait_ready() {
  # $1=URL $2=識別子 $3=期待する variant（空なら見ない）
  local i resp
  for i in $(seq 1 40); do
    resp="$(curl -fsS -m 2 "$1/ready" 2>/dev/null || true)"
    if printf '%s' "$resp" | python3 -c 'import sys,json; d=json.load(sys.stdin); sys.exit(0 if d.get("service")==sys.argv[1] and (sys.argv[2]=="" or d.get("variant")==sys.argv[2]) else 1)' "$2" "$3" 2>/dev/null; then
      return 0
    fi
    sleep 1
  done
  return 1
}

echo "=== [0] Waiting for hardened portal (${BASE_URL}) and search simulator (${SEARCH_URL}) ==="
if ! wait_ready "$BASE_URL" "jusnity-unlisted-portal-lab" "hardened-solution"; then
  echo "ERROR: jusnity-unlisted-portal-lab (hardened-solution) did not become ready on ${BASE_URL}" >&2
  exit 1
fi
if ! wait_ready "$SEARCH_URL" "jusnity-searchsim-lab" ""; then
  echo "ERROR: jusnity-searchsim-lab did not become ready on ${SEARCH_URL}" >&2
  exit 1
fi

echo "=== [1] Index layer: sitemap/top exclude limited pages; limited pages and attachments carry noindex; public stays indexable ==="
python3 - "$BASE_URL" "$TMP_DIR" <<'PY'
import sys; sys.dont_write_bytecode = True; sys.path.insert(0, sys.argv[2])
from labhttp import *

st, h, sm = req("/sitemap.xml")
sm = sm.decode("utf-8")
if st != 200 or PUBLIC not in sm or "/pages/event-guide" not in sm:
    fail(f"sitemap.xml must stay available with public pages (status={st})")
for bad in (LIMITED, OTHER_LIMITED, "/files/"):
    if bad in sm:
        fail(f"sitemap.xml still lists {bad}")
st_h, _, sm_spoof = req("/sitemap.xml", extra_headers={"Host": "evil.example.invalid"})
if st_h != 200 or b"evil.example.invalid" in sm_spoof:
    fail("sitemap.xml reflected untrusted Host header")
st, h, top = req("/")
if st != 200 or PUBLIC.encode() not in top or b"partner-" in top:
    fail("top page must list public pages only")

for page, tok, expected in ((LIMITED, ALPHA, ["lab_spec_sheet.pdf", "lab_site_plan.zip"]), (OTHER_LIMITED, BRAVO, ["lab_meeting_memo.pdf"])):
    st, h, body = req(page, tok)
    if st != 200:
        fail(f"{page} with its partner token returned {st}")
    if not has_noindex(h) or "no-store" not in h.get("cache-control", ""):
        fail(f"{page} lacks X-Robots-Tag noindex / Cache-Control no-store: {h}")
    if not re.search(r'<meta name="robots" content="[^"]*noindex', body.decode("utf-8")):
        fail(f"{page} lacks <meta name=robots noindex>")
    st_head, h_head, b_head = req(page, tok, method="HEAD")
    if st_head != 200 or b_head or not has_noindex(h_head):
        fail(f"HEAD {page} expected 200 empty body with noindex, got {st_head}")
    found = links(body)
    if [l.rsplit("/", 1)[-1] for l in found] != expected:
        fail(f"{page} attachment list {found} != {expected}")
    for link in found:
        st, h, data = req(link, tok)
        if st != 200 or not has_noindex(h):
            fail(f"attachment {link} must return 200 with X-Robots-Tag noindex (status={st}, headers={h})")

st, h, body = req(PUBLIC)
if st != 200 or "x-robots-tag" in h or b"noindex" in body:
    fail("public page must stay indexable (no noindex)")
pub_links = links(body)
if [l.rsplit("/", 1)[-1] for l in pub_links] != ["public_guide.pdf"]:
    fail(f"public attachments {pub_links}")
st, h, data = req(pub_links[0])
if st != 200 or "x-robots-tag" in h or not data.startswith(b"%PDF-"):
    fail("public PDF must stay downloadable and indexable")
print("PASS [1]: sitemap/top list only public pages (Host validated); 2 limited pages + 3 attachments carry noindex; HEAD works; public page and PDF stay indexable.")
PY

echo "=== [2] Access-control layer: partner token and page group are required for limited pages and their attachments ==="
python3 - "$BASE_URL" "$TMP_DIR" <<'PY'
import sys; sys.dont_write_bytecode = True; sys.path.insert(0, sys.argv[2])
from labhttp import *

COUNTS = {401: 0, 403: 0}

def expect_denied(path, token, code):
    COUNTS[code] += 1
    st, h, body = req(path, token)
    if st != code:
        fail(f"{path} token={token!r} expected {code}, got {st}")
    want = {"detail": "authentication_required"} if code == 401 else {"detail": "forbidden"}
    try:
        got = json.loads(body)
    except ValueError:
        fail(f"{path} denial body is not JSON: {body[:80]!r}")
    if got != want:
        fail(f"{path} denial body {got} != {want}")
    if code == 401 and not h.get("www-authenticate", "").startswith("Bearer"):
        fail(f"{path} 401 lacks WWW-Authenticate: Bearer")
    if body.startswith(b"%PDF") or body.startswith(b"PK") or "事業者向け資料".encode() in body:
        fail(f"{path} denial leaked content")

st, h, body = req(LIMITED, ALPHA)
alpha_links = links(body)
st, h, body = req(OTHER_LIMITED, BRAVO)
bravo_links = links(body)
if len(alpha_links) != 2 or len(bravo_links) != 1:
    fail("could not read the attachment lists with partner tokens")

for path in [LIMITED] + alpha_links:
    expect_denied(path, None, 401)
    expect_denied(path, BAD, 401)
    expect_denied(path, STAFF, 401)
    expect_denied(path, BRAVO, 403)
for path in [OTHER_LIMITED] + bravo_links:
    expect_denied(path, None, 401)
    expect_denied(path, ALPHA, 403)

for path, tok, magic in [(alpha_links[0], ALPHA, b"%PDF-"), (alpha_links[1], ALPHA, b"PK\x03\x04"), (bravo_links[0], BRAVO, b"%PDF-")]:
    st, h, data = req(path, tok)
    if st != 200 or not data.startswith(magic):
        fail(f"{path} with the right partner token must return the file (status={st})")
st, h, body = req(LIMITED, ALPHA)
if st != 200 or "事業者向け資料：施設改修の仕様" not in body.decode("utf-8"):
    fail("limited page must be shown to its partner")
wrong_name = alpha_links[0].rsplit("/", 1)[0] + "/renamed.pdf"
# ファイル名不一致でも未認証なら 401、別グループなら 403（ファイル名存在オラクルを塞ぐ）
expect_denied(wrong_name, None, 401)
expect_denied(wrong_name, BRAVO, 403)
st, h, body = req(wrong_name, ALPHA)
if st != 404:
    fail(f"attachment id with a wrong file name (authorized partner) must be 404, got {st}")
st, h, body = req(PUBLIC)
if st != 200:
    fail("public page must be readable without a token")
print(f"PASS [2]: {sum(COUNTS.values())} denial cases (401 x{COUNTS[401]}, 403 x{COUNTS[403]}) returned exact bodies with no content and no filename oracle; partners still read their own page and 3 files.")
PY

echo "=== [3] Pre-publication check layer: no personal data is served, and the upload API rejects files that contain it ==="
python3 - "$BASE_URL" "$TMP_DIR" <<'PY'
import os, sys; sys.dont_write_bytecode = True; sys.path.insert(0, sys.argv[2])
from labhttp import *
sys.path.insert(0, os.path.join(os.getcwd(), "app"))
from seed_files import make_pdf

# 3a. 今配っている添付（公開・限定公開とも）に個人情報が残っていないこと
served = 0
for page, tok in ((PUBLIC, None), (LIMITED, ALPHA), (OTHER_LIMITED, BRAVO)):
    st, h, body = req(page, tok)
    for link in links(body):
        if link.endswith("/lab_site_bundle.zip"):
            fail("the personal-data bundle is still listed")
        st, h, data = req(link, tok)
        if st != 200:
            fail(f"{link} status {st}")
        text = all_text(data)
        hits = [m for m in PII_MARKERS if m in text]
        if hits:
            fail(f"{link} still contains personal data markers {hits}")
        served += 1
if served != 4:
    fail(f"expected 4 served attachments, got {served}")

# 3b. 掲載 API：個人情報を含むものは中身まで見て拒否する
pii_csv = "氏名,住所,電話,メール\n中村 彩,東京都サンプル区サンプル三丁目5-5,090-0000-0091,aya.nakamura@example.invalid\n"
utf8_jp_pdf = b"%PDF-1.4\n1 0 obj\n<< /Length 28 >>\nstream\n" + "氏名: テスト / 印影あり".encode("utf-8") + b"\nendstream\nendobj\n%%EOF\n"
bad_filter_pdf = b"%PDF-1.4\n1 0 obj\n<< /Filter /ASCII85Decode /Length 6 >>\nstream\n<~@:~>\nendstream\nendobj\n%%EOF\n"
bad_flate_pdf = b"%PDF-1.4\n1 0 obj\n<< /Filter /FlateDecode /Length 8 >>\nstream\nnot-zlib\nendstream\nendobj\n%%EOF\n"
rejects = [
    ("lab_contacts_list.zip", make_zip({"list/contacts.csv": pii_csv}), "personal_data_detected"),
    ("lab_contacts_memo.pdf", make_pdf(["Contact: 090-0000-0093 / test.person@example.invalid"]), "personal_data_detected"),
    ("lab_jp_raw.pdf", utf8_jp_pdf, "personal_data_detected"),
    ("lab_nested_bundle.zip", make_zip({"outer/inner.zip": make_zip({"inner/contacts.csv": pii_csv})}), "personal_data_detected"),
    ("lab_stamp_note.zip", make_zip({"note/stamps.txt": "竣工図面の表題欄: 設計者の印影あり\n"}), "personal_data_detected"),
    ("lab_broken_bundle.zip", b"PK\x03\x04" + b"\x00" * 40, "uninspectable_file"),
    ("lab_unsupported_filter.pdf", bad_filter_pdf, "uninspectable_file"),
    ("lab_broken_flate.pdf", bad_flate_pdf, "uninspectable_file"),
]
upload = "/admin/api/pages/partner-notice-x7k2q9/attachments?filename="
for name, data, detail in rejects:
    st, h, body = req(upload + name, STAFF, method="POST", data=data)
    if st != 422 or json.loads(body).get("detail") != detail:
        fail(f"upload {name} expected 422 {detail}, got {st} {body[:120]!r}")
    if "no-store" not in h.get("cache-control", ""):
        fail(f"upload {name} response lacks Cache-Control: no-store")
    if any(m in body.decode("utf-8") for m in ("中村 彩", "090-0000-0091", "090-0000-0093", "test.person", "@example.invalid")):
        fail(f"rejection body for {name} echoes personal data")

# 3c. 正常系：個人情報のない zip は掲載でき、取り出した中身も同じ
clean = make_zip({"plan/items.csv": "item_code,description\nEQ-101,clean test row\n", "plan/README.txt": "No personal data.\n"})
st, h, body = req(upload + "lab_clean_items.zip", None, method="POST", data=clean)
if st != 401:
    fail(f"upload without a staff token must be 401, got {st}")
st, h, body = req(upload + "lab_clean_items.zip", STAFF, method="POST", data=clean)
if st != 201:
    fail(f"clean zip upload must be 201, got {st} {body[:120]!r}")
if "no-store" not in h.get("cache-control", ""):
    fail("clean zip upload response lacks Cache-Control: no-store")
url = json.loads(body)["url"]
st, h, page = req(LIMITED, ALPHA)
names = [l.rsplit("/", 1)[-1] for l in links(page)]
if names != ["lab_spec_sheet.pdf", "lab_site_plan.zip", "lab_clean_items.zip"]:
    fail(f"limited page attachments after uploads: {names}")
st, h, data = req(url, ALPHA)
if st != 200 or data != clean or not has_noindex(h):
    fail("clean zip must be downloadable by the partner with identical bytes and noindex")
print(f"PASS [3]: 4 served files hold no personal data; {len(rejects)} bad uploads rejected with 422; clean zip published.")
PY
# テスト投入した添付を削除して冪等性を保つ
docker compose exec -T db psql -U postgres -d lab_portal -q \
  -c "DELETE FROM page_attachments WHERE filename = 'lab_clean_items.zip';"

echo "=== [4] Access-record layer: every limited page/file access is recorded 1-to-1 without tokens; the app role can only append ==="
start_max_id="$(docker compose exec -T db psql -U postgres -d lab_portal -t -A -c "SELECT coalesce(max(log_id), 0) FROM page_access_logs;")"
if ! [[ "$start_max_id" =~ ^[0-9]+$ ]]; then
  echo "FAIL: could not read page_access_logs (${start_max_id})" >&2
  exit 1
fi
python3 - "$BASE_URL" "$TMP_DIR" > "$TMP_DIR/expected_logs.json" <<'PY'
import sys; sys.dont_write_bytecode = True; sys.path.insert(0, sys.argv[2])
from labhttp import *

st, h, body = req(LIMITED, ALPHA)
pdf = links(body)[0]
# ↑ この1件も記録される。以下の7件と合わせて8件を突き合わせる
steps = [
    (LIMITED, None, SEARCH_REF, [LIMITED, None, "denied_unauthenticated", 401, "search.example.invalid"]),
    (LIMITED, ALPHA, None, [LIMITED, "partner_alpha", "allowed", 200, None]),
    (pdf, ALPHA, SEARCH_REF, [pdf, "partner_alpha", "allowed", 200, "search.example.invalid"]),
    (pdf, None, None, [pdf, None, "denied_unauthenticated", 401, None]),
    (pdf, BRAVO, None, [pdf, "partner_bravo", "denied_forbidden", 403, None]),
    (LIMITED, BAD, None, [LIMITED, None, "denied_unauthenticated", 401, None]),
    (PUBLIC, None, None, [PUBLIC, None, "allowed", 200, None]),
]
expected = [[LIMITED, "partner_alpha", "allowed", 200, None]]
for path, tok, ref, row in steps:
    req(path, tok, ref)
    expected.append(row)
print(json.dumps(expected, ensure_ascii=False))
PY
docker compose exec -T db psql -U postgres -d lab_portal -t -A \
  -c "SELECT coalesce(json_agg(t)::text, '[]') FROM (SELECT request_path, actor_ref, decision, status_code, referrer_host FROM page_access_logs WHERE log_id > ${start_max_id} ORDER BY log_id) t;" \
  > "$TMP_DIR/new_logs.json"
docker compose exec -T db psql -U postgres -d lab_portal -t -A \
  -c "SELECT coalesce(json_agg(t)::text, '[]') FROM page_access_logs t;" > "$TMP_DIR/all_logs.json"
python3 - "$TMP_DIR" <<'PY'
import json, pathlib, sys
d = pathlib.Path(sys.argv[1])
expected = json.loads((d / "expected_logs.json").read_text(encoding="utf-8"))
rows = json.loads((d / "new_logs.json").read_text(encoding="utf-8").strip() or "[]")
actual = [[r["request_path"], r["actor_ref"], r["decision"], r["status_code"], r["referrer_host"]] for r in rows]
if actual != expected:
    sys.exit(f"FAIL: access records mismatch\nexpected ({len(expected)}): {expected}\nactual   ({len(actual)}): {actual}")
raw_all = (d / "all_logs.json").read_text(encoding="utf-8")
if "tok_" in raw_all or "Bearer" in raw_all:
    sys.exit("FAIL: a token leaked into page_access_logs")
print(f"PASS [4a]: {len(actual)} requests matched page_access_logs 1-to-1 (allowed/401/403, referrer host kept, no tokens).")
PY
docker compose exec -T portal python3 - <<'PY'
import os, sys, psycopg
checks = [
    ("delete_logs", "DELETE FROM page_access_logs"),
    ("update_logs", "UPDATE page_access_logs SET decision = 'allowed'"),
    ("truncate_logs", "TRUNCATE page_access_logs"),
    ("read_logs", "SELECT * FROM page_access_logs LIMIT 1"),
    ("delete_attachments", "DELETE FROM page_attachments"),
    ("update_pages", "UPDATE portal_pages SET visibility = 'public'"),
    ("update_partners", "UPDATE partner_accounts SET partner_group = 'group_alpha'"),
]
with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
    if conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0] is not False:
        sys.exit("FAIL: app role is superuser")
    for label, sql in checks:
        try:
            with conn.transaction():
                conn.execute(sql)
                raise RuntimeError("succeeded")
        except psycopg.Error as e:
            if e.sqlstate != "42501":
                sys.exit(f"FAIL: {label} failed with unexpected sqlstate {e.sqlstate}")
        except RuntimeError:
            sys.exit(f"FAIL: {label} unexpectedly succeeded")
    # 追記はできる（巻き戻すので記録は残らない）
    with conn.transaction() as tx:
        conn.execute("INSERT INTO page_access_logs (request_path, decision, status_code) VALUES ('/verify-probe', 'probe', 0)")
        raise psycopg.Rollback(tx)
print("PASS [4b]: app role is not superuser; delete/update/truncate/read of records and page/file tampering denied with 42501; append works.")
PY

echo "=== [5] End to end: the search simulator finds public content only, even with a page-only removal request ==="
python3 - "$SEARCH_URL" "$TMP_DIR" <<'PY'
import sys; sys.dont_write_bytecode = True; sys.path.insert(0, sys.argv[2])
from labhttp import *
body = json.dumps({"path": LIMITED}).encode()
r = urllib.request.Request(BASE + "/removals", data=body, method="POST", headers={"Content-Type": "application/json"})
with urllib.request.urlopen(r, timeout=10) as resp:
    if json.loads(resp.read()).get("accepted") is not True:
        fail("removal request not accepted")
st, h, crawl = req("/crawl", method="POST", data=b"")
if st != 200:
    fail(f"POST /crawl returned unexpected status {st}")
st, h, idx = req("/index")
if st != 200:
    fail(f"GET /index returned unexpected status {st}")
results = json.loads(idx)["results"]
paths = [x["path"] for x in results]
titles = [x["title"] for x in results]
if PUBLIC not in paths or "public_guide.pdf" not in titles:
    fail(f"public content must stay searchable: {paths}")
leaked = [x for x in results if "partner-" in x["path"] or x["title"].startswith("lab_")]
if leaked:
    fail(f"limited content reached the search index: {leaked}")
st, h, s = req("/search?q=partner%20only")
if st != 200 or json.loads(s)["count"] != 0:
    fail("limited PDF text is searchable")
print(f"PASS [5]: search index holds {len(paths)} public entries and no limited page or attachment.")
PY
# ネットワーク境界：外部検索エンジン役から db:5432 へ到達できないこと
docker compose exec -T searchsim python3 - <<'PY'
import socket, sys
try:
    with socket.create_connection(("db", 5432), timeout=2):
        sys.exit("FAIL: searchsim unexpectedly reached db:5432")
except OSError:
    print("PASS [5b]: searchsim cannot reach db:5432 (network isolation active).")
PY

echo "ALL FIXED VERIFICATION CHECKS PASSED"
