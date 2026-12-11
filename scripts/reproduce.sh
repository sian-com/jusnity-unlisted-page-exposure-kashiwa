#!/usr/bin/env bash
# 脆弱な構成（main）で、限定公開ページの露出を再現する。
# 自分の PC（127.0.0.1）で起動したこのラボにだけ使うこと。
set -euo pipefail

cd "$(dirname "$0")/.."
PORT="${LAB_PORT:-23700}"
SEARCH_PORT="${LAB_SEARCH_PORT:-23701}"
BASE_URL="http://127.0.0.1:${PORT}"
SEARCH_URL="http://127.0.0.1:${SEARCH_PORT}"
LIMITED_PATH="/pages/partner-notice-x7k2q9"
SEARCH_REFERER="https://search.example.invalid/search?q=lab"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

wait_ready() {
  # $1=URL $2=このラボの識別子。別のサービスが同じポートにいたら止まる
  local i resp
  for i in $(seq 1 40); do
    resp="$(curl -fsS -m 2 "$1/ready" 2>/dev/null || true)"
    if printf '%s' "$resp" | python3 -c 'import sys,json; d=json.load(sys.stdin); sys.exit(0 if d.get("service")==sys.argv[1] else 1)' "$2" 2>/dev/null; then
      return 0
    fi
    sleep 1
  done
  return 1
}

echo "=== [0] Waiting for portal (${BASE_URL}) and search simulator (${SEARCH_URL}) ==="
if ! wait_ready "$BASE_URL" "jusnity-unlisted-portal-lab"; then
  echo "ERROR: jusnity-unlisted-portal-lab did not become ready on ${BASE_URL}" >&2
  exit 1
fi
if ! wait_ready "$SEARCH_URL" "jusnity-searchsim-lab"; then
  echo "ERROR: jusnity-searchsim-lab did not become ready on ${SEARCH_URL}" >&2
  exit 1
fi

echo "=== [1] Index layer: a removal request for the page is accepted, yet its attachments are still searchable ==="
body='{"path": "/pages/partner-notice-x7k2q9"}'
curl -fsS -m 5 -X POST -H 'Content-Type: application/json' --data "$body" "${SEARCH_URL}/removals" > "$TMP_DIR/removal.json"
curl -fsS -m 30 -X POST "${SEARCH_URL}/crawl" > "$TMP_DIR/crawl.json"
curl -fsS -m 5 "${SEARCH_URL}/index" > "$TMP_DIR/index.json"
curl -fsS -m 5 "${SEARCH_URL}/search?q=partner%20only" > "$TMP_DIR/search.json"

python3 - "$TMP_DIR" "$LIMITED_PATH" <<'PY'
import json, pathlib, sys
d = pathlib.Path(sys.argv[1]); limited = sys.argv[2]
removal = json.loads((d / "removal.json").read_text(encoding="utf-8"))
index = json.loads((d / "index.json").read_text(encoding="utf-8"))
search = json.loads((d / "search.json").read_text(encoding="utf-8"))
if removal.get("accepted") is not True:
    sys.exit("FAIL: removal request was not accepted")
paths = [r["path"] for r in index.get("results", [])]
titles = [r["title"] for r in index.get("results", [])]
if limited in paths:
    sys.exit("FAIL: expected the removed page itself to be hidden from the index")
for name in ("lab_spec_sheet.pdf", "lab_site_bundle.zip"):
    if name not in titles:
        sys.exit(f"FAIL: expected attachment {name} of the limited page to be indexed, titles={titles}")
if not any(r["title"] == "lab_spec_sheet.pdf" for r in search.get("results", [])):
    sys.exit("FAIL: expected the limited PDF to be found by a keyword search")
print(f"REPRODUCED [1a]: page removal accepted, but the limited PDF and zip stay in the search index (indexed={len(paths)}).")
PY
# 索引に載った経路と、noindex の有無（攻撃の確認のあとに見る）
curl -fsS -m 5 "${BASE_URL}/sitemap.xml" > "$TMP_DIR/sitemap.xml"
curl -sS -m 5 -D "$TMP_DIR/limited_hdr.txt" -o /dev/null "${BASE_URL}${LIMITED_PATH}"
python3 - "$TMP_DIR" "$LIMITED_PATH" <<'PY'
import pathlib, sys
d = pathlib.Path(sys.argv[1]); limited = sys.argv[2]
if limited not in (d / "sitemap.xml").read_text(encoding="utf-8"):
    sys.exit("FAIL: expected the limited page to be listed in sitemap.xml")
hdr = (d / "limited_hdr.txt").read_text(encoding="utf-8").lower()
if "noindex" in hdr:
    sys.exit("FAIL: expected no noindex header on the limited page")
print("REPRODUCED [1b]: the limited page is listed in sitemap.xml and carries no noindex.")
PY

echo "=== [2] Access-control layer: anyone who knows the URL gets the limited page and its zip ==="
code="$(curl -s -o "$TMP_DIR/limited.html" -w '%{http_code}' -m 5 "${BASE_URL}${LIMITED_PATH}")"
if [[ "$code" != "200" ]]; then
  echo "FAIL: expected unauthenticated limited page to return 200, got ${code}" >&2
  exit 1
