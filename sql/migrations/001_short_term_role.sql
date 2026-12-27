-- ============================================================
-- 迁移 001：扩展 short_term_messages.role 长度
--
-- 背景：旧库中 role 为 VARCHAR(10)，写入较长角色名（例如前端统一使用的
--       assistant 前缀变体）时会报 "Data too long for column 'role'"。
-- 影响：仅放宽列长度，不改数据、不删表，可重复执行。
-- 执行：mysql -u root -p travel_rag < sql/migrations/001_short_term_role.sql
-- 回滚：无需回滚（放宽长度不影响既有数据；如需收紧须先确认无超长值）。
-- ============================================================

USE travel_rag;

ALTER TABLE short_term_messages
    MODIFY COLUMN role VARCHAR(20) NOT NULL COMMENT '消息角色：user 或 assistant';