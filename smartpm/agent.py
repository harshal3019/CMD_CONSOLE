"""The machine side of the central dashboard: ``smartpm join``, ``smartpm report``, ``smartpm link``.

``join`` stores the server address and this machine's token in ``fleet.json`` in the smartpm data
folder (owner-only file permissions where the OS has them). The password is never stored.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from smartpm import __version__
from smartpm.errors import SmartpmError
from smartpm.paths import data_dir

if TYPE_CHECKING:
    from smartpm.engine import Engine

TIMEOUT = 20.0
AUTO_TIMEOUT = 5.0
AUTO_RETRY_ENV = 10 * 60  # SMARTPM_SERVER set but the server did not answer: try again after 10 minutes
AUTO_RETRY_POLICY = 6 * 3600  # how often a machine without settings looks at the policy again


def config_path() -> Path:
    return data_dir() / "fleet.json"


def load() -> dict[str, Any] | None:
    try:
        cfg = json.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return cfg if isinstance(cfg, dict) and cfg.get("url") and cfg.get("token") else None


def save(cfg: dict[str, Any]) -> None:
    path = config_path()
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, path)


def link_for(cfg: dict[str, Any]) -> str:
    return f"{cfg['url']}/machine/{cfg.get('ip') or ''}".rstrip("/")


def _client(cfg: dict[str, Any] | None = None, cafile: str | None = None, timeout: float = TIMEOUT) -> httpx.Client:
    verify: Any = (cafile or (cfg or {}).get("cafile")) or True
    return httpx.Client(timeout=timeout, verify=verify, follow_redirects=False,
                        headers={"User-Agent": f"smartpm/{__version__}"})


def _post(client: httpx.Client, url: str, body: dict[str, Any], token: str | None = None) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        r = client.post(url, json=body, headers=headers)
    except httpx.HTTPError as exc:
        raise SmartpmError(f"Cannot reach the smartpm server at {url}: {exc}",
                           hint="Check the address and that `smartpm server start` is running there "
                                "(and that its port is open in the firewall).") from exc
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code != 200 or not data.get("ok"):
        raise SmartpmError(f"The smartpm server said: {data.get('error') or f'HTTP {r.status_code}'}")
    return data


def normalise_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if "://" not in url:
        url = "http://" + url
    if not url.startswith(("http://", "https://")):
        raise SmartpmError(f"Not a server address: {url}", hint="Example: http://10.0.0.5:8800")
    return url


def left_marker() -> Path:
    return data_dir() / "fleet-left"


def license_body() -> dict[str, str] | None:
    """This machine's license for the server (key + secret), or None when it cannot be read or made."""
    from smartpm import licensefile

    try:
        lic, _, _ = licensefile.ensure()
    except OSError:
        return None
    return {"key": lic.key, "secret": lic.secret}


def join(url: str, code: str | None = None, cafile: str | None = None, timeout: float = TIMEOUT) -> dict[str, Any]:
    """Register this machine: with the admin's join ``code``, or without one by its smartpm license.

    Returns username, password (None when the server already knew this license: the earlier
    password still works) and the dashboard link.
    """
    from smartpm.usage import os_user

    url = normalise_url(url)
    body: dict[str, Any] = {"hostname": socket.gethostname(), "user": os_user()}
    lic = license_body()
    if lic:
        body["license"] = lic
    if code:
        body["code"] = code
    elif not lic:
        raise SmartpmError("This machine has no smartpm license, so it needs a join code.",
                           hint="smartpm join <server> --code <join code>")
    with _client(cafile=cafile, timeout=timeout) as c:
        data = _post(c, url + ("/api/agent/join" if code else "/api/agent/register"), body)
    cfg = {"url": url, "machine_id": data["machine_id"], "token": data["token"], "username": data["username"],
           "ip": data["ip"], "cafile": cafile, "license": (lic or {}).get("key")}
    save(cfg)
    left_marker().unlink(missing_ok=True)
    return {"username": data["username"], "password": data.get("password"), "link": link_for(cfg), "url": url,
            "license": cfg["license"]}


def leave() -> dict[str, Any]:
    """Disconnect: the server removes this machine and its sign-in; smartpm stops reporting and
    no longer joins automatically (``smartpm join`` undoes that)."""
    cfg = load()
    out: dict[str, Any] = {"left": cfg is not None, "server_removed": False, "note": None}
    if cfg:
        try:
            with _client(cfg, timeout=AUTO_TIMEOUT * 2) as c:
                _post(c, cfg["url"] + "/api/agent/leave", {}, cfg["token"])
            out["server_removed"] = True
        except SmartpmError as exc:
            out["note"] = f"{exc.message} The admin can remove it with: smartpm server remove {cfg.get('username')}"
        config_path().unlink(missing_ok=True)
    left_marker().write_text("left\n", encoding="utf-8")
    return out


def auto_settings_env() -> dict[str, str] | None:
    url = os.environ.get("SMARTPM_SERVER", "").strip()
    if url:  # without SMARTPM_JOIN_CODE the machine joins by its smartpm license
        return {"server": url, "join_code": os.environ.get("SMARTPM_JOIN_CODE", "").strip(),
                "cafile": os.environ.get("SMARTPM_SERVER_CAFILE", "").strip()}
    return None


def _recent(path: Path, seconds: float) -> bool:
    import time

    try:
        return time.time() - path.stat().st_mtime < seconds
    except OSError:
        return False


