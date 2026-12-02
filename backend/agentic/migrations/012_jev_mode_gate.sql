-- Cổng chọn chế độ (phase 'mode'): Jev quyết định tin nhắn ở chế độ thường có bắt đầu thẳng ở chế độ Plan không.
-- Một lần mỗi lượt chạy, đếm riêng để không lấy mất lượt của cổng định tuyến đọc (routing) trong cùng lượt.
ALTER TABLE agent_jev_runs ADD COLUMN IF NOT EXISTS mode_gate integer NOT NULL DEFAULT 0
    CHECK (mode_gate BETWEEN 0 AND 1);
ALTER TABLE agent_jev_evaluations DROP CONSTRAINT IF EXISTS agent_jev_evaluations_phase_check;
ALTER TABLE agent_jev_evaluations ADD CONSTRAINT agent_jev_evaluations_phase_check
    CHECK (phase IN ('routing','local','final','mode'));