fi
python3 - "$TMP_DIR/limited.html" > "$TMP_DIR/zip_path.txt" <<'PY'
import pathlib, re, sys
html = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
if "事業者向け資料：施設改修の仕様" not in html:
    sys.exit("FAIL: limited page body not served")
links = [h for h in re.findall(r'href="([^"]+)"', html) if h.endswith("/lab_site_bundle.zip")]
if len(links) != 1:
    sys.exit("FAIL: zip link not found on the limited page")
print(links[0])
PY
zip_path="$(cat "$TMP_DIR/zip_path.txt")"
code="$(curl -s -o "$TMP_DIR/bundle.zip" -w '%{http_code}' -m 5 "${BASE_URL}${zip_path}")"
if [[ "$code" != "200" ]]; then
  echo "FAIL: expected unauthenticated zip download to return 200, got ${code}" >&2
  exit 1
fi
echo "REPRODUCED [2]: no credentials were needed for ${LIMITED_PATH} or ${zip_path}."

echo "=== [3] Pre-publication check layer: the zip holds personal data, and the upload API accepts more of it ==="
python3 - "$TMP_DIR/bundle.zip" "$TMP_DIR/pii_upload.zip" <<'PY'
import io, sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as zf:
    text = "".join(zf.read(n).decode("utf-8") for n in zf.namelist())
for marker in ("山田 太郎", "東京都サンプル区", "090-0000-0012", "印影"):
    if marker not in text:
        sys.exit(f"FAIL: expected fictional personal data marker {marker!r} inside the zip")
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    zf.writestr("list/contacts.csv", "氏名,住所,電話,メール\n中村 彩,東京都サンプル区サンプル三丁目5-5,090-0000-0091,aya.nakamura@example.invalid\n".encode("utf-8"))
open(sys.argv[2], "wb").write(buf.getvalue())
print("REPRODUCED [3a]: the published zip contains fictional names, addresses, contacts and seal marks.")
PY
code="$(curl -s -o "$TMP_DIR/upload.json" -w '%{http_code}' -m 10 -X POST \
  -H "Authorization: Bearer tok_staff_editor" -H "Content-Type: application/zip" \
  --data-binary "@$TMP_DIR/pii_upload.zip" \
  "${BASE_URL}/admin/api/pages/partner-notice-x7k2q9/attachments?filename=lab_contacts_list.zip")"
if [[ "$code" != "201" ]]; then
  echo "FAIL: expected the upload API to accept a zip with personal data on main, got ${code}" >&2
  exit 1
fi
echo "REPRODUCED [3b]: the upload API published a zip with personal data without any check (HTTP 201)."

echo "=== [4] Access-record layer: zip downloads are not recorded, and the app role can erase the records ==="
start_max_id="$(docker compose exec -T db psql -U postgres -d lab_portal -t -A -c "SELECT coalesce(max(log_id), 0) FROM page_access_logs;")"
curl -fsS -m 5 -H "Referer: ${SEARCH_REFERER}" -o /dev/null "${BASE_URL}${LIMITED_PATH}"
curl -fsS -m 5 -H "Referer: ${SEARCH_REFERER}" -o /dev/null "${BASE_URL}${zip_path}"
docker compose exec -T db psql -U postgres -d lab_portal -t -A \
  -c "SELECT coalesce(json_agg(t)::text, '[]') FROM (SELECT request_path, decision, status_code, referrer_host FROM page_access_logs WHERE log_id > ${start_max_id} ORDER BY log_id) t;" \
  > "$TMP_DIR/new_logs.json"
python3 - "$TMP_DIR/new_logs.json" "$LIMITED_PATH" "$zip_path" <<'PY'
import json, pathlib, sys
rows = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8").strip() or "[]")
limited, zip_path = sys.argv[2], sys.argv[3]
page_rows = [r for r in rows if r["request_path"] == limited]
file_rows = [r for r in rows if r["request_path"].startswith("/files/")]
if len(page_rows) != 1 or page_rows[0]["referrer_host"] != "search.example.invalid":
    sys.exit(f"FAIL: expected exactly one page row with the search referrer, got {rows}")
if file_rows:
    sys.exit(f"FAIL: expected no record of the zip download on main, got {file_rows}")
print(f"REPRODUCED [4a]: the page view was recorded, but the download of {zip_path} left no record.")
PY
docker compose exec -T portal python3 - > "$TMP_DIR/tamper.txt" <<'PY'
import os, psycopg
with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
    cur = conn.execute("DELETE FROM page_access_logs")
    print(cur.rowcount)
    conn.rollback()
PY
tamper="$(cat "$TMP_DIR/tamper.txt")"
if ! [[ "$tamper" =~ ^[0-9]+$ ]] || [[ "$tamper" -lt 1 ]]; then
  echo "FAIL: expected the app role to be able to delete access records on main, got '${tamper}'" >&2
  exit 1
fi
echo "REPRODUCED [4b]: the app role could delete ${tamper} access record(s) (rolled back)."
echo "ALL VULNERABILITY REPRODUCTION CHECKS PASSED"
