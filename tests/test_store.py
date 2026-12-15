"""SQLite board storage: persistence, versioning, validation, API routes."""
import http.client
import importlib.util
import json
import stat
import threading
from http.server import HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def rmbr(tmp_path, monkeypatch):
    for k in ("RMBR_HOST", "RMBR_TOKEN", "RMBR_ALLOWED_HOSTS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("RMBR_CONFIG", "/nonexistent/rmbr.json")
    monkeypatch.setenv("RMBR_DB", str(tmp_path / "sub" / "rmbr.db"))
    spec = importlib.util.spec_from_file_location("rmbr_store_test", ROOT / "rmbr.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BOARD = {
    "todo": [{"id": "a", "title": "First", "detail": "d", "tag": "life", "due": ""},
             {"id": "b", "title": "Second", "notes": "long\nnotes", "tag": "build", "due": "2027-01-02"}],
    "doing": [{"id": "c", "title": "Walk 10k", "tag": "health"}],
    "done": [],
}
DOCK = [{"type": "rx", "icon": "Rx", "title": "Meds", "fields": {"Dose": "1"}}]


def test_empty_store_not_initialized(rmbr):
    b = rmbr.store().board()
    assert b["initialized"] is False and b["version"] == 0
    assert b["board"] == {"todo": [], "doing": [], "done": []}


def test_db_file_is_private(rmbr):
    p = rmbr.store().path
    assert stat.S_IMODE(p.stat().st_mode) == 0o600


def test_roundtrip_keeps_order_and_fields(rmbr):
    s = rmbr.store()
    assert s.save_board(BOARD, DOCK, 0) == 1
    b = s.board()
    assert b["initialized"] is True and b["version"] == 1
    assert [c["id"] for c in b["board"]["todo"]] == ["a", "b"]
    assert b["board"]["todo"][1]["notes"] == "long\nnotes"
    assert b["board"]["doing"][0]["detail"] == ""  # missing fields default to ""
    assert b["dock"] == DOCK


def test_persists_across_restart(rmbr, monkeypatch):
    rmbr.store().save_board(BOARD, DOCK, 0)
    monkeypatch.setattr(rmbr, "STORE", None)
    assert rmbr.store().board()["board"]["doing"][0]["title"] == "Walk 10k"


def test_stale_version_rejected(rmbr):
    s = rmbr.store()
    s.save_board(BOARD, DOCK, 0)
    assert s.save_board({"todo": [], "doing": [], "done": []}, [], 0) is None
    assert len(s.board()["board"]["todo"]) == 2  # untouched


def test_balance_persists(rmbr, monkeypatch):
    rmbr.store()
    rmbr.set_balance(4217, "Rent Jan 1")
    monkeypatch.setattr(rmbr, "STORE", None)
    rmbr.STATE["bank_balance"] = None
    rmbr.store()
    assert rmbr.STATE["bank_balance"] == 4217 and rmbr.STATE["next_bill"] == "Rent Jan 1"


@pytest.mark.parametrize("bad", [
    {}, {"board": []}, {"board": {"todo": "x"}}, {"board": {"todo": [1]}},
    {"board": {"todo": []}, "dock": {}},
])
def test_valid_board_rejects_bad_shapes(rmbr, bad):
    assert rmbr.valid_board(bad) is False


def _serve(rmbr):
    srv = HTTPServer(("127.0.0.1", 0), rmbr.RmbrHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _req(port, method, path, body=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    data = json.dumps(body).encode() if body is not None else None
    c.request(method, path, body=data, headers={"X-RMBR": "1", "Content-Type": "application/json"})
    r = c.getresponse()
    return r.status, json.loads(r.read() or b"{}")


def test_api_board_roundtrip_and_conflict(rmbr):
    srv = _serve(rmbr)
    port = srv.server_address[1]
    try:
        st, d = _req(port, "GET", "/api/board")
        assert st == 200 and d["initialized"] is False
        st, d = _req(port, "POST", "/api/board", {"board": BOARD, "dock": DOCK, "version": 0})
        assert st == 200 and d["version"] == 1
        st, d = _req(port, "POST", "/api/board", {"board": BOARD, "dock": DOCK, "version": 0})
        assert st == 409 and d["version"] == 1 and d["board"]["todo"][0]["id"] == "a"
        st, d = _req(port, "POST", "/api/board", {"board": "nope"})
        assert st == 400
    finally:
        srv.shutdown()


def test_ask_context_includes_board(rmbr, monkeypatch):
    rmbr.store().save_board(BOARD, DOCK, 0)
    captured = {}

    class FakeResp:
        def read(self):
            return json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()

    def fake_urlopen(req, timeout=0):
        captured["body"] = json.loads(req.data)
        return FakeResp()

    monkeypatch.setattr(rmbr.urllib.request, "urlopen", fake_urlopen)
    srv = _serve(rmbr)
    try:
        st, d = _req(srv.server_address[1], "POST", "/api/ask", {"question": "what's next?"})
        assert st == 200 and d["answer"] == "ok"
        system = captured["body"]["messages"][0]["content"]
        assert "Board DOING" in system and "Walk 10k" in system and "Second (due 2027-01-02)" in system
    finally:
        srv.shutdown()
