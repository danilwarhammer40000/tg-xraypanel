import json
import os

from core import subscription as S


class _R:
    returncode = 0
    stderr = ""


def test_pull_archive_signed_with_clients(tmp_path):
    d = tmp_path / "s"
    d.mkdir()
    j = tmp_path / "json"
    j.mkdir()
    base = tmp_path / "pull"
    base.mkdir()
    cfg = {"dir": str(d), "json_dir": str(j),
           "pull": {"age_pub": "age1test", "dir": str(base), "clients": True, "sign_key": "/k"}}
    seen = {}

    def run(cmd, **kw):
        if cmd[0] == "tar":
            seen["names"] = cmd[5:]
            seen["clients"] = json.load(open(os.path.join(cmd[2], "clients.json")))
        elif cmd[0] == "age":
            open(cmd[cmd.index("-o") + 1], "wb").write(b"enc")
        elif cmd[0] == "ssh-keygen":
            open(cmd[-1] + ".sig", "w").write("sig")
        return _R()

    assert S._publish_pull(cfg, {"bob": "u2", "alice": "u1"}, run) == []
    out = base / os.listdir(base)[0]
    assert sorted(os.listdir(out)) == ["sub.tar.age", "sub.tar.age.sig"]
    assert seen["names"] == ["s", "json", "clients.json"]
    assert seen["clients"] == [{"id": "u1", "email": "alice"}, {"id": "u2", "email": "bob"}]


def test_pull_off_without_config():
    def boom(*a, **k):
        raise AssertionError("run must not be called")

    assert S._publish_pull({"dir": "x", "json_dir": "y", "pull": {}}, {}, boom) == []
