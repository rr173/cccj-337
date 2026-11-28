"""端到端测试夹具。"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def program(client):
    """节目：网格 1000ms；初始锚点 稿钟0 → 节目钟0。"""
    r = client.post("/programs", json={
        "code": "E01", "name": "直播一期",
        "grid_ms": 1000,
        "anchor_script": 0, "anchor_program": 0,
    })
    assert r.status_code == 201, r.text
    return r.json()["program_id"]


def add_line(client, pid, code, s_start, s_end, texts):
    """以等长拆段登记一条台词。"""
    n = len(texts)
    step = (s_end - s_start) // n
    splits = []
    for i, t in enumerate(texts):
        splits.append({
            "idx": i,
            "s_start": s_start + i * step,
            "s_end": s_start + (i + 1) * step if i < n - 1 else s_end,
            "text": t,
        })
    r = client.post(f"/programs/{pid}/lines", json={
        "code": code, "s_start": s_start, "s_end": s_end, "splits": splits,
    })
    assert r.status_code == 201, r.text
    return r.json()
