"""Install footprint: what an app install added, what an uninstall left, and cleaning it up."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from smartpm import cli, footprint
from smartpm.models import PackageRef
from smartpm.runner import RunResult

from conftest import FakeRunner

runner = CliRunner()


def snap(**cats):
    base = {c: {} for c in footprint.CATEGORIES}
    base.update(cats)
    base.setdefault("free", 10_000_000_000)
    return base


def test_diff_lists_only_new_items_with_folder_size(tmp_path):
    app = tmp_path / "Acme"
    app.mkdir()
    (app / "acme.exe").write_bytes(b"x" * 2048)
    before = snap(services={"Old": "Old service"}, folders={str(tmp_path / "Old"): ""}, free=50 * 1024 ** 2)
    after = snap(services={"Old": "Old service", "AcmeUpdate": "Acme Update"},
                 startup={"reg:HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Run\\Acme": "acme.exe /tray"},
                 ports={"TCP 5939": "acme.exe"}, folders={str(tmp_path / "Old"): "", str(app): ""},
                 tasks={"\\AcmeUpdateTask": ""}, free=10 * 1024 ** 2)
    fp = footprint.diff(before, after)
    assert [i["key"] for i in fp["services"]] == ["AcmeUpdate"]
    assert fp["folders"][0]["size"] == 2048 and fp["folders"][0]["info"] == "2 KB"
    assert fp["disk_used"] == 40 * 1024 ** 2 and "Old" not in json.dumps(fp["services"])
    text = footprint.summary(fp)
    assert "1 service" in text and "1 startup item" in text and "1 scheduled task" in text
    assert "listening on TCP 5939" in text and "1 folder (2 KB)" in text and "about 40.0 MB of disk" in text
    assert footprint.summary(footprint.diff(snap(), snap())) == "no startup items, services, tasks, ports or new folders"
    unknown = footprint.diff(snap(services=None), snap(services={"New": ""}))
    assert "services" not in unknown  # could not read before: never reported


def test_scheduled_tasks_are_read_from_schtasks(monkeypatch):
    monkeypatch.setattr(footprint, "windows", lambda: True)
    out = '"\\\\Acme\\\\Update","12/16/2026 3:00:00 AM","Ready"\n"\\\\Acme\\\\Update","N/A","Ready"\nINFO: noise\n'.replace("\\\\", "\\")
    fake = FakeRunner(["schtasks"], {("schtasks",): RunResult([], 0, out, "")})
    assert footprint.tasks(fake) == {"\\Acme\\Update": ""}


def test_collect_reads_this_computer_without_changing_it():
    s = footprint.collect()
    assert set(footprint.CATEGORIES) <= set(s) and "free" in s


def app_engine(engine, monkeypatch, *snaps):
    engine.footprints = True
    engine.registry.get("fake").kind = "app"
    seq = list(snaps)
    monkeypatch.setattr(footprint, "collect", lambda runner=None: seq.pop(0))
    return engine


def test_app_install_records_footprint_and_uninstall_finds_leftovers(engine, monkeypatch, tmp_path):
    folder = str(tmp_path / "Acme")
    app_engine(engine, monkeypatch, snap(), snap(services={"AcmeSvc": "Acme"}, folders={folder: ""}))
    monkeypatch.setattr(footprint, "service_detail", lambda name: "Acme, start: automatic, running")
    out = engine.install(PackageRef("fake", "tool"))
    assert out.footprint["services"][0]["info"] == "Acme, start: automatic, running"
    assert any("Changed during the install: 1 service, 1 folder" in n for n in out.notes)
    rec = footprint.load("fake:tool")
    assert rec["history_id"] == out.history_id and rec["uninstalled"] is None

    monkeypatch.setattr(footprint, "exists", lambda cat, key, runner=None: cat == "folders")
    gone = engine.uninstall(PackageRef("fake", "tool"))
    assert [i["key"] for i in gone.leftovers] == [folder]
    assert any("Left behind (1): folder" in n and "smartpm footprint fake:tool --clean" in n for n in gone.notes)
    assert footprint.load("fake:tool")["uninstalled"] == gone.history_id


def test_library_installs_and_upgrades_take_no_snapshot(engine, monkeypatch):
    engine.footprints = True
    monkeypatch.setattr(footprint, "collect", lambda runner=None: (_ for _ in ()).throw(AssertionError("no snapshot")))
    assert engine.install(PackageRef("fake", "tool")).footprint is None  # the fake is a library by default
    engine.registry.get("fake").kind = "app"
    engine.install(PackageRef("fake", "lib"))
    engine.footprints = False
    assert engine.install(PackageRef("fake", "tool", "1.0")).footprint is None


def recorded(tmp_path, monkeypatch, uninstalled=True):
    root = tmp_path / "Programs"
    (root / "Acme" / "data").mkdir(parents=True)
    (root / "Acme" / "data" / "cfg.json").write_text("{}", encoding="utf-8")
    outside = tmp_path / "elsewhere" / "Acme2"
    outside.mkdir(parents=True)
    monkeypatch.setattr(footprint, "folder_roots", lambda: [root])
    footprint.save("fake:tool", 1, {"folders": [{"key": str(root / "Acme"), "info": "1 KB", "size": 2},
                                                {"key": str(outside), "info": "0 B", "size": 0}],
                                    "ports": [{"key": "TCP 5939", "info": "acme.exe"}], "disk_used": 0})
    rec = footprint.load("fake:tool")
    if uninstalled:
        rec["uninstalled"] = 2
        footprint.update(rec)
    return root / "Acme", outside


def test_footprint_command_lists_and_shows(tmp_path, monkeypatch):
    acme, _ = recorded(tmp_path, monkeypatch, uninstalled=False)
    listing = runner.invoke(cli.app, ["footprint"])
    assert listing.exit_code == 0 and "fake:tool" in listing.output and "installed" in listing.output
    data = json.loads(runner.invoke(cli.app, ["--json", "footprint", "fake:tool"]).stdout)
    assert {i["key"]: i["present"] for i in data["items"]}[str(acme)] is True
    refused = runner.invoke(cli.app, ["--json", "footprint", "fake:tool", "--clean"])
    assert refused.exit_code != 0 and "still installed" in refused.stdout
    missing = runner.invoke(cli.app, ["footprint", "fake:other"])
    assert missing.exit_code != 0 and "No footprint recorded" in missing.output


def test_clean_removes_only_safe_leftovers(tmp_path, monkeypatch):
    acme, outside = recorded(tmp_path, monkeypatch)
    dry = json.loads(runner.invoke(cli.app, ["--json", "footprint", "fake:tool", "--clean", "--dry-run"]).stdout)
    assert [i["key"] for i in dry["remove"]] == [str(acme)] and dry["keep"][0]["key"] == str(outside)
    assert "not directly inside a watched install folder" in dry["keep"][0]["why"] and acme.exists()
    assert "Nothing removed" in runner.invoke(cli.app, ["footprint", "fake:tool", "--clean"]).output  # not confirmed
    res = runner.invoke(cli.app, ["--yes", "footprint", "fake:tool", "--clean"])
    assert res.exit_code == 0 and not acme.exists() and outside.exists()
    assert [i["key"] for i in footprint.load("fake:tool")["leftovers"]] == [str(outside)]


def test_folder_safety_rules(tmp_path, monkeypatch):
    root = tmp_path / "Programs"
    root.mkdir()
    monkeypatch.setattr(footprint, "folder_roots", lambda: [root])
    assert footprint._safe_folder(str(root)) == "a top-level system folder"
    assert footprint._safe_folder(str(root / "App")) is None
    assert footprint._safe_folder(str(root / "App" / "deeper")) == "not directly inside a watched install folder"
    assert footprint._safe_folder("relative") == "not a full folder path"
    assert footprint.removable({"category": "programs", "key": "x"}).startswith("the app is still registered")
    assert footprint.removable({"category": "path", "key": "C:\\x", "info": "machine"}).startswith("machine PATH")
