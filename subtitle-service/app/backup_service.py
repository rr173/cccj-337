"""独立部署的密稿备份服务。

与主字幕服务分开运行，只保管备份资料（独立 SQLite 文件 + 撤回墓碑 +
主密钥外的 KEK 不在这里——KEK 仍归主服务持有），从而满足"备份必须能
独立于主工作区数据库保存"。

```
VAULT_DIR=/var/lib/subtitle/vault uvicorn app.backup_service:app --port 8001
```

接口：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET  | `/health` | 存活与备份数量 |
| GET  | `/backups` | 全部备份编号 |
| GET  | `/backups/{bid}` | 备份清单（不含原文，只有密稿编号） |
| GET  | `/backups/{bid}/download` | 下载备份 SQLite 文件（可离线保管） |
| GET  | `/tombstones` | 全局撤回墓碑 |
| POST | `/admin/reconcile` | 触发主服务式对账（供运维调用） |

备份文件里只有密文与被 KEK 包装的 DEK；没有 KEK 时，下载件本身不可还原
任何原文。
"""
from __future__ import annotations

import os

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from .vault import VaultError, VaultStore


def create_backup_app(vault_dir: str | None = None) -> FastAPI:
    app = FastAPI(title="密稿备份服务", version="1.0.0")
    vault = VaultStore(vault_dir or os.environ.get("VAULT_DIR", "vault"))
    app.state.vault = vault

    @app.get("/health")
    def health():
        return {"status": "ok",
                "backup_count": len(vault.list_backup_ids()),
                "tombstone_count": len(vault.list_tombstones())}

    @app.get("/backups")
    def list_backups():
        return {"backups": [
            {"backup_id": bid,
             "path": vault.backup_path(bid)}
            for bid in vault.list_backup_ids()
        ]}

    @app.get("/backups/{backup_id}")
    def get_backup(backup_id: str):
        try:
            snap = vault.read_backup(backup_id)
        except VaultError as exc:
            raise HTTPException(404, str(exc))
        return {
            "backup_id": snap["backup_id"],
            "created_at": snap["created_at"],
            "doc_count": snap["doc_count"],
            "documents": [
                {"doc_id": d["id"], "program_id": d["program_id"],
                 "deposited_at": d["deposited_at"]}
                for d in snap["documents"]
            ],
            "tombstones": snap["tombstones"],
            "programs": [{"id": p["id"], "code": p["code"], "name": p["name"]}
                         for p in snap["programs"]],
        }

    @app.get("/backups/{backup_id}/download")
    def download_backup(backup_id: str):
        try:
            path = vault.backup_path(backup_id)
            vault.read_backup(backup_id)  # 校验存在与完整
        except VaultError as exc:
            raise HTTPException(404, str(exc))
        return FileResponse(
            path,
            media_type="application/vnd.sqlite3",
            filename=f"{backup_id}.db",
        )

    @app.get("/tombstones")
    def tombstones():
        return {"tombstones": vault.list_tombstones()}

    @app.post("/admin/reconcile")
    def admin_reconcile():
        # 备份服务视角的对账：清崩溃残留、确保墓碑在每份备份内已留痕
        vault.cleanup_staging()
        return {"status": "ok",
                "backups": vault.list_backup_ids(),
                "tombstones": vault.list_tombstones()}

    return app


if "uvicorn" in __import__("sys").modules or \
        os.environ.get("SUBTITLE_AUTO_APP") == "1":
    app = create_backup_app()
