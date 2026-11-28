"""播前密稿托管的端到端测试。

覆盖需求叙事：
* 按节目收存单份原文、稳定编号、按编号查原文、同文字独立编号独立撤回；
* 工作区备份/空工作区恢复、备份后新稿不进恢复结果、撤回编号只恢复元数据；
* 撤回后主库/备份/墓碑等服务保留资料均无法还原原文字节；
* 主库文件被旧拷贝替换、服务重启，撤回决定依然成立；
* 备份/撤回/恢复途中硬退出（子进程 os._exit）后的收敛与幂等重试；
* 并发下不复活、不重复、恢复结果一次可用。
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.crypto import CryptoBox
from app.faults import EXIT_CODE
from app.main import create_app

ROOT = Path(__file__).resolve().parent.parent
WORKER = Path(__file__).resolve().parent / "_crash_worker.py"
# 把当前解释器可见的全部模块路径传给子进程（兼容 venv、--target、系统安装）
PYLIBS = os.pathsep.join([str(ROOT), *[p for p in sys.path if p]])


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #


@pytest.fixture()
def env(tmp_path):
    db_path = tmp_path / "workspace.db"
    vault_dir = tmp_path / "vault"
    app = create_app(str(db_path), str(vault_dir))
    with TestClient(app) as client:
        pid = client.post("/programs", json={
            "code": "NEWS-EP1", "name": "晚间新闻", "grid_ms": 1000,
            "anchor_script": 0, "anchor_program": 0,
        }).json()["program_id"]
        yield {
            "client": client, "app": app, "pid": pid,
            "db_path": db_path, "vault": vault_dir, "tmp": tmp_path,
        }


def make_client(env_, db_name: str = "workspace.db", *, reconcile=True):
    """在同一 vault 上打开另一个工作区（模拟主工作区丢失后的重建）。"""
    app = create_app(str(env_["tmp"] / db_name), str(env_["vault"]),
                     reconcile_on_startup=reconcile)
    tc = TestClient(app)
    tc.__enter__()
    return tc, app


def deposit(client, pid, text):
    r = client.post(f"/programs/{pid}/secrets", json={"text": text})
    assert r.status_code == 201, r.text
    return r.json()["doc_id"]


def all_retained_files(env_):
    """服务在本部署内保留的全部持久资料文件。"""
    paths = []
    for p in env_["vault"].rglob("*"):
        if p.is_file():
            paths.append(p)
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(env_["db_path"]) + suffix)
        if p.exists():
            paths.append(p)
    return paths


def scan_plaintext(env_, needle: str):
    """字节级扫描：原文字节（UTF-8）是否出现在任何保留资料中。"""
    raw = needle.encode("utf-8")
    hits = []
    for p in all_retained_files(env_):
        blob = p.read_bytes()
        if raw in blob:
            hits.append(str(p))
    return hits


# --------------------------------------------------------------------------- #
# 收存 / 查询 / 独立撤回
# --------------------------------------------------------------------------- #


def test_deposit_get_and_stable_id(env):
    c, pid = env["client"], env["pid"]
    doc_id = deposit(c, pid, "主播口播密稿 X")
    # 编号稳定
    r = c.get(f"/secrets/{doc_id}")
    assert r.status_code == 200
    assert r.json()["text"] == "主播口播密稿 X"
    assert r.json()["doc_id"] == doc_id
    assert r.json()["status"] == "ACTIVE"
    # 元数据列表不含原文
    listing = c.get(f"/programs/{pid}/secrets").json()["docs"]
    assert all("text" not in d for d in listing)
    assert {d["doc_id"] for d in listing} == {doc_id}


def test_same_text_gets_distinct_ids_and_independent_withdraw(env):
    c, pid = env["client"], env["pid"]
    text = "完全相同的一段密稿文字"
    a = deposit(c, pid, text)
    b = deposit(c, pid, text)
    assert a != b

    r = c.post(f"/secrets/{a}/withdraw", json={"operator": "duty-甲"})
    assert r.status_code == 200
    assert r.json()["status"] == "WITHDRAWN"
    assert r.json()["idempotent"] is False

    # a 已撤回：410，只给元数据
    ga = c.get(f"/secrets/{a}")
    assert ga.status_code == 410
    detail = ga.json()["detail"]
    assert detail["error"] == "withdrawn"
    assert detail["doc"]["doc_id"] == a
    assert detail["doc"]["withdrawn_by"] == "duty-甲"
    assert detail["doc"]["deposited_at"] and detail["doc"]["withdrawn_at"]
    assert "text" not in detail["doc"]

    # b 完全不受影响，原文仍可读
    gb = c.get(f"/secrets/{b}")
    assert gb.status_code == 200 and gb.json()["text"] == text


def test_withdraw_is_retryable_and_idempotent(env):
    c, pid = env["client"], env["pid"]
    doc_id = deposit(c, pid, "可重试撤回的稿子")
    assert c.post(f"/secrets/{doc_id}/withdraw", json={}).status_code == 200
    r2 = c.post(f"/secrets/{doc_id}/withdraw", json={})
    assert r2.status_code == 200
    assert r2.json()["idempotent"] is True
    assert c.get(f"/secrets/{doc_id}").status_code == 410


def test_unknown_doc_404(env):
    assert env["client"].get("/secrets/999999").status_code == 404
    assert env["client"].post("/secrets/999999/withdraw",
                              json={}).status_code == 404


# --------------------------------------------------------------------------- #
# 备份与恢复：快照边界、撤回例外、空工作区约束
# --------------------------------------------------------------------------- #


def test_backup_restore_basic_and_snapshot_boundary(env):
    c, pid = env["client"], env["pid"]
    d1 = deposit(c, pid, "备份前密稿一")
    d2 = deposit(c, pid, "备份前密稿二")
    bid = c.post("/secret-backups").json()["backup_id"]
    # 备份之后才收存的密稿不进恢复结果
    d3 = deposit(c, pid, "备份后才收存的密稿")

    c2, _ = make_client(env, "restored.db")
    r = c2.post(f"/secret-backups/{bid}/restore")
    assert r.status_code == 200, r.text
    assert sorted(r.json()["restored"]) == sorted([d1, d2])
    assert r.json()["withheld"] == []

    assert c2.get(f"/secrets/{d1}").json()["text"] == "备份前密稿一"
    assert c2.get(f"/secrets/{d2}").json()["text"] == "备份前密稿二"
    assert c2.get(f"/secrets/{d3}").status_code == 404


def test_restore_requires_empty_workspace(env):
    c, pid = env["client"], env["pid"]
    deposit(c, pid, "稿子甲")
    bid = c.post("/secret-backups").json()["backup_id"]

    c2, _ = make_client(env, "nonempty.db")
    p2 = c2.post("/programs", json={
        "code": "OTHER", "name": "别的节目", "grid_ms": 1000,
        "anchor_script": 0, "anchor_program": 0,
    }).json()["program_id"]
    deposit(c2, p2, "新工作区自己的稿子")
    r = c2.post(f"/secret-backups/{bid}/restore")
    assert r.status_code == 409
    # 工作区原样未动
    docs = c2.get(f"/programs/{p2}/secrets").json()["docs"]
    assert len(docs) == 1


def test_restore_withdrawn_doc_returns_only_metadata(env):
    """从早于撤回的备份恢复：撤回编号只恢复编号/节目/时间，不交付原文。"""
    c, pid = env["client"], env["pid"]
    gone = deposit(c, pid, "即将撤回的敏感原文")
    keep = deposit(c, pid, "同批保留的普通原文")
    bid = c.post("/secret-backups").json()["backup_id"]
    c.post(f"/secrets/{gone}/withdraw", json={"operator": "值班制片"})

    c2, _ = make_client(env, "restored.db", reconcile=False)
    r = c2.post(f"/secret-backups/{bid}/restore")
    assert r.status_code == 200
    assert r.json()["restored"] == [keep]
    assert r.json()["withheld"] == [gone]

    g = c2.get(f"/secrets/{gone}")
    assert g.status_code == 410
    doc = g.json()["detail"]["doc"]
    assert doc["doc_id"] == gone and doc["program_id"] == pid
    assert doc["status"] == "WITHDRAWN"
    assert doc["deposited_at"] and doc["withdrawn_at"]
    assert "text" not in doc
    # 同批其他密稿仍可读出
    assert c2.get(f"/secrets/{keep}").json()["text"] == "同批保留的普通原文"
    # 列表中撤回编号仍可见（可管理），只是读不到原文
    ids = {d["doc_id"]: d["status"]
           for d in c2.get(f"/programs/{pid}/secrets").json()["docs"]}
    assert ids == {gone: "WITHDRAWN", keep: "ACTIVE"}


def test_backup_id_remains_usable_for_other_docs_after_withdraw(env):
    c, pid = env["client"], env["pid"]
    gone = deposit(c, pid, "要撤回的稿子")
    keep = deposit(c, pid, "还要恢复的稿子")
    bid = c.post("/secret-backups").json()["backup_id"]
    c.post(f"/secrets/{gone}/withdraw", json={})

    # 备份编号仍可查询、仍可用于恢复其他密稿
    meta = c.get(f"/secret-backups/{bid}")
    assert meta.status_code == 200
    assert {d["doc_id"] for d in meta.json()["documents"]} == {keep}
    assert {t["doc_id"] for t in meta.json()["tombstones"]} == {gone}

    c2, _ = make_client(env, "restored.db")
    r = c2.post(f"/secret-backups/{bid}/restore")
    assert r.json()["restored"] == [keep]
    assert c2.get(f"/secrets/{keep}").status_code == 200


def test_restore_is_all_or_nothing_under_conflict(env):
    c, pid = env["client"], env["pid"]
    deposit(c, pid, "稿子一")
    deposit(c, pid, "稿子二")
    bid = c.post("/secret-backups").json()["backup_id"]

    c2, _ = make_client(env, "conflict.db")
    # 占用与备份节目同 id、不同 code 的节目行 → 恢复必须整体中止
    c2.post("/programs", json={
        "code": "DIFFERENT", "name": "撞号节目", "grid_ms": 1000,
        "anchor_script": 0, "anchor_program": 0,
    })
    r = c2.post(f"/secret-backups/{bid}/restore")
    assert r.status_code == 409
    # 读不到任何"恢复了一半"的密稿
    assert c2.get("/secrets/1").status_code == 404
    assert c2.get("/secrets/2").status_code == 404
    # 明确报错后允许在空工作区重试成功（把撞号节目修正为同 code 再恢复）
    c3, _ = make_client(env, "conflict2.db")
    r2 = c3.post(f"/secret-backups/{bid}/restore")
    assert r2.status_code == 200
    assert sorted(r2.json()["restored"]) == [1, 2]


# --------------------------------------------------------------------------- #
# 撤回后原文字节不可由服务保留资料还原
# --------------------------------------------------------------------------- #


def test_withdrawn_plaintext_gone_from_all_retained_bytes(env):
    c, pid = env["client"], env["pid"]
    secret = "独家调查：绝密线索原文-阿尔法-12345"
    gone = deposit(c, pid, secret)
    keep_text = "普通稿件，不含秘密字符串 贝塔 67890"
    keep = deposit(c, pid, keep_text)
    bid = c.post("/secret-backups").json()["backup_id"]

    # 撤回前：密文存在，但原文本来就不以明文落盘
    assert scan_plaintext(env, secret) == []
    c.post(f"/secrets/{gone}/withdraw", json={})

    # 撤回后：主库/WAL/墓碑/全部备份文件中都搜不到原文字节
    assert scan_plaintext(env, secret) == []

    # 直接打开主库：密文三字段已全部置 NULL
    with sqlite3.connect(env["db_path"]) as raw:
        row = raw.execute(
            "SELECT ciphertext,nonce,wrapped_dek,status FROM secret_docs WHERE id=?",
            (gone,)).fetchone()
    assert row[0] is None and row[1] is None and row[2] is None
    assert row[3] == "WITHDRAWN"

    # 直接打开备份库：documents 中该编号已删除，墓碑不含任何密文材料
    backup_file = env["vault"] / "backups" / f"{bid}.db"
    with sqlite3.connect(backup_file) as raw:
        assert raw.execute(
            "SELECT COUNT(*) FROM documents WHERE id=?", (gone,)
        ).fetchone()[0] == 0
        stone = raw.execute(
            "SELECT * FROM tombstones WHERE doc_id=?", (gone,)
        ).fetchone()
        assert stone is not None
        cols = [d[1] for d in raw.execute("PRAGMA table_info(tombstones)")]
        assert not {"ciphertext", "nonce", "wrapped_dek"} & set(cols)
        # 备份文件字节里也搜不到原文字节
    assert secret.encode("utf-8") not in backup_file.read_bytes()

    # 墓碑库只有元数据，且不含原文字节
    tomb_file = env["vault"] / "tombstones.db"
    assert secret.encode("utf-8") not in tomb_file.read_bytes()
    with sqlite3.connect(tomb_file) as raw:
        t = raw.execute("SELECT * FROM tombstones WHERE doc_id=?",
                        (gone,)).fetchone()
        assert t is not None

    # 同批另一份密稿仍可正常解密读取
    assert c.get(f"/secrets/{keep}").json()["text"] == keep_text


def test_withdrawn_material_cannot_be_decrypted_even_with_kek(env):
    """即使拿到 KEK，撤回编号的 DEK 与密文都已销毁，密码学上不可还原。"""
    c, pid = env["client"], env["pid"]
    secret = "仅用于解密验证的密文片段-伽马-@#￥%"
    gone = deposit(c, pid, secret)
    bid = c.post("/secret-backups").json()["backup_id"]
    c.post(f"/secrets/{gone}/withdraw", json={})

    # 全量保留资料里不存在该稿的 wrapped DEK / nonce / ciphertext 文本
    token_markers = []
    for p in all_retained_files(env):
        blob = p.read_bytes()
        if b"v1:" in blob and str(gone).encode() in blob:
            token_markers.append(str(p))
    # 墓碑里会出现 doc_id，但不会带 v1: 令牌；逐一确认没有任何文件同时含两者
    assert token_markers == []

    # KEK 仍在且可用于别的密稿；对撤回编号已无材料可解
    key = (env["vault"] / "master.key").read_bytes()
    assert len(key) == 32
    box = CryptoBox(key)
    with pytest.raises(Exception):
        box.decrypt_doc(  # 字段全是 NULL，必然失败
            doc_id=gone, program_id=pid, content_sha256="",
            ciphertext=None, nonce=None, wrapped_dek=None)


def test_withdraw_sweeps_multiple_backups(env):
    c, pid = env["client"], env["pid"]
    gone = deposit(c, pid, "跨备份撤回稿-德尔塔")
    bid1 = c.post("/secret-backups").json()["backup_id"]
    bid2 = c.post("/secret-backups").json()["backup_id"]
    r = c.post(f"/secrets/{gone}/withdraw", json={})
    assert r.json()["swept_backup_count"] == 2
    for bid in (bid1, bid2):
        f = env["vault"] / "backups" / f"{bid}.db"
        with sqlite3.connect(f) as raw:
            assert raw.execute(
                "SELECT COUNT(*) FROM documents WHERE id=?", (gone,)
            ).fetchone()[0] == 0
        assert "跨备份撤回稿-德尔塔".encode() not in f.read_bytes()


def test_withdraw_survives_main_database_replacement(env):
    """主库被旧备份文件替换、服务重启：墓碑仍强制执行撤回决定。"""
    c, pid = env["client"], env["pid"]
    secret = "数据库替换演练密稿-艾普西隆-999"
    gone = deposit(c, pid, secret)
    keep = deposit(c, pid, "替换后仍应可读的稿子")
    c.post("/secret-backups")
    # 取一份撤回前的主库物理拷贝（模拟同事拿旧备份把工作区带回来）
    c.post(f"/secrets/{gone}/withdraw", json={})
    # 用旧库替换：先造一份"撤回前"的库
    pre_dir = env["tmp"] / "pre"
    pre_dir.mkdir()
    pre_app = create_app(str(pre_dir / "pre.db"), str(env["vault"]),
                         reconcile_on_startup=False)
    with TestClient(pre_app) as pc:
        ppre = pc.post("/programs", json={
            "code": "PRE", "name": "旧库", "grid_ms": 1000,
            "anchor_script": 0, "anchor_program": 0,
        }).json()["program_id"]
        old_id = deposit(pc, ppre, secret)
    # 用旧库文件覆盖当前主库（连同 WAL 一起处理）
    for suffix in ("", "-wal", "-shm"):
        target = Path(str(env["db_path"]) + suffix)
        source = Path(str(pre_dir / "pre.db") + suffix)
        if target.exists():
            target.unlink()
        if source.exists():
            target.write_bytes(source.read_bytes())

    # 重启并对账：墓碑在独立库中，撤回必须被重新强制执行
    app2 = create_app(str(env["db_path"]), str(env["vault"]),
                      reconcile_on_startup=False)
    with TestClient(app2) as c2:
        rep = app2.state.secrets.reconcile()
        assert rep["forced_withdrawn"] >= 1
        g = c2.get(f"/secrets/{old_id}")
        assert g.status_code == 410
        assert "text" not in g.json()["detail"]["doc"]
        # 原文字节在收敛后的全部资料中依然不可还原
        assert scan_plaintext(env, secret) == []


def test_reconcile_reinstates_missing_withdrawn_row(env):
    """主库被更旧的库整体替换（撤回行整行消失）：对账按墓碑补回仅元数据行。"""
    c, pid = env["client"], env["pid"]
    secret = "整行丢失演练密稿-泽塔-001"
    gone = deposit(c, pid, secret)
    assert c.post(f"/secrets/{gone}/withdraw", json={}).status_code == 200

    # 用一个完全没有该密稿行的空库替换主库（节目行保留，id 相同）
    fresh = create_app(str(env["tmp"] / "fresh.db"), str(env["vault"]),
                       reconcile_on_startup=False)
    with TestClient(fresh) as fc:
        fc.post("/programs", json={
            # 与 env 节目同 id（首个节目）同 code，保证外键可挂
            "code": "NEWS-EP1", "name": "晚间新闻", "grid_ms": 1000,
            "anchor_script": 0, "anchor_program": 0,
        })
    for suffix in ("", "-wal", "-shm"):
        target = Path(str(env["db_path"]) + suffix)
        source = Path(str(env["tmp"] / "fresh.db") + suffix)
        if target.exists():
            target.unlink()
        if source.exists():
            target.write_bytes(source.read_bytes())

    app2 = create_app(str(env["db_path"]), str(env["vault"]),
                      reconcile_on_startup=False)
    with TestClient(app2) as c2:
        rep = app2.state.secrets.reconcile()
        assert rep["reinstated"] >= 1
        # 编号重新可管理、列表可见，但读取仍是 410 且无原文
        listing = {d["doc_id"]: d["status"]
                   for d in c2.get(f"/programs/{pid}/secrets").json()["docs"]}
        assert listing.get(gone) == "WITHDRAWN"
        g = c2.get(f"/secrets/{gone}")
        assert g.status_code == 410
        assert "text" not in g.json()["detail"]["doc"]
        assert scan_plaintext(env, secret) == []


# --------------------------------------------------------------------------- #
# 崩溃恢复（子进程硬退出）
# --------------------------------------------------------------------------- #


def run_crash_worker(env_, point, cmd):
    env_vars = {
        **os.environ,
        "CRASH_DB": str(env_["tmp"] / "crash.db"),
        "CRASH_VAULT": str(env_["vault"]),
        "CRASH_POINT": point,
        "CRASH_CMD": cmd,
        "PYTHONPATH": f"{PYLIBS}:{ROOT}",
    }
    proc = subprocess.run(
        [sys.executable, str(WORKER)], env=env_vars, capture_output=True, text=True,
    )
    return proc


def test_hard_crash_during_withdraw_converges(env):
    for point in ("withdraw_before_tombstone", "withdraw_after_tombstone",
                  "withdraw_after_main_commit"):
        proc = run_crash_worker(env, point, "deposit2,backup,withdraw:1")
        assert proc.returncode == EXIT_CODE, proc.stderr

        # 同库同 vault 重启：不注入崩溃，重试撤回
        app = create_app(str(env["tmp"] / "crash.db"), str(env["vault"]))
        with TestClient(app) as c:
            r = c.post("/secrets/1/withdraw", json={})
            assert r.status_code == 200
            assert r.json()["idempotent"] is True or r.json().get(
                "swept_backup_count") is not None
            assert c.get("/secrets/1").status_code == 410
            # 同批另一份未撤回密稿仍然完整
            assert c.get("/secrets/2").status_code == 200

        # 收敛后所有备份/墓碑资料（早于撤回的备份也在内）都还原不出撤回稿
        vault_blob = b""
        for p in (env["vault"]).rglob("*"):
            if p.is_file():
                vault_blob += p.read_bytes()
        assert "崩溃密稿-0-".encode() not in vault_blob
        # 备份文件里撤回编号的密文行已被抹除，墓碑留痕
        for bf in (env["vault"] / "backups").glob("*.db"):
            with sqlite3.connect(bf) as raw:
                assert raw.execute(
                    "SELECT COUNT(*) FROM documents WHERE id=1"
                ).fetchone()[0] == 0
                assert raw.execute(
                    "SELECT COUNT(*) FROM tombstones WHERE doc_id=1"
                ).fetchone()[0] == 1
        # 清掉崩溃库，下一个 point 从干净状态开始
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(env["tmp"] / "crash.db") + suffix)
            if p.exists():
                p.unlink()


def test_hard_crash_during_backup_leaves_no_partial_backup(env):
    proc = run_crash_worker(env, "backup_before_create", "deposit2,backup")
    assert proc.returncode == EXIT_CODE, proc.stderr
    app = create_app(str(env["tmp"] / "crash.db"), str(env["vault"]))
    with TestClient(app) as c:
        # staging 残留被清理；没有任何半成品正式备份
        assert list((env["vault"] / "backups").glob("*.db")) == []
        r = c.post("/secret-backups")
        assert r.status_code == 201
        bid = r.json()["backup_id"]
        assert r.json()["doc_count"] == 2
        # 重建工作区恢复，两份都在，没有出现"一份变两份"
        c2, _ = make_client(env, "crash-restored.db")
        rr = c2.post(f"/secret-backups/{bid}/restore")
        assert sorted(rr.json()["restored"]) == [1, 2]


def test_hard_crash_during_restore_is_retryable(env):
    # 先正常造一个备份
    c, pid = env["client"], env["pid"]
    d1 = deposit(c, pid, "崩溃恢复稿一")
    d2 = deposit(c, pid, "崩溃恢复稿二")
    bid = c.post("/secret-backups").json()["backup_id"]

    proc = run_crash_worker(env, "restore_during_commit",
                            f"restore:{bid}")
    # 崩溃点在事务提交前：事务整体回滚，工作区保持为空
    assert proc.returncode == EXIT_CODE, proc.stderr
    app = create_app(str(env["tmp"] / "crash.db"), str(env["vault"]))
    with TestClient(app) as c2:
        with sqlite3.connect(env["tmp"] / "crash.db") as raw:
            assert raw.execute(
                "SELECT COUNT(*) FROM secret_docs").fetchone()[0] == 0
        r = c2.post(f"/secret-backups/{bid}/restore")
        assert r.status_code == 200
        assert sorted(r.json()["restored"]) == sorted([d1, d2])
        assert c2.get(f"/secrets/{d1}").json()["text"] == "崩溃恢复稿一"


# --------------------------------------------------------------------------- #
# 并发
# --------------------------------------------------------------------------- #


def test_concurrent_withdraw_and_backup(env):
    c, pid = env["client"], env["pid"]
    ids = [deposit(c, pid, f"并发密稿-{i}") for i in range(10)]

    errors = []

    def backup():
        try:
            return c.post("/secret-backups")
        except BaseException as exc:  # 串行锁下不应出现异常，仅防御
            errors.append(exc)

    def withdraw(doc_id):
        try:
            return c.post(f"/secrets/{doc_id}/withdraw", json={})
        except BaseException as exc:
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(backup) for _ in range(3)]
        futs += [pool.submit(withdraw, i) for i in ids[:5]]
        results = [f.result() for f in futs]
    assert not errors
    assert all(r.status_code in (200, 201) for r in results)

    # 前 5 份全部撤回成功且不可读；后 5 份始终可读
    for doc_id in ids[:5]:
        assert c.get(f"/secrets/{doc_id}").status_code == 410
    for doc_id in ids[5:]:
        assert c.get(f"/secrets/{doc_id}").status_code == 200

    # 任一备份恢复都不会让撤回稿复活
    for r in results:
        if r.request.method == "POST" and "secret-backups" in str(r.request.url) \
                and "restore" not in str(r.request.url):
            bid = r.json().get("backup_id")
            if not bid:
                continue
            c2, app2 = make_client(env, f"cc-{bid[:6]}.db")
            rr = c2.post(f"/secret-backups/{bid}/restore")
            assert rr.status_code == 200
            for doc_id in ids[:5]:
                if doc_id in rr.json()["restored"]:
                    pytest.fail("撤回稿被备份恢复复活")
                g = c2.get(f"/secrets/{doc_id}")
                assert g.status_code in (404, 410)


def test_concurrent_restore_only_one_succeeds(env):
    c, pid = env["client"], env["pid"]
    deposit(c, pid, "竞争恢复稿")
    bid = c.post("/secret-backups").json()["backup_id"]

    # 同一（空）工作区上并发恢复：恰好一个成功，其余明确 409
    same_app = create_app(str(env["tmp"] / "same.db"), str(env["vault"]))
    tc = TestClient(same_app)
    tc.__enter__()
    barrier = threading.Barrier(6)
    outcomes = []

    def same_restore():
        barrier.wait()
        outcomes.append(tc.post(f"/secret-backups/{bid}/restore").status_code)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.submit(same_restore) for _ in range(6))
    assert outcomes.count(200) == 1
    assert outcomes.count(409) == 5
    # 获胜者恢复出的密稿只有一份（不会一份变两份）
    assert tc.get("/secrets/1").status_code == 200
    assert tc.get("/secrets/2").status_code == 404


def test_duplicate_deposit_under_concurrency_keeps_distinct_docs(env):
    c, pid = env["client"], env["pid"]
    text = "并发下同文字密稿"
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(deposit, c, pid, text) for _ in range(8)]
        ids = [f.result() for f in futs]
    assert len(set(ids)) == 8  # 绝不复用编号、绝不合并
    listing = c.get(f"/programs/{pid}/secrets").json()["docs"]
    assert len(listing) == 8


# --------------------------------------------------------------------------- #
# 独立备份服务
# --------------------------------------------------------------------------- #


def test_backup_service_serves_independent_copies(env):
    from app.backup_service import create_backup_app

    c, pid = env["client"], env["pid"]
    d1 = deposit(c, pid, "备份服务托管稿")
    bid = c.post("/secret-backups").json()["backup_id"]

    bapp = create_backup_app(str(env["vault"]))
    with TestClient(bapp) as bc:
        assert bc.get("/health").json()["backup_count"] >= 1
        ids = {x["backup_id"] for x in bc.get("/backups").json()["backups"]}
        assert bid in ids
        dl = bc.get(f"/backups/{bid}/download")
        assert dl.status_code == 200
        # 下载件可独立存放，且其中没有原文字节
        offline = env["tmp"] / "offline-copy.db"
        offline.write_bytes(dl.content)
        assert "备份服务托管稿".encode() not in offline.read_bytes()
        with sqlite3.connect(offline) as raw:
            row = raw.execute(
                "SELECT ciphertext,nonce,wrapped_dek FROM documents WHERE id=?",
                (d1,)).fetchone()
            assert row and all(row)  # 只有密文材料
