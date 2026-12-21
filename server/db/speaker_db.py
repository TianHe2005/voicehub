#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
说话人数据库层: MySQL 优先 → SQLite fallback

功能:
  speakers          - 已注册说话人 (含 192 维 embedding)
  conversation_logs - 对话记录 (谁、在哪个方位、什么时间说的)
  sessions          - 会议/对话会话

连接策略:
  1. 优先使用 pymysql 连 MySQL (如果装了且能连上)
  2. fallback 到本地 SQLite 文件 (data/speaker_recognition.db)
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

import numpy as np

# ---- 数据库连接配置 (MySQL, 可通过环境变量覆盖) ----
DB_HOST = os.environ.get("SR_DB_HOST", "127.0.0.1")
DB_PORT = int(os.environ.get("SR_DB_PORT", "3306"))
DB_USER = os.environ.get("SR_DB_USER", "root")
DB_PASSWORD = os.environ.get("SR_DB_PASSWORD", "123456")
DB_NAME = os.environ.get("SR_DB_NAME", "speaker_recognition")
DB_CHARSET = "utf8mb4"

# SQLite fallback 路径
_SQLITE_PATH = Path(__file__).resolve().parent / "data" / "speaker_recognition.db"


class SpeakerDB:
    """说话人数据库 (MySQL / SQLite 双后端, 线程安全)"""

    def __init__(self,
                 host: str = DB_HOST,
                 port: int = DB_PORT,
                 user: str = DB_USER,
                 password: str = DB_PASSWORD,
                 database: str = DB_NAME):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.database = database
        self._lock = threading.Lock()
        self._conn = None
        self._available = False
        self._backend = None       # "mysql" | "sqlite" | None
        self._err_msg = ""
        self._sqlite_path = _SQLITE_PATH

    # -------------------- 连接管理 --------------------
    def connect(self) -> bool:
        """尝试 MySQL → fallback SQLite"""
        # 1) 尝试 MySQL
        try:
            import pymysql  # noqa
            return self._connect_mysql()
        except ImportError:
            pass  # pymysql 没装, 走 SQLite
        except Exception as e:
            # MySQL 有但连不上
            self._err_msg = f"MySQL 不可用: {e}; 尝试 SQLite fallback..."

        # 2) fallback SQLite
        return self._connect_sqlite()

    def _connect_mysql(self) -> bool:
        import pymysql
        # 先连 MySQL (不指定库) 创建数据库
        conn = pymysql.connect(
            host=self.host, port=self.port,
            user=self.user, password=self.password,
            charset=DB_CHARSET, autocommit=True,
        )
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{self.database}` "
                f"DEFAULT CHARACTER SET {DB_CHARSET}"
            )
        conn.close()
        # 再连指定库建表
        self._conn = pymysql.connect(
            host=self.host, port=self.port,
            user=self.user, password=self.password,
            database=self.database, charset=DB_CHARSET,
            autocommit=True,
        )
        self._backend = "mysql"
        self._available = True
        self._err_msg = ""
        self._create_tables()
        return True

    def _connect_sqlite(self) -> bool:
        """fallback: 使用本地 SQLite 文件"""
        try:
            self._sqlite_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(
                str(self._sqlite_path),
                check_same_thread=False,
                detect_types=sqlite3.PARSE_DECLTYPES,
            )
            self._conn.row_factory = sqlite3.Row
            self._backend = "sqlite"
            self._available = True
            self._err_msg = "SQLite fallback (pymysql 不可用)"
            self._create_tables()
            return True
        except Exception as e:
            self._available = False
            self._err_msg = f"SQLite 连接失败: {e}"
            return False

    def _get_conn(self):
        """获取可用连接 (自动重连)"""
        with self._lock:
            if self._conn is not None:
                if self._backend == "mysql":
                    try:
                        self._conn.ping(reconnect=True)
                        return self._conn
                    except Exception:
                        self._conn = None
                else:
                    # SQLite: 验证连接仍 alive
                    try:
                        self._conn.execute("SELECT 1")
                        return self._conn
                    except Exception:
                        self._conn = None
            # 重连
            return self.connect() and self._conn or None

    @property
    def available(self) -> bool:
        return self._available

    @property
    def error(self) -> str:
        return self._err_msg

    @property
    def backend(self) -> Optional[str]:
        """当前后端: 'mysql' / 'sqlite' / None"""
        return self._backend

    # -------------------- 建表 --------------------
    def _create_tables(self):
        if self._conn is None:
            return
        with self._lock:
            if self._backend == "mysql":
                self._create_tables_mysql()
            else:
                self._create_tables_sqlite()

    def _create_tables_mysql(self):
        c = self._conn
        with c.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS `speakers` (
                    `id` INT AUTO_INCREMENT PRIMARY KEY,
                    `name` VARCHAR(100) NOT NULL,
                    `embedding` JSON NOT NULL,
                    `wav_path` VARCHAR(500) DEFAULT '',
                    `description` VARCHAR(500) DEFAULT '',
                    `created_at` DATETIME DEFAULT CURRENT_TIMESTAMP,
                    `updated_at` DATETIME DEFAULT CURRENT_TIMESTAMP
                        ON UPDATE CURRENT_TIMESTAMP
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS `sessions` (
                    `id` VARCHAR(64) PRIMARY KEY,
                    `start_time` DATETIME NOT NULL,
                    `end_time` DATETIME NULL,
                    `description` VARCHAR(500) DEFAULT '',
                    `log_count` INT DEFAULT 0,
                    `created_at` DATETIME DEFAULT CURRENT_TIMESTAMP
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS `conversation_logs` (
                    `id` INT AUTO_INCREMENT PRIMARY KEY,
                    `session_id` VARCHAR(64) NOT NULL,
                    `speaker_id` INT NULL,
                    `speaker_name` VARCHAR(100) NOT NULL,
                    `azimuth` FLOAT DEFAULT -1,
                    `confidence` FLOAT DEFAULT 0,
                    `audio_duration` FLOAT DEFAULT 0,
                    `start_time` DATETIME NOT NULL,
                    `infer_ms` FLOAT DEFAULT 0,
                    `is_unknown` TINYINT DEFAULT 0,
                    `vad_active` TINYINT DEFAULT 1,
                    `created_at` DATETIME DEFAULT CURRENT_TIMESTAMP,
                    INDEX `idx_session` (`session_id`),
                    INDEX `idx_speaker` (`speaker_id`),
                    INDEX `idx_time` (`start_time`)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """)

    def _create_tables_sqlite(self):
        c = self._conn
        c.execute("""
            CREATE TABLE IF NOT EXISTS speakers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                embedding TEXT NOT NULL,
                wav_path TEXT DEFAULT '',
                description TEXT DEFAULT '',
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                start_time DATETIME NOT NULL,
                end_time DATETIME,
                description TEXT DEFAULT '',
                log_count INTEGER DEFAULT 0,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS conversation_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                speaker_id INTEGER,
                speaker_name TEXT NOT NULL,
                azimuth REAL DEFAULT -1,
                confidence REAL DEFAULT 0,
                audio_duration REAL DEFAULT 0,
                start_time DATETIME NOT NULL,
                infer_ms REAL DEFAULT 0,
                is_unknown INTEGER DEFAULT 0,
                vad_active INTEGER DEFAULT 1,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)

    # -------------------- 说话人 CRUD --------------------
    def add_speaker(self, name: str, embedding: np.ndarray,
                    wav_path: str = "", description: str = "") -> dict:
        conn = self._get_conn()
        if conn is None:
            return {"ok": False, "msg": f"数据库不可用: {self._err_msg}"}
        emb_list = embedding.flatten().astype(float).tolist()
        with self._lock:
            if self._backend == "mysql":
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO speakers (name, embedding, wav_path, description) "
                        "VALUES (%s, %s, %s, %s)",
                        (name, json.dumps(emb_list), wav_path, description),
                    )
                    sid = cur.lastrowid
            else:
                cur = conn.execute(
                    "INSERT INTO speakers (name, embedding, wav_path, description) "
                    "VALUES (?, ?, ?, ?)",
                    (name, json.dumps(emb_list), wav_path, description),
                )
                conn.commit()
                sid = cur.lastrowid
        return {"ok": True, "id": sid, "name": name,
                "msg": f"已注册说话人: {name}"}

    def get_speakers(self) -> list:
        conn = self._get_conn()
        if conn is None:
            return []
        with self._lock:
            if self._backend == "mysql":
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT id, name, wav_path, description, created_at "
                        "FROM speakers ORDER BY id"
                    )
                    rows = cur.fetchall()
            else:
                cur = conn.execute(
                    "SELECT id, name, wav_path, description, created_at "
                    "FROM speakers ORDER BY id"
                )
                rows = cur.fetchall()
        result = []
        for r in rows:
            row = tuple(r)
            result.append({
                "id": row[0], "name": row[1],
                "wav_path": row[2] or "",
                "description": row[3] or "",
                "created_at": str(row[4]) if row[4] else "",
            })
        return result

    def get_speaker_embeddings(self) -> list:
        conn = self._get_conn()
        if conn is None:
            return []
        with self._lock:
            if self._backend == "mysql":
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT id, name, embedding FROM speakers ORDER BY id"
                    )
                    rows = cur.fetchall()
            else:
                cur = conn.execute(
                    "SELECT id, name, embedding FROM speakers ORDER BY id"
                )
                rows = cur.fetchall()
        result = []
        for r in rows:
            row = tuple(r)
            try:
                emb = np.array(json.loads(row[2]), dtype=np.float32)
            except Exception:
                continue
            result.append({"id": row[0], "name": row[1], "embedding": emb})
        return result

    def delete_speaker(self, speaker_id: int) -> dict:
        conn = self._get_conn()
        if conn is None:
            return {"ok": False, "msg": "数据库不可用"}
        with self._lock:
            if self._backend == "mysql":
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM speakers WHERE id=%s", (speaker_id,))
                    n = cur.rowcount
            else:
                cur = conn.execute(
                    "DELETE FROM speakers WHERE id=?", (speaker_id,)
                )
                conn.commit()
                n = cur.rowcount
        return {"ok": n > 0, "msg": "已删除" if n else "未找到"}

    # -------------------- 会话管理 --------------------
    def create_session(self, description: str = "") -> dict:
        conn = self._get_conn()
        if conn is None:
            return {"ok": False, "msg": "数据库不可用"}
        sid = str(uuid.uuid4())[:12]
        now = datetime.now()
        with self._lock:
            if self._backend == "mysql":
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO sessions (id, start_time, description) "
                        "VALUES (%s, %s, %s)",
                        (sid, now, description),
                    )
            else:
                conn.execute(
                    "INSERT INTO sessions (id, start_time, description) "
                    "VALUES (?, ?, ?)",
                    (sid, now, description),
                )
                conn.commit()
        return {"ok": True, "session_id": sid, "start_time": str(now)}

    def close_session(self, session_id: str) -> dict:
        conn = self._get_conn()
        if conn is None:
            return {"ok": False, "msg": "数据库不可用"}
        now = datetime.now()
        with self._lock:
            if self._backend == "mysql":
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE sessions SET end_time=%s WHERE id=%s AND end_time IS NULL",
                        (now, session_id),
                    )
                    n = cur.rowcount
                    cur.execute(
                        "SELECT COUNT(*) FROM conversation_logs WHERE session_id=%s",
                        (session_id,),
                    )
                    cnt = cur.fetchone()[0]
                    cur.execute(
                        "UPDATE sessions SET log_count=%s WHERE id=%s",
                        (cnt, session_id),
                    )
            else:
                cur = conn.execute(
                    "UPDATE sessions SET end_time=? WHERE id=? AND end_time IS NULL",
                    (now, session_id),
                )
                n = cur.rowcount
                cur2 = conn.execute(
                    "SELECT COUNT(*) FROM conversation_logs WHERE session_id=?",
                    (session_id,),
                )
                cnt = cur2.fetchone()[0]
                conn.execute(
                    "UPDATE sessions SET log_count=? WHERE id=?",
                    (cnt, session_id),
                )
                conn.commit()
        return {"ok": n > 0, "session_id": session_id,
                "end_time": str(now), "log_count": cnt}

    def get_sessions(self, limit: int = 50) -> list:
        conn = self._get_conn()
        if conn is None:
            return []
        with self._lock:
            if self._backend == "mysql":
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT id, start_time, end_time, description, log_count, created_at "
                        "FROM sessions ORDER BY created_at DESC LIMIT %s",
                        (limit,),
                    )
                    rows = cur.fetchall()
            else:
                cur = conn.execute(
                    "SELECT id, start_time, end_time, description, log_count, created_at "
                    "FROM sessions ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                )
                rows = cur.fetchall()
        result = []
        for r in rows:
            row = tuple(r)
            result.append({
                "id": row[0], "start_time": str(row[1]),
                "end_time": str(row[2]) if row[2] else "",
                "description": row[3] or "", "log_count": row[4],
                "created_at": str(row[5]) if row[5] else "",
            })
        return result

    # -------------------- 对话记录 --------------------
    def add_conversation_log(self, session_id: str,
                             speaker_id: Optional[int],
                             speaker_name: str,
                             azimuth: float = -1,
                             confidence: float = 0,
                             audio_duration: float = 0,
                             start_time: datetime = None,
                             infer_ms: float = 0,
                             is_unknown: bool = False,
                             vad_active: bool = True) -> dict:
        conn = self._get_conn()
        if conn is None:
            return {"ok": False, "msg": "数据库不可用"}
        if start_time is None:
            start_time = datetime.now()
        with self._lock:
            if self._backend == "mysql":
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO conversation_logs "
                        "(session_id, speaker_id, speaker_name, azimuth, confidence, "
                        " audio_duration, start_time, infer_ms, is_unknown, vad_active) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (session_id, speaker_id, speaker_name,
                         float(azimuth), float(confidence),
                         float(audio_duration), start_time,
                         float(infer_ms), int(is_unknown), int(vad_active)),
                    )
                    log_id = cur.lastrowid
                    cur.execute(
                        "UPDATE sessions SET log_count = log_count + 1 WHERE id=%s",
                        (session_id,),
                    )
            else:
                cur = conn.execute(
                    "INSERT INTO conversation_logs "
                    "(session_id, speaker_id, speaker_name, azimuth, confidence, "
                    " audio_duration, start_time, infer_ms, is_unknown, vad_active) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (session_id, speaker_id, speaker_name,
                     float(azimuth), float(confidence),
                     float(audio_duration), start_time,
                     float(infer_ms), int(is_unknown), int(vad_active)),
                )
                log_id = cur.lastrowid
                conn.execute(
                    "UPDATE sessions SET log_count = log_count + 1 WHERE id=?",
                    (session_id,),
                )
                conn.commit()
        return {"ok": True, "id": log_id}

    def get_conversation_logs(self, session_id: str = None,
                              limit: int = 100) -> list:
        conn = self._get_conn()
        if conn is None:
            return []
        with self._lock:
            if self._backend == "mysql":
                with conn.cursor() as cur:
                    if session_id:
                        cur.execute(
                            "SELECT id, session_id, speaker_id, speaker_name, azimuth, "
                            "confidence, audio_duration, start_time, infer_ms, "
                            "is_unknown, vad_active "
                            "FROM conversation_logs WHERE session_id=%s "
                            "ORDER BY start_time DESC LIMIT %s",
                            (session_id, limit),
                        )
                    else:
                        cur.execute(
                            "SELECT id, session_id, speaker_id, speaker_name, azimuth, "
                            "confidence, audio_duration, start_time, infer_ms, "
                            "is_unknown, vad_active "
                            "FROM conversation_logs ORDER BY start_time DESC LIMIT %s",
                            (limit,),
                        )
                    rows = cur.fetchall()
            else:
                if session_id:
                    cur = conn.execute(
                        "SELECT id, session_id, speaker_id, speaker_name, azimuth, "
                        "confidence, audio_duration, start_time, infer_ms, "
                        "is_unknown, vad_active "
                        "FROM conversation_logs WHERE session_id=? "
                        "ORDER BY start_time DESC LIMIT ?",
                        (session_id, limit),
                    )
                else:
                    cur = conn.execute(
                        "SELECT id, session_id, speaker_id, speaker_name, azimuth, "
                        "confidence, audio_duration, start_time, infer_ms, "
                        "is_unknown, vad_active "
                        "FROM conversation_logs ORDER BY start_time DESC LIMIT ?",
                        (limit,),
                    )
                rows = cur.fetchall()
        result = []
        for r in rows:
            row = tuple(r)
            result.append({
                "id": row[0], "session_id": row[1], "speaker_id": row[2],
                "speaker_name": row[3],
                "azimuth": round(row[4], 1) if row[4] is not None else -1,
                "confidence": round(row[5], 4) if row[5] is not None else 0,
                "audio_duration": round(row[6], 2) if row[6] is not None else 0,
                "start_time": str(row[7]),
                "infer_ms": round(row[8], 1) if row[8] is not None else 0,
                "is_unknown": bool(row[9]), "vad_active": bool(row[10]),
            })
        return result

    def close(self):
        with self._lock:
            if self._conn:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
                self._available = False
                self._backend = None
