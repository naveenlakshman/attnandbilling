CREATE TABLE IF NOT EXISTS lms_program_shares (
    id CHAR(32) NOT NULL PRIMARY KEY,
    program_id INT NOT NULL,
    recipient_institute_id BIGINT NOT NULL,
    allow_copy TINYINT NOT NULL DEFAULT 0,
    UNIQUE KEY uq_lms_program_share (program_id, recipient_institute_id),
    KEY idx_lms_program_share_recipient (recipient_institute_id),
    CONSTRAINT fk_lms_program_share_program FOREIGN KEY (program_id) REFERENCES lms_programs(id) ON DELETE CASCADE,
    CONSTRAINT fk_lms_program_share_recipient FOREIGN KEY (recipient_institute_id) REFERENCES institutes(id) ON DELETE CASCADE
);
