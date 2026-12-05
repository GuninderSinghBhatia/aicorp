-- 2026-12-04: agent personas (style only; see docs/agent-voice-and-meetings.md).
ALTER TABLE agents ADD COLUMN persona_json TEXT;