def auto_join(policy_loader: Any = None) -> dict[str, Any] | None:
    """Join the dashboard the admin configured, on the first smartpm command of a machine.

    Settings: ``SMARTPM_SERVER`` (+ optional ``SMARTPM_JOIN_CODE`` and ``SMARTPM_SERVER_CAFILE``),
    or ``dashboard:`` in the smartpm policy. Without a join code the machine joins by its license. Returns the new sign-in (``{"error": ...}`` when the
    server could not be reached), or None when there is nothing to do. Never raises.
    """
    try:
        if load() or left_marker().exists():
            return None
        attempt = data_dir() / "fleet-attempt"
        settings = auto_settings_env()
        if settings is None:
            if _recent(attempt, AUTO_RETRY_POLICY):
                return None
            attempt.touch()
            if policy_loader is None:
                from smartpm.policy import load_policy as policy_loader  # noqa: N813
            settings = getattr(policy_loader(), "dashboard", None)
            if not settings:
                return None
        elif _recent(attempt, AUTO_RETRY_ENV):
            return None
        attempt.touch()
        try:
            got = join(settings["server"], settings.get("join_code") or None, settings.get("cafile") or None,
                       timeout=AUTO_TIMEOUT)
        except SmartpmError as exc:
            return {"error": exc.message, "server": settings["server"]}
        attempt.unlink(missing_ok=True)
        report_in_background()
        return got
    except Exception as exc:  # joining must never break the command the user ran
        return {"error": f"automatic dashboard join failed: {exc}"}


def new_password() -> dict[str, Any]:
    cfg = load()
    if not cfg:
        raise SmartpmError("This machine has not joined a smartpm server.",
                           hint="smartpm join <server address> --code <join code>")
    with _client(cfg) as c:
        data = _post(c, cfg["url"] + "/api/agent/password", {}, cfg["token"])
    cfg["ip"] = data.get("ip") or cfg.get("ip")
    save(cfg)
    return {"username": data["username"], "password": data["password"], "link": link_for(cfg)}


def collect(engine: Engine, sample: float = 1.0) -> dict[str, Any]:
    """Everything the dashboard shows about this machine."""
    from smartpm import activity, status, usage

    report: dict[str, Any] = {"system": usage.snapshot(sample), "installed": {}, "outdated": {}, "errors": {}}
    env = status.environment()
    report["smartpm"] = {"version": env["smartpm"], "python": env["python"], "admin": env["admin"]}
    rows = status.backend_rows(engine)
    report["managers"] = [{"ecosystem": r["ecosystem"], "display": r["display"], "available": r["available"],
                           "version": r["version"]} for r in rows if r["supported"]]
    backends = [b for b in engine.registry.all() if b.supported_platform() and b.available()]

    def one(b) -> None:
        try:
            report["installed"][b.name] = [[p.name, p.version] for p in b.installed()]
        except Exception as exc:  # one broken manager must not hide the others
            report["errors"][b.name] = f"list failed: {exc}"
            return
        try:
            report["outdated"][b.name] = [[o.name, o.current, o.latest] for o in b.outdated()]
        except Exception as exc:
            report["errors"][b.name] = f"outdated failed: {exc}"

    by_tool: dict[str, list] = {}
    for b in backends:  # managers sharing a tool (winget, msstore) take turns
        by_tool.setdefault(b.tool or b.name, []).append(b)
    with ThreadPoolExecutor(max_workers=max(1, min(6, len(by_tool)))) as pool:
        list(pool.map(lambda bs: [one(b) for b in bs], by_tool.values()))
    report["history"] = [{"when": h.ts, "op": h.op, "package": f"{h.ecosystem}:{h.name}",
                          "from": h.from_version, "to": h.to_version, "status": h.status,
                          "detail": activity.scrub(str(h.detail))[:300] if h.status != "ok" and h.detail else None}
                         for h in engine.history(30)]
    from smartpm import updatecheck

    report["updates"] = updatecheck.for_report()
    report["activity"] = activity.for_report()
    return report


def send(engine: Engine) -> dict[str, Any]:
    cfg = load()
    if not cfg:
        raise SmartpmError("This machine has not joined a smartpm server.",
                           hint="smartpm join <server address> --code <join code>")
    report = collect(engine)
    body: dict[str, Any] = {"report": report}
    lic = license_body()
    if lic:
        body["license"] = lic
        report["license"] = lic["key"]
    with _client(cfg) as c:
        data = _post(c, cfg["url"] + "/api/agent/report", body, cfg["token"])
    touch_mark()
    if data.get("ip") and data["ip"] != cfg.get("ip"):
        cfg["ip"] = data["ip"]
        save(cfg)
    return {"link": link_for(cfg), "username": cfg.get("username"), "installed":
            sum(len(v) for v in report["installed"].values()), "errors": report["errors"]}


def report_in_background() -> bool:
    """Start ``smartpm report --quiet`` detached, so an install does not wait for it."""
    if not load() or os.environ.get("SMARTPM_NO_REPORT"):
        return False
    touch_mark()
    return spawn(["report", "--quiet"])


def touch_mark() -> None:
    """Note that a report is on its way (see ``activity.report_soon``)."""
    from smartpm import activity

    try:
        mark = activity.mark_path()
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text(datetime.now(timezone.utc).isoformat(timespec="seconds"), encoding="utf-8")
    except OSError:
        pass


def spawn(args: list[str]) -> bool:
    """Run ``smartpm <args>`` detached in the background (no window, output discarded)."""
    cmd = [sys.executable, *args] if getattr(sys, "frozen", False) else [sys.executable, "-m", "smartpm", *args]
    kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if sys.platform == "win32":
        # NEW_PROCESS_GROUP + NO_WINDOW: a hidden console of its own. Not DETACHED_PROCESS: without a
        # console, the tools it runs (pip) are stopped with a Ctrl+C exit and the report comes back empty.
        kwargs["creationflags"] = 0x00000200 | 0x08000000
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(cmd, **kwargs)
        return True
    except OSError:
        return False
