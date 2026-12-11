-- 教材用のお知らせポータル（架空データのみ）

CREATE TABLE portal_pages (
    page_id       serial PRIMARY KEY,
    slug          text NOT NULL UNIQUE,
    title         text NOT NULL,
    body          text NOT NULL,
    visibility    text NOT NULL CHECK (visibility IN ('public', 'limited')),
    partner_group text,
    published     boolean NOT NULL DEFAULT TRUE
);

CREATE TABLE page_attachments (
    attachment_id serial PRIMARY KEY,
    page_id       integer NOT NULL REFERENCES portal_pages(page_id),
    filename      text NOT NULL,
    content_type  text NOT NULL,
    data          bytea NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now()
);

-- 事業者アカウント（限定公開ページの相手先）。トークンは SHA-256 の値だけを持つ
CREATE TABLE partner_accounts (
    account_id    serial PRIMARY KEY,
    partner_ref   text NOT NULL UNIQUE,
    partner_group text NOT NULL,
    token_sha256  text NOT NULL UNIQUE
);

-- 掲載作業をする職員
CREATE TABLE staff_accounts (
    staff_id      serial PRIMARY KEY,
    staff_ref     text NOT NULL UNIQUE,
    token_sha256  text NOT NULL UNIQUE
);

-- ページへのアクセス記録
CREATE TABLE page_access_logs (
    log_id        bigserial PRIMARY KEY,
    accessed_at   timestamptz NOT NULL DEFAULT now(),
    request_path  text NOT NULL,
    actor_ref     text,
    decision      text NOT NULL,
    status_code   integer NOT NULL,
    referrer_host text
);

INSERT INTO portal_pages (slug, title, body, visibility, partner_group) VALUES
  ('city-news', '窓口の受付時間のお知らせ', '窓口の受付時間と休日の案内です（教材用の架空ページ）。', 'public', NULL),
  ('event-guide', '催しの案内', '季節の催しの案内です（教材用の架空ページ）。', 'public', NULL),
  ('partner-notice-x7k2q9', '事業者向け資料：施設改修の仕様（限定公開）',
   '施設改修に参加する事業者向けの資料です。仕様書と図面一式を掲載しています。', 'limited', 'group_alpha'),
  ('partner-memo-m4p8r1', '事業者向け資料：打合せ日程（限定公開）',
   '別の事業者グループ向けの打合せ日程です。', 'limited', 'group_bravo');

INSERT INTO partner_accounts (partner_ref, partner_group, token_sha256) VALUES
  ('partner_alpha', 'group_alpha', encode(sha256(convert_to('tok_partner_alpha', 'UTF8')), 'hex')),
  ('partner_bravo', 'group_bravo', encode(sha256(convert_to('tok_partner_bravo', 'UTF8')), 'hex'));

INSERT INTO staff_accounts (staff_ref, token_sha256) VALUES
  ('staff_editor', encode(sha256(convert_to('tok_staff_editor', 'UTF8')), 'hex'));

-- アプリの接続ロール：必要な操作だけを許す（修正：アクセス記録層）
CREATE ROLE lab_app LOGIN PASSWORD 'lab_app_demo_pass' NOSUPERUSER NOCREATEDB NOCREATEROLE;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO lab_app;
GRANT SELECT ON portal_pages, partner_accounts, staff_accounts TO lab_app;
GRANT SELECT, INSERT ON page_attachments TO lab_app;
GRANT USAGE ON SEQUENCE page_attachments_attachment_id_seq TO lab_app;
-- アクセス記録は追記だけ（読み取り・書き換え・削除・TRUNCATE はできない）
GRANT INSERT ON page_access_logs TO lab_app;
GRANT USAGE ON SEQUENCE page_access_logs_log_id_seq TO lab_app;
