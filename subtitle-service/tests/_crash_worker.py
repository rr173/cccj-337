"""跨进程崩溃注入工作进程（由 tests/test_secrets.py 以子进程方式启动）。

环境变量：
  CRASH_DB       主库路径
  CRASH_VAULT    vault 目录（与主服务共享）
  CRASH_POINT    faults 注入点；服务走到该点时 os._exit(77) 硬退出
  CRASH_CMD      要执行的动作序列，形如 deposit2,backup,withdraw:1
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

from app.faults import EXIT_CODE
from app.main import create_app

db_path = os.environ["CRASH_DB"]
vault_dir = os.environ["CRASH_VAULT"]
point = os.environ.get("CRASH_POINT", "")
cmd = os.environ["CRASH_CMD"]

os.environ["SUBTITLE_CRASH_POINT"] = point

app = create_app(db_path, vault_dir)
client = TestClient(app)

# 硬退出时不产生带 traceback 的非零退出歧义；统一 77
try:
    with client:
        steps = cmd.split(",")
        needs_program = any(
            s.partition(":")[0].startswith("deposit") for s in steps
        )
        pid = None
        if needs_program:
            pid = client.post("/programs", json={
                "code": "CRASH-EP", "name": "崩溃演练节目", "grid_ms": 1000,
                "anchor_script": 0, "anchor_program": 0,
            }).json()["program_id"]
        ids = {}
        for step in steps:
            kind, _, arg = step.partition(":")
            if kind.startswith("deposit") and not arg:
                # 兼容 "deposit2" 与 "deposit:2" 两种写法
                arg = kind[len("deposit"):] or "1"
                kind = "deposit"
            if kind == "deposit":
                n = int(arg or "1")
                for i in range(n):
                    r = client.post(f"/programs/{pid}/secrets",
                                    json={"text": f"崩溃密稿-{i}-{os.getpid()}"})
                    ids[f"d{i}"] = r.json()["doc_id"]
            elif kind == "backup":
                r = client.post("/secret-backups")
                ids["backup"] = r.json()["backup_id"]
            elif kind == "withdraw":
                r = client.post(f"/secrets/{arg}/withdraw", json={})
                ids["withdraw_status"] = r.status_code
            elif kind == "restore":
                r = client.post(f"/secret-backups/{arg}/restore")
                ids["restore_status"] = r.status_code
        # 把编号通过 stdout 交给父进程（崩溃时不会执行到这里）
        print("WORKER_RESULT", ids)
except SystemExit:
    raise
except BaseException as exc:  # 崩溃点以 os._exit 离开，不会落到这里
    print("WORKER_ERROR", repr(exc))
    sys.exit(1)
sys.exit(EXIT_CODE if point else 0)
