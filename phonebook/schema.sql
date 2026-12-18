-- XML-telefoonboek voor Cisco en Yealink
-- Uitvoeren met: mysql -u root -p < schema.sql

CREATE DATABASE IF NOT EXISTS phonebook CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE phonebook;

CREATE TABLE IF NOT EXISTS contacts (
    id          INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    name        VARCHAR(64)  NOT NULL,
    grp         VARCHAR(32)  NOT NULL DEFAULT 'Overig',   -- bv. Intern, Familie, Overig
    office      VARCHAR(32)  NULL,                        -- werk / toestel
    mobile      VARCHAR(32)  NULL,
    other       VARCHAR(32)  NULL,                        -- thuis / overig
    sort_order  INT          NOT NULL DEFAULT 100,
    active      TINYINT(1)   NOT NULL DEFAULT 1,
    source      ENUM('manual','google') NOT NULL DEFAULT 'manual',
    google_id   VARCHAR(64)  NULL,                        -- people/c123... (Google resourceName)
    updated_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_google (google_id),
    KEY idx_grp (grp, sort_order, name),
    KEY idx_name (name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Alleen-lezen gebruiker voor de webserver
CREATE USER IF NOT EXISTS 'phonebook'@'localhost' IDENTIFIED BY 'wijzig-mij';
GRANT SELECT ON phonebook.* TO 'phonebook'@'localhost';
-- Gebruiker voor de Google-import (mag schrijven)
CREATE USER IF NOT EXISTS 'phonebook_import'@'localhost' IDENTIFIED BY 'wijzig-mij-ook';
GRANT SELECT, INSERT, UPDATE ON phonebook.contacts TO 'phonebook_import'@'localhost';
FLUSH PRIVILEGES;

-- Interne toestellen
INSERT INTO contacts (name, grp, office, sort_order) VALUES
    ('Huiskamer',          'Intern', '402', 10),
    ('Slaapkamer Michiel', 'Intern', '400', 20),
    ('Berbel',             'Intern', '200', 30),
    ('Irven en Maud',      'Intern', '300', 40),
    ('Kantoor',            'Intern', '600', 50);
