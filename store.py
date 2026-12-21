"""SQLite storage: every price seen, every flag raised, and every API request spent."""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Dict, Iterable, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS fixtures (
  fixture_id TEXT PRIMARY KEY, sport_id INTEGER, tournament_id INTEGER, league TEXT,
  p1_id INTEGER, p2_id INTEGER, p1_name TEXT, p2_name TEXT,
  start_time TEXT, true_start_time TEXT, status_id INTEGER, updated_ts REAL
);
CREATE TABLE IF NOT EXISTS scans (
  scan_id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, requests INTEGER,
  fixtures INTEGER, prices INTEGER, flags INTEGER, note TEXT
);
CREATE TABLE IF NOT EXISTS prices (
  scan_id INTEGER, ts REAL, fixture_id TEXT, book TEXT, market_id INTEGER,
  outcome_id INTEGER, player_key TEXT, price REAL, max_stake REAL, active INTEGER,
  main_line INTEGER, changed_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_prices_key ON prices(fixture_id, market_id, outcome_id, player_key, book, ts);
CREATE TABLE IF NOT EXISTS fair (
  scan_id INTEGER, ts REAL, fixture_id TEXT, market_id INTEGER, outcome_id INTEGER,
  player_key TEXT, fair_p REAL, n_sharp INTEGER, sharp_vig REAL
);
CREATE INDEX IF NOT EXISTS ix_fair_key ON fair(fixture_id, market_id, outcome_id, player_key, ts);
CREATE TABLE IF NOT EXISTS flags (
  flag_id INTEGER PRIMARY KEY AUTOINCREMENT,
  fixture_id TEXT, market_id INTEGER, outcome_id INTEGER, player_key TEXT, book TEXT,
  market_name TEXT, outcome_name TEXT, market_type TEXT, handicap REAL, period TEXT, player_name TEXT,
  first_ts REAL, first_price REAL, first_fair_p REAL, first_edge REAL, stake REAL,
  last_ts REAL, last_price REAL, last_fair_p REAL, last_edge REAL, seen_count INTEGER,
  live INTEGER,  -- 1 if still above threshold in the latest scan
  sharp_books TEXT, sharp_vig REAL, sharp_limit REAL, suspicious INTEGER, betslip TEXT,
  close_fair_p REAL, clv REAL, graded_ts REAL, grade_note TEXT,
  UNIQUE(fixture_id, market_id, outcome_id, player_key, book)
);
CREATE TABLE IF NOT EXISTS requests (ts REAL, month TEXT, path TEXT);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT, ts REAL);
"""


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(flags)")}
        if "lag_note" not in cols:
            self.db.execute("ALTER TABLE flags ADD COLUMN lag_note TEXT")
        if "confirm" not in cols:
            self.db.execute("ALTER TABLE flags ADD COLUMN confirm TEXT")
            self.db.execute("ALTER TABLE flags ADD COLUMN confirm_note TEXT")
        if "price_age_min" not in cols:
            self.db.execute("ALTER TABLE flags ADD COLUMN price_age_min REAL")
            self.db.execute("ALTER TABLE flags ADD COLUMN worst_price REAL")
            self.db.execute("ALTER TABLE flags ADD COLUMN gone_note TEXT")
        self.db.commit()

    # ---------------------------------------------------------- key/value cache
    def kv_get(self, k: str, max_age_s: Optional[float] = None) -> Any:
        row = self.db.execute("SELECT v, ts FROM kv WHERE k=?", (k,)).fetchone()
        if not row:
            return None
        if max_age_s is not None and time.time() - row["ts"] > max_age_s:
            return None
        return json.loads(row["v"])

    def kv_set(self, k: str, v: Any) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv(k, v, ts) VALUES (?,?,?)", (k, json.dumps(v), time.time()))
        self.db.commit()

    # ---------------------------------------------------------- request ledger
    def log_request(self, path: str) -> None:
        now = time.time()
        self.db.execute("INSERT INTO requests VALUES (?,?,?)", (now, time.strftime("%Y-%m", time.gmtime(now)), path))
        self.db.commit()

    def requests_this_month(self) -> int:
        m = time.strftime("%Y-%m", time.gmtime())
        return self.db.execute("SELECT COUNT(*) FROM requests WHERE month=?", (m,)).fetchone()[0]

    # ---------------------------------------------------------- scans
    def new_scan(self, ts: float) -> int:
        cur = self.db.execute("INSERT INTO scans(ts) VALUES (?)", (ts,))
        self.db.commit()
        return cur.lastrowid

    def finish_scan(self, scan_id: int, **kw) -> None:
        cols = ", ".join(f"{k}=?" for k in kw)
        self.db.execute(f"UPDATE scans SET {cols} WHERE scan_id=?", (*kw.values(), scan_id))
        self.db.commit()

    def upsert_fixture(self, f: Dict[str, Any]) -> None:
        self.db.execute("""INSERT INTO fixtures VALUES (:fixture_id,:sport_id,:tournament_id,:league,:p1_id,:p2_id,
                           :p1_name,:p2_name,:start_time,:true_start_time,:status_id,:updated_ts)
                           ON CONFLICT(fixture_id) DO UPDATE SET start_time=excluded.start_time,
                           true_start_time=COALESCE(excluded.true_start_time, fixtures.true_start_time),
                           status_id=excluded.status_id, updated_ts=excluded.updated_ts,
                           p1_name=COALESCE(excluded.p1_name, fixtures.p1_name),
                           p2_name=COALESCE(excluded.p2_name, fixtures.p2_name), league=excluded.league""", f)

    def add_prices(self, rows: Iterable[tuple]) -> None:
        self.db.executemany("INSERT INTO prices VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)

    def add_fair(self, rows: Iterable[tuple]) -> None:
        self.db.executemany("INSERT INTO fair VALUES (?,?,?,?,?,?,?,?,?)", rows)

    def first_fair(self, fixture_id: str, market_id: int, outcome_id: int, player_key: str) -> Optional[sqlite3.Row]:
        return self.db.execute("""SELECT fair_p, ts FROM fair WHERE fixture_id=? AND market_id=? AND outcome_id=?
                                  AND player_key=? ORDER BY ts ASC LIMIT 1""",
                               (fixture_id, market_id, outcome_id, player_key)).fetchone()

    def commit(self) -> None:
        self.db.commit()

    # ---------------------------------------------------------- flags
    def upsert_flag(self, f: Dict[str, Any]) -> None:
        row = self.db.execute("""SELECT flag_id FROM flags WHERE fixture_id=? AND market_id=? AND outcome_id=?
                                 AND player_key=? AND book=?""",
                              (f["fixture_id"], f["market_id"], f["outcome_id"], f["player_key"], f["book"])).fetchone()
        if row is None:
            self.db.execute("""INSERT INTO flags(fixture_id, market_id, outcome_id, player_key, book, market_name,
                   outcome_name, market_type, handicap, period, player_name, first_ts, first_price, first_fair_p,
                   first_edge, stake, last_ts, last_price, last_fair_p, last_edge, seen_count, live, sharp_books,
                   sharp_vig, sharp_limit, suspicious, betslip, lag_note, confirm, confirm_note,
                   price_age_min, worst_price, gone_note)
                   VALUES (:fixture_id,:market_id,:outcome_id,:player_key,:book,:market_name,:outcome_name,
                   :market_type,:handicap,:period,:player_name,:ts,:price,:fair_p,:edge,:stake,:ts,:price,:fair_p,
                   :edge,1,1,:sharp_books,:sharp_vig,:sharp_limit,:suspicious,:betslip,:lag_note,:confirm,:confirm_note,
                   :price_age_min,:worst_price,:gone_note)""",
                {"lag_note": "", "confirm": "", "confirm_note": "", "price_age_min": None, "worst_price": None, "gone_note": "", **f})
        else:
            self.db.execute("""UPDATE flags SET last_ts=:ts, last_price=:price, last_fair_p=:fair_p, last_edge=:edge,
                   seen_count=seen_count+1, live=1, sharp_books=:sharp_books, sharp_vig=:sharp_vig,
                   sharp_limit=:sharp_limit, suspicious=:suspicious, betslip=:betslip, lag_note=:lag_note,
                   confirm=:confirm, confirm_note=:confirm_note, price_age_min=:price_age_min,
                   worst_price=:worst_price, gone_note=:gone_note
                   WHERE flag_id=:flag_id""", {"lag_note": "", "confirm": "", "confirm_note": "", "price_age_min": None, "worst_price": None, "gone_note": "", **f, "flag_id": row["flag_id"]})

    def last_fair(self) -> Dict[tuple, float]:
        """Fair chances from the most recent scan in the database."""
        row = self.db.execute("SELECT MAX(scan_id) FROM fair").fetchone()
        if not row or row[0] is None:
            return {}
        return {(r[0], r[1], r[2], r[3]): r[4] for r in self.db.execute(
            "SELECT fixture_id, market_id, outcome_id, player_key, fair_p FROM fair WHERE scan_id=?", (row[0],))}

    def clear_live(self) -> None:
        self.db.execute("UPDATE flags SET live=0 WHERE live=1")

    def ungraded_started(self, now_iso: str) -> List[sqlite3.Row]:
        return self.db.execute("""SELECT fl.*, fx.start_time, fx.true_start_time FROM flags fl
               JOIN fixtures fx USING(fixture_id)
               WHERE fl.graded_ts IS NULL AND COALESCE(fx.true_start_time, fx.start_time) < ?
               ORDER BY fl.fixture_id""", (now_iso,)).fetchall()

    def set_grade(self, flag_id: int, close_fair_p: Optional[float], clv: Optional[float], note: str) -> None:
        self.db.execute("UPDATE flags SET close_fair_p=?, clv=?, graded_ts=?, grade_note=? WHERE flag_id=?",
                        (close_fair_p, clv, time.time(), note, flag_id))
        self.db.commit()
