-- Saved auto-test papers can total a decimal (e.g. 12.5 marks).
-- total_marks was integer, so saving such a paper failed.
-- Safe to re-run: integer values convert to numeric unchanged.
ALTER TABLE sgs_question_papers
  ALTER COLUMN total_marks TYPE numeric(6, 2);
