"""备份保管库（与主工作区数据库相互独立的持久资料）。

目录布局（默认 ``$VAULT_DIR``）：

```
vault/
├── master.key                 # KEK，独立于主库与备份资料
├── tombstones.db              # 全局撤回墓碑（独立 SQLite，主库被替换也不丢）
└── backups/
    ├── <backup_id>.db         # 每份工作区备份一个独立 SQLite 文件
    └── .staging/              # 备份构建中的临时文件（崩溃后启动时清理）
```

备份库里只有密文、nonce 和被 KEK 包装的 DEK；任何时刻都不出现原文。
撤回时本模块负责：

1. 在墓碑库落一条撤回记录（先于一切删除，即使主库文件被旧拷贝替换，
   重启对账也会重新强制执行撤回决定）；
2. 把每份备份里该编号的密文/nonce/wrapped_dek 清掉并 VACUUM，使备份文件
   的空闲页里也不再残留旧密文，墓碑信息保留在备份的 tombstones 表中。

同一进程内用 RLock 串行化；跨进程（主服务与独立备份服务并存）用 fcntl
排他锁兜底。
"""
from __future__ import annotations

import fcntl
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any

_BACKUP_SCHEMA = """
CREATE TABLE IF NOT EXISTS manifest (
    id           INTEGER PRIMARY KEY CHECK (id = 1),
    backup_id    TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    doc_count    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS programs (
    id             INTEGER PRIMARY KEY,
    code           TEXT NOT NULL,
    name           TEXT NOT NULL,
    grid_ms        INTEGER NOT NULL,
    anchor_script  INTEGER NOT NULL,
    anchor_program INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS documents (
    id            INTEGER PRIMARY KEY,          -- 密稿编号（与主库一致）
    program_id    INTEGER NOT NULL,
    program_code  TEXT NOT NULL,
    program_name  TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    ciphertext    TEXT NOT NULL,
    nonce         TEXT NOT NULL,
    wrapped_dek   TEXT NOT NULL,
    deposited_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tombstones (
    doc_id        INTEGER PRIMARY KEY,
    program_id    INTEGER NOT NULL,
    content_sha256 TEXT NOT NULL DEFAULT '',
    deposited_at  TEXT NOT NULL,
    withdrawn_at  TEXT NOT NULL,
    withdrawn_by  TEXT NOT NULL
);
"""

