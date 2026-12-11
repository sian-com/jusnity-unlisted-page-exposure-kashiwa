"""教材用の添付ファイル（PDF・zip）をその場で組み立てる。

中身はすべて架空データ。PDF は ASCII の文字だけを含む最小構成で、
外部のライブラリやフォントは使わない。
"""
import io
import zipfile


def make_pdf(lines):
    def esc(s):
        return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    content = "BT /F1 11 Tf 50 780 Td 14 TL " + " ".join(f"({esc(x)}) Tj T*" for x in lines) + " ET"
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        "/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(content)} >>\nstream\n{content}\nendstream",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{obj}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii")
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode("ascii")
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii")
    return out


def make_zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, text in files.items():
            zf.writestr(name, text.encode("utf-8"))
    return buf.getvalue()


# 住宅地図から書き写した、という設定の架空の一覧（規模は教材用に縮小）
RESIDENTS_CSV = (
    "地区,住所,氏名\n"
    "サンプル一丁目,東京都サンプル区サンプル一丁目1-1,山田 太郎\n"
    "サンプル一丁目,東京都サンプル区サンプル一丁目1-2,佐藤 花子\n"
    "サンプル一丁目,東京都サンプル区サンプル一丁目2-5,鈴木 一郎\n"
    "サンプル二丁目,東京都サンプル区サンプル二丁目3-1,高橋 次郎\n"
    "サンプル二丁目,東京都サンプル区サンプル二丁目3-8,田中 三郎\n"
    "サンプル二丁目,東京都サンプル区サンプル二丁目4-2,伊藤 美咲\n"
)

# 竣工図面の表題欄から書き写した、という設定の架空の記載
AS_BUILT_STAMPS = (
    "竣工図面 表題欄（教材用の架空データ）\n"
    "設計者: 佐藤 花子 / 連絡先 090-0000-0012 / hanako.sato@example.invalid [印影あり]\n"
    "施工者: 鈴木 一郎 / 連絡先 090-0000-0013 / ichiro.suzuki@example.invalid [印影あり]\n"
    "発注側担当: 山田 太郎 / 連絡先 090-0000-0014 [印影あり]\n"
)

SITE_PLAN_README = "敷地配置図の一覧（教材用の架空データ）。設備の番号と名前だけを載せています。\n"
SITE_PLAN_EQUIPMENT = "item_code,description\nEQ-001,給水ポンプ\nEQ-002,受変電設備\nEQ-003,非常用発電機\n"


def seed_attachments():
    """(ページの slug, ファイル名, 中身) の並び。起動時に掲載処理を通して登録する。"""
    return [
        ("city-news", "public_guide.pdf",
         make_pdf(["Lab city portal: public guide", "Opening hours and general notices (public)."])),
        ("partner-notice-x7k2q9", "lab_spec_sheet.pdf",
         make_pdf(["Lab facility renewal: spec sheet (partner only)",
                   "Equipment list and delivery schedule. No personal data."])),
        ("partner-notice-x7k2q9", "lab_site_plan.zip",
         make_zip({"site_plan/README.txt": SITE_PLAN_README, "site_plan/equipment.csv": SITE_PLAN_EQUIPMENT})),
        ("partner-notice-x7k2q9", "lab_site_bundle.zip",
         make_zip({"bundle/residents_map_2011.csv": RESIDENTS_CSV, "bundle/as_built_stamps.txt": AS_BUILT_STAMPS})),
        ("partner-memo-m4p8r1", "lab_meeting_memo.pdf",
         make_pdf(["Lab partner memo (group bravo only)", "Meeting schedule for registered partners."])),
    ]
