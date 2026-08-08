-- ══════════════════════════════════════════════════════
-- Smart Parking System — Integrated SQL Schema
-- Single database: smart_parking6
-- vehicle_id = SCANNED PLATE NUMBER (e.g. TN09AB1234)
-- ══════════════════════════════════════════════════════

CREATE DATABASE IF NOT EXISTS smart_parking10;
USE smart_parking10;

-- ── vehicles table ────────────────────────────────────
-- vehicle_id IS the scanned plate (e.g. TN09AB1234)
-- If OCR fails, a fallback ID like VH123456 is used
CREATE TABLE IF NOT EXISTS vehicles (
  vehicle_id          VARCHAR(20)  PRIMARY KEY,
  slot_number         INT          DEFAULT 1,
  entry_time          DATETIME,
  exit_time           DATETIME,
  duration_mins       FLOAT        DEFAULT 0,
  fare_amount         DECIMAL(10,2),
  payment_status      ENUM('pending','paid') DEFAULT 'pending',
  razorpay_order_id   VARCHAR(100),
  razorpay_payment_id VARCHAR(100),
  created_at          TIMESTAMP    DEFAULT CURRENT_TIMESTAMP
);

-- ── slots table ───────────────────────────────────────
CREATE TABLE IF NOT EXISTS slots (
  id            INT AUTO_INCREMENT PRIMARY KEY,
  slot_number   INT         NOT NULL,
  vehicle_id    VARCHAR(20),          -- links to vehicles.vehicle_id (= plate)
  entry_time    DATETIME    NOT NULL,
  exit_time     DATETIME    DEFAULT NULL,
  duration_mins FLOAT       DEFAULT NULL,
  fare          FLOAT       DEFAULT NULL,
  status        VARCHAR(20) DEFAULT 'OCCUPIED'
);

-- ── Useful queries ────────────────────────────────────

-- Currently parked vehicles (with plate numbers)
SELECT vehicle_id AS plate, slot_number, entry_time, payment_status
FROM vehicles WHERE payment_status = 'pending'
ORDER BY entry_time DESC;

-- Slot occupancy overview
SELECT slot_number, vehicle_id AS plate, entry_time, status
FROM slots ORDER BY slot_number;

-- Payment history
SELECT vehicle_id AS plate, slot_number, entry_time, exit_time,
       duration_mins, fare_amount, payment_status, razorpay_payment_id
FROM vehicles ORDER BY created_at DESC LIMIT 20;

-- Clear all (use /clear endpoint or uncomment below)
-- DELETE FROM vehicles;
truncate slots
select * from slots