_TOMB_SCHEMA = """
CREATE TABLE IF NOT EXISTS tombstones (
    doc_id        INTEGER PRIMARY KEY,
    program_id    INTEGER NOT NULL,
    content_sha256 TEXT NOT NULL DEFAULT '',
    deposited_at  TEXT NOT NULL,
    withdrawn_at  TEXT NOT NULL,
    withdrawn_by  TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def _connect(path: str) -> sqlite3.Connection:
    # 备份/墓碑库一律 DELETE 日志：单文件、关闭后无 -wal/-shm 残留，
    # 便于独立拷贝保管，也便于做"保留资料字节级"取证扫描。
    conn = sqlite3.connect(path, isolation_level=None, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = FULL")
    return conn


@contextmanager
def _open(path: str):
    """确保连接被真正关闭（sqlite3 自带的上下文管理器只提交不关闭）。"""
    conn = _connect(path)
    try:
        yield conn
    finally:
        conn.close()


class VaultError(RuntimeError):
    """备份资料缺失或损坏。"""


class VaultStore:
    def __init__(self, root_dir: str):
        self.root = os.path.abspath(root_dir)
        self.backups_dir = os.path.join(self.root, "backups")
        self.staging_dir = os.path.join(self.backups_dir, ".staging")
        os.makedirs(self.staging_dir, exist_ok=True)
        self._lock = threading.RLock()
        self._lock_path = os.path.join(self.root, ".vault.lock")
        self._file_lock = _ReentrantFileLock(self._lock_path)
        self._tomb_path = os.path.join(self.root, "tombstones.db")
        with _open(self._tomb_path) as conn:
            conn.executescript(_TOMB_SCHEMA)

    # ------------------------------------------------------------------ #
    # 锁
    # ------------------------------------------------------------------ #

    def _xlock(self):
        """进程内 RLock + 跨进程 flock 的复合排他区。"""
        return _CompoundLock(self._lock, self._file_lock)

    # ------------------------------------------------------------------ #
    # 路径
    # ------------------------------------------------------------------ #

    def backup_path(self, backup_id: str) -> str:
        if "/" in backup_id or backup_id in (".", "..") or not backup_id:
            raise VaultError(f"非法备份编号: {backup_id!r}")
        return os.path.join(self.backups_dir, f"{backup_id}.db")

    def list_backup_ids(self) -> list[str]:
        ids = []
        for name in os.listdir(self.backups_dir):
            if name.endswith(".db"):
                ids.append(name[:-3])
        return sorted(ids)

    def cleanup_staging(self) -> None:
        """崩溃遗留的临时备份文件不会被任何正式编号引用，直接清除。"""
        if not os.path.isdir(self.staging_dir):
            return
        for name in os.listdir(self.staging_dir):
            p = os.path.join(self.staging_dir, name)
            for suffix in ("", "-wal", "-shm"):
                q = p + suffix
                if os.path.exists(q):
                    os.unlink(q)

    # ------------------------------------------------------------------ #
    # 备份构建
    # ------------------------------------------------------------------ #

    def new_backup_id(self) -> str:
        return secrets.token_urlsafe(18)

    def create_backup(self, backup_id: str, created_at: str,
                      docs: list[dict[str, Any]],
                      programs: list[dict[str, Any]] | None = None) -> str:
        """把密稿快照（仅密文）原子写成一份独立备份文件。

        调用方保证 docs 是主库事务内读一致的结果。先写 staging 再 rename，
        崩溃只会留下 staging 垃圾（启动清理），绝不会出现半成品正式备份。
        """
        staging = os.path.join(self.staging_dir, f"{backup_id}.db")
        final = self.backup_path(backup_id)
        if os.path.exists(final):
            raise VaultError(f"备份编号 {backup_id} 已存在")
        conn = _connect(staging)
        try:
            conn.executescript(_BACKUP_SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO manifest(id,backup_id,created_at,doc_count) "
                "VALUES(1,?,?,?)",
                (backup_id, created_at, len(docs)),
            )
            for p in programs or []:
                conn.execute(
                    """INSERT INTO programs(id,code,name,grid_ms,
                           anchor_script,anchor_program)
                       VALUES(:id,:code,:name,:grid_ms,:anchor_script,
                              :anchor_program)""",
                    p,
                )
            for d in docs:
                conn.execute(
                    """INSERT INTO documents(id,program_id,program_code,
                           program_name,content_sha256,ciphertext,nonce,
                           wrapped_dek,deposited_at)
                       VALUES(:id,:program_id,:program_code,:program_name,
                              :content_sha256,:ciphertext,:nonce,
                              :wrapped_dek,:deposited_at)""",
                    d,
                )
            conn.execute("COMMIT")
            # 主动清一次空闲页，确保备份文件中从未出现过明文痕迹
            conn.execute("VACUUM")
        except BaseException:
            conn.close()
            for suffix in ("", "-wal", "-shm"):
                if os.path.exists(staging + suffix):
                    os.unlink(staging + suffix)
            raise
        else:
            conn.close()
        os.replace(staging, final)
        return final

    def read_backup(self, backup_id: str) -> dict[str, Any]:
        path = self.backup_path(backup_id)
        if not os.path.exists(path):
            raise VaultError(f"备份 {backup_id} 不存在")
        with _open(path) as conn:
            manifest = conn.execute("SELECT * FROM manifest WHERE id=1").fetchone()
            if manifest is None:
                raise VaultError(f"备份 {backup_id} 缺少清单，可能已损坏")
            docs = conn.execute(
                "SELECT * FROM documents ORDER BY id").fetchall()
            stones = conn.execute(
                "SELECT * FROM tombstones ORDER BY doc_id").fetchall()
            progs = conn.execute(
                "SELECT * FROM programs ORDER BY id").fetchall()
        return {
            "backup_id": manifest["backup_id"],
            "created_at": manifest["created_at"],
            "doc_count": manifest["doc_count"],
            "documents": [dict(r) for r in docs],
            "tombstones": [dict(r) for r in stones],
            "programs": [dict(r) for r in progs],
            "path": path,
        }

    # ------------------------------------------------------------------ #
    # 撤回墓碑
    # ------------------------------------------------------------------ #

    def add_tombstone(self, doc_id: int, program_id: int,
                      content_sha256: str, deposited_at: str,
                      withdrawn_at: str, withdrawn_by: str) -> bool:
        """写全局墓碑；已存在则原样保留（幂等）。返回是否为新记录。"""
        with _open(self._tomb_path) as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO tombstones(doc_id,program_id,"
                "content_sha256,deposited_at,withdrawn_at,withdrawn_by) "
                "VALUES(?,?,?,?,?,?)",
                (doc_id, program_id, content_sha256, deposited_at,
                 withdrawn_at, withdrawn_by),
            )
            return cur.rowcount > 0

    def list_tombstones(self) -> list[dict[str, Any]]:
        with _open(self._tomb_path) as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM tombstones ORDER BY doc_id")]

    def is_tombstoned(self, doc_id: int) -> bool:
        with _open(self._tomb_path) as conn:
            return conn.execute(
                "SELECT 1 FROM tombstones WHERE doc_id=?", (doc_id,)
            ).fetchone() is not None

    def sweep_backup(self, backup_id: str, doc_id: int,
                     withdrawn_at: str, withdrawn_by: str,
                     content_sha256: str = "") -> bool:
        """从一份备份中抹除某编号的密文材料，改留墓碑元数据。

        返回该编号是否原本在备份中。备份里既无该稿也无其墓碑时无需任何
        写操作（只读预检后直接返回），连接由上下文管理器保证关闭，绝不
        留下持锁的空闲事务。
        """
        path = self.backup_path(backup_id)
        if not os.path.exists(path):
            raise VaultError(f"备份 {backup_id} 不存在")
        with _open(path) as conn:
            # autocommit 模式：只读语句结束即释放共享锁
            row = conn.execute(
                "SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
            stone = None
            if row is None:
                stone = conn.execute(
                    "SELECT * FROM tombstones WHERE doc_id=?", (doc_id,)
                ).fetchone()
            if row is None and stone is None:
                return False  # 该备份从未包含此稿，无东西可抹
            conn.execute("BEGIN IMMEDIATE")
            try:
                if row is not None:
                    conn.execute(
                        "INSERT OR REPLACE INTO tombstones(doc_id,program_id,"
                        "content_sha256,deposited_at,withdrawn_at,"
                        "withdrawn_by) VALUES(?,?,?,?,?,?)",
                        (doc_id, row["program_id"], row["content_sha256"],
                         row["deposited_at"], withdrawn_at, withdrawn_by),
                    )
                    conn.execute(
                        "DELETE FROM documents WHERE id=?", (doc_id,))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("VACUUM")  # 物理回收含旧密文的页
        return row is not None

    def sweep_all(self, doc_id: int, withdrawn_at: str,
                  withdrawn_by: str, content_sha256: str = "") -> int:
        n = 0
        for bid in self.list_backup_ids():
            if self.sweep_backup(bid, doc_id, withdrawn_at, withdrawn_by,
                                 content_sha256):
                n += 1
        return n


class _CompoundLock:
    """进程内 RLock + 跨进程 flock 的复合排他区（均可重入）。"""

    def __init__(self, rlock: threading.RLock, flock_: "_ReentrantFileLock"):
        self._rlock = rlock
        self._flock = flock_

    def __enter__(self):
        self._rlock.acquire()
        try:
            self._flock.acquire()
        except BaseException:
            self._rlock.release()
            raise
        return self

    def __exit__(self, *exc):
        try:
            self._flock.release()
        finally:
            self._rlock.release()


class _ReentrantFileLock:
    """单描述符、按线程计数的可重入 flock。

    同一线程嵌套获取只增加计数；进程崩溃时内核自动释放 flock，不会留下
    永久锁。跨进程竞争由 flock 阻塞等待（带超时），与主库 busy_timeout 语义
    一致。
    """

    def __init__(self, path: str):
        self._path = path
        self._fh: int | None = None
        self._count = 0
        self._owner: int | None = None
        self._guard = threading.Lock()

    def _open_locked(self) -> None:
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = 30.0
        start = time.monotonic()
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._fh = fd
                return
            except BlockingIOError:
                if time.monotonic() - start > deadline:
                    os.close(fd)
                    raise TimeoutError(f"等待 vault 锁超时: {self._path}")
                time.sleep(0.02)

    def acquire(self) -> None:
        tid = threading.get_ident()
        with self._guard:
            if self._owner == tid:
                self._count += 1
                return
        # 不同线程：先抢进程间锁，再登记归属
        self._open_locked()
        with self._guard:
            self._owner = tid
            self._count = 1

    def release(self) -> None:
        tid = threading.get_ident()
        with self._guard:
            if self._owner != tid or self._count == 0:
                raise RuntimeError("释放未持有的 vault 锁")
            self._count -= 1
            if self._count > 0:
                return
            fd, self._fh = self._fh, None
            self._owner = None
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
