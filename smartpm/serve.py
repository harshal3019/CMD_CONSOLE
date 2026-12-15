"""``smartpm serve``: a small local HTTP/JSON API so a voice assistant can drive smartpm.

Security model:

* Listens on 127.0.0.1 only. Requests whose ``Host`` header is not this machine are refused
  (blocks DNS-rebinding from web pages).
* Every endpoint except ``/v1/health`` needs ``Authorization: Bearer <token>``. The token is created
  once and kept in the smartpm data folder (``smartpm serve --show-token``); ``--new-token`` replaces it.
  Browsers cannot send that header cross-origin without a CORS preflight, which is never answered.
* Nothing changes the machine in one call. ``POST /v1/plan`` returns what would happen and a
  ``plan_id``; only ``POST /v1/confirm`` with that id (single use, 5 minutes) acts on it. The engine's
  policy, safety check, cooldown, pins, history and audit log apply as on the command line. A plan
  never uses ``--force``: a BLOCK verdict stays blocked.

Endpoints (JSON in, JSON out):

* ``GET  /v1/health``                      -> ``{"ok": true, "version": ...}``
* ``POST /v1/recommend``  ``{"task": "...", "ai": false}``
* ``POST /v1/check``      ``{"ref": "pip:requests"}``
* ``POST /v1/plan``       ``{"action": "install|upgrade|uninstall", "refs": ["git", "npm:typescript"]}``
* ``POST /v1/confirm``    ``{"plan_id": "..."}``
* ``GET  /v1/history?limit=20``

Dashboard extras (``smartpm dashboard``; the same token rules apply):

* ``GET  /``                               -> the dashboard page (static; no data, no token needed)
* ``GET  /v1/overview``                    -> environment + one row per package manager
* ``GET  /v1/installed?ecosystem=winget``  -> installed packages of one manager
* ``GET  /v1/outdated?ecosystem=winget``   -> available updates of one manager (pins marked)
* ``POST /v1/search``     ``{"query": "7zip", "ecosystem": null}``
* ``GET  /v1/pins``
* ``POST /v1/plan``       ``{"action": "rollback", "history_id": 42}`` (then ``/v1/confirm`` as usual)
"""

from __future__ import annotations

import dataclasses
import hmac
import json
import os
import secrets
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import parse_qs, urlparse

from smartpm import __version__
from smartpm.errors import SmartpmError
from smartpm.models import Verdict
from smartpm.paths import data_dir
from smartpm.spec import parse_ref

if TYPE_CHECKING:
    from smartpm.engine import Engine

DEFAULT_PORT = 8765
PLAN_TTL_SECONDS = 300
MAX_BODY = 64 * 1024
ACTIONS = ("install", "upgrade", "uninstall", "rollback")


def token_path() -> Path:
    return data_dir() / "serve-token"


def get_token(renew: bool = False) -> str:
    """The API token, created on first use (owner-only file permissions where the OS has them)."""
    path = token_path()
    if not renew and path.is_file():
        tok = path.read_text(encoding="utf-8").strip()
        if len(tok) >= 32:
            return tok
    tok = secrets.token_urlsafe(32)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(tok + "\n")
    os.replace(tmp, path)
    return tok


def to_json(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {k: to_json(v) for k, v in dataclasses.asdict(obj).items()}
    if isinstance(obj, dict):
        return {str(k): to_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [to_json(v) for v in obj]
    if hasattr(obj, "value") and obj.__class__.__module__.startswith("smartpm"):
        return obj.value  # enums such as Verdict
    return obj


class ApiError(Exception):
    def __init__(self, status: int, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.status, self.message, self.hint = status, message, hint


@dataclasses.dataclass
class PendingPlan:
    id: str
    action: str
    refs: list[str]
    items: list[dict[str, Any]]
    expires: float
    history_id: int | None = None


class Api:
    """The request logic, separate from HTTP so it can be tested directly."""

    def __init__(self, engine_factory: Callable[[], Engine], clock: Callable[[], float] = time.time) -> None:
        self.engine_factory = engine_factory
        self.clock = clock
        self.plans: dict[str, PendingPlan] = {}
        self.lock = threading.Lock()  # one change at a time

    # ----- endpoints ---------------------------------------------------------------------
    def health(self) -> dict[str, Any]:
        return {"ok": True, "version": __version__}

    def recommend(self, body: dict[str, Any]) -> dict[str, Any]:
        from smartpm import recommend as rec
        from smartpm.direct.assets import current_os
        from smartpm.llm import ClaudeAdvisor

        task = _str(body, "task")
        engine = self.engine_factory()
        advisor = ClaudeAdvisor.from_env() if body.get("ai") else None
        result = rec.recommend(task, engine.registry, advisor=advisor, ask_llm=bool(body.get("ai")), os_name=current_os())
        return {"task": task, **to_json(result)}

    def check(self, body: dict[str, Any]) -> dict[str, Any]:
        ref = _str(body, "ref")
        engine = self.engine_factory()
        backend, name, report = engine.check(parse_ref(ref))
        return {"ref": f"{backend.name}:{name}", "verdict": report.verdict.value, "reasons": report.reasons,
                "policy": report.policy, "safety": to_json(report)}

    def plan(self, body: dict[str, Any]) -> dict[str, Any]:
        action = _str(body, "action")
        if action not in ACTIONS:
            raise ApiError(400, f"action must be one of {', '.join(ACTIONS)}.")
        if action == "rollback":
            return self._plan_rollback(body)
        refs = body.get("refs")
        if not isinstance(refs, list) or not refs or not all(isinstance(r, str) and r.strip() for r in refs) or len(refs) > 20:
            raise ApiError(400, "refs must be a list of 1-20 package references.")
        engine = self.engine_factory()
        items = []
        for raw in refs:
            items.append(self._plan_one(engine, action, raw.strip()))
        plan_id = uuid.uuid4().hex
        actionable = [i for i in items if i["will"] not in ("nothing", "refused")]
        out = {"action": action, "items": items, "plan_id": None, "expires_at": None,
               "say": _speech(action, items)}
        if actionable:
            expires = self.clock() + PLAN_TTL_SECONDS
            with self.lock:
                self._expire()
                self.plans[plan_id] = PendingPlan(plan_id, action, [i["ref"] for i in actionable], items, expires)
            out["plan_id"] = plan_id
            out["expires_at"] = datetime.fromtimestamp(expires, timezone.utc).isoformat()
        return out

    def _plan_one(self, engine: Engine, action: str, raw: str) -> dict[str, Any]:
        try:
            ref = parse_ref(raw)
            if action == "install":
                backend, name, report = engine.check(ref)
                plan = backend.plan(name, ref.version)
                if ref.version is None and plan.action == "install":
                    pick = engine.cooldown(backend, report.facts)
                    if pick.version:
                        plan = backend.plan(name, pick.version)
                        plan.notes.append(pick.note)  # type: ignore[arg-type]
                ready_reasons: list[str] = []
                ready_fix: str | None = None
                if plan.action != "noop":
                    chosen = plan.to_version
                    ready = engine.readiness(backend, name, chosen, report.facts, explicit=ref.version is not None)
                    if ready.version and ready.version != chosen:
                        plan = backend.plan(name, ready.version)
                    plan.notes.extend(n for n in ready.notes() if not n.startswith("BLOCKED"))
                    if ready.blocked:
                        message, ready_fix = ready.block_message()
                        ready_reasons = [message]
                refused = bool(report.policy) or report.verdict is Verdict.BLOCK or bool(ready_reasons)
                will = "refused" if refused else "nothing" if plan.action == "noop" else plan.action
                return {"ref": f"{backend.name}:{name}" + (f"@{ref.version}" if ref.version else ""), "will": will,
                        "from": plan.from_version, "to": plan.to_version, "verdict": report.verdict.value,
                        "reasons": report.policy or ready_reasons or report.reasons, "notes": plan.notes,
                        "hint": None if report.policy else ready_fix}
            backend, name = engine.resolve_installed(ref)
            current = backend.installed_version(name)
            if current is None:
                return {"ref": f"{backend.name}:{name}", "will": "nothing", "reasons": ["not installed"]}
            if action == "uninstall":
                return {"ref": f"{backend.name}:{name}", "will": "uninstall", "from": current, "to": None}
            target = backend.plan(name).to_version
            pinned = engine.db.get_pin(backend.name, name)
            will = "nothing" if pinned or target in (None, current) else "upgrade"
            return {"ref": f"{backend.name}:{name}", "will": will, "from": current, "to": target,
                    "reasons": ["pinned"] if pinned else []}
        except SmartpmError as exc:
            item = {"ref": raw, "will": "refused", "reasons": [exc.message], "hint": exc.hint}
            boot = self._bootstrap(engine, raw)
            if boot is not None and boot.automatic:
                item["needs"] = boot.as_dict()
                item["hint"] = f"Install {boot.needs} first: {' '.join(boot.refs)}"
            return item

    @staticmethod
    def _bootstrap(engine: Engine, raw: str):
        from smartpm import bootstrap
        from smartpm.spec import canonical_ecosystem

        try:
            ref = parse_ref(raw)
            return bootstrap.plan_for(engine, canonical_ecosystem(ref.ecosystem)) if ref.ecosystem else None
        except SmartpmError:
            return None

    def confirm(self, body: dict[str, Any]) -> dict[str, Any]:
        plan_id = _str(body, "plan_id")
        with self.lock:
            self._expire()
            pending = self.plans.pop(plan_id, None)
            if pending is None:
                raise ApiError(404, "Unknown or expired plan_id; ask for a new plan.")
            engine = self.engine_factory()
            results = []
            if pending.action == "rollback":
                try:
                    results.append(to_json(engine.rollback(pending.history_id)))
                except SmartpmError as exc:
                    results.append({"op": "rollback", "ok": False, "message": exc.message, "hint": exc.hint,
                                    "blocked": exc.exit_code == 2})
            if pending.action == "install":
                from smartpm import bootstrap

                bootstrap.refresh_path()  # a runtime installed earlier in this session (Node.js...) becomes visible
            for raw in ([] if pending.action == "rollback" else pending.refs):
                ref = parse_ref(raw)
                try:
                    if pending.action == "install":
                        outcome = engine.install(ref)
                    elif pending.action == "upgrade":
                        outcome = engine.upgrade(ref)
                    else:
                        outcome = engine.uninstall(ref)
                    results.append(to_json(outcome))
                except SmartpmError as exc:
                    results.append({"ecosystem": ref.ecosystem, "name": ref.name, "op": pending.action, "ok": False,
                                    "message": exc.message, "hint": exc.hint, "blocked": exc.exit_code == 2})
        ok = all(r.get("ok") for r in results)
        return {"plan_id": plan_id, "ok": ok, "results": results,
                "say": f"Done: {pending.action} of {len(results)} package(s) {'succeeded' if ok else 'had problems'}."}

    def history(self, query: dict[str, list[str]]) -> dict[str, Any]:
        try:
            limit = max(1, min(200, int((query.get("limit") or ["20"])[0])))
        except ValueError:
            raise ApiError(400, "limit must be a number.") from None
        return {"history": to_json(self.engine_factory().db.history(limit=limit))}

    def _plan_rollback(self, body: dict[str, Any]) -> dict[str, Any]:
        hid = body.get("history_id")
        if not isinstance(hid, int) or isinstance(hid, bool) or hid < 1:
            raise ApiError(400, "history_id must be a positive number.")
        engine = self.engine_factory()
        try:
            rb = engine.plan_rollback(hid)
        except SmartpmError as exc:
            item = {"ref": f"#{hid}", "will": "refused", "reasons": [exc.message], "hint": exc.hint}
            return {"action": "rollback", "items": [item], "plan_id": None, "expires_at": None,
                    "say": f"I can't undo change {hid}."}
        e = rb.entry
        ref = f"{e.ecosystem}:{e.name}"
        current = engine.backend_for(e.ecosystem, e.scope).installed_version(e.name)
        item = {"ref": ref, "will": rb.action, "from": current, "to": rb.version, "reasons": [], "notes": [rb.describe()]}
        expires = self.clock() + PLAN_TTL_SECONDS
        plan_id = uuid.uuid4().hex
        with self.lock:
            self._expire()
            self.plans[plan_id] = PendingPlan(plan_id, "rollback", [ref], [item], expires, history_id=hid)
        say = f"I will undo change {hid}: " + (f"remove {ref}" if rb.action == "uninstall" else f"put {ref} back to {rb.version}")
        return {"action": "rollback", "items": [item], "plan_id": plan_id,
                "expires_at": datetime.fromtimestamp(expires, timezone.utc).isoformat(), "say": say + ". Shall I go ahead?"}

    # ----- dashboard reads -----------------------------------------------------------------
    def overview(self) -> dict[str, Any]:
        from smartpm import status

        engine = self.engine_factory()
        return {"environment": status.environment(), "backends": status.backend_rows(engine),
                "pins": len(engine.db.pins())}

    def _one_backend(self, engine: Engine, query: dict[str, list[str]]):
        eco = (query.get("ecosystem") or [""])[0].strip()
        if not eco:
            raise ApiError(400, "ecosystem is required, e.g. ?ecosystem=winget")
        from smartpm.spec import canonical_ecosystem

        try:
            backend = engine.registry.get(canonical_ecosystem(eco))
        except (KeyError, SmartpmError):
            raise ApiError(404, f"Unknown package manager '{eco}'.") from None
        problem = backend.unavailable_reason()
        if problem:
            raise ApiError(409, problem[0], problem[1] or None)
        return backend

    def installed(self, query: dict[str, list[str]]) -> dict[str, Any]:
        engine = self.engine_factory()
        backend = self._one_backend(engine, query)
        pkgs = sorted(backend.installed(), key=lambda p: p.name.lower())
        return {"ecosystem": backend.name, "packages": to_json(pkgs)}

    def outdated(self, query: dict[str, list[str]]) -> dict[str, Any]:
        engine = self.engine_factory()
        backend = self._one_backend(engine, query)
        pins = {(p["ecosystem"], p["name"]) for p in engine.db.pins()}
        pkgs = backend.outdated()
        for p in pkgs:
            p.pinned = p.pinned or (p.ecosystem, p.name.lower()) in pins
        return {"ecosystem": backend.name, "packages": to_json(pkgs)}

    def search(self, body: dict[str, Any]) -> dict[str, Any]:
        from smartpm import find

        q = _str(body, "query")
        eco = body.get("ecosystem")
        try:
            limit = max(1, min(50, int(body.get("limit") or 10)))
        except (TypeError, ValueError):
            raise ApiError(400, "limit must be a number.") from None
        result = find.find(self.engine_factory(), q, [eco] if eco else None, limit, top=50)
        results = [{"ecosystem": h.ecosystem, "name": h.name, "version": h.version, "display_name": h.about,
                    "description": None, "install": h.install, "score": h.score} for h in result.hits]
        return {"query": q, "results": results, "warnings": result.warnings,
                "not_searched": [e for e, _ in result.not_searched]}

    def pins(self) -> dict[str, Any]:
        return {"pins": to_json(self.engine_factory().db.pins())}

    def _expire(self) -> None:
        now = self.clock()
        for pid in [p for p, plan in self.plans.items() if plan.expires < now]:
            del self.plans[pid]

    # ----- dispatch ----------------------------------------------------------------------
    def handle(self, method: str, path: str, body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        url = urlparse(path)
        routes = {("GET", "/v1/health"): lambda: self.health(),
                  ("POST", "/v1/recommend"): lambda: self.recommend(body or {}),
                  ("POST", "/v1/check"): lambda: self.check(body or {}),
                  ("POST", "/v1/plan"): lambda: self.plan(body or {}),
                  ("POST", "/v1/confirm"): lambda: self.confirm(body or {}),
                  ("GET", "/v1/history"): lambda: self.history(parse_qs(url.query)),
                  ("GET", "/v1/overview"): lambda: self.overview(),
                  ("GET", "/v1/installed"): lambda: self.installed(parse_qs(url.query)),
                  ("GET", "/v1/outdated"): lambda: self.outdated(parse_qs(url.query)),
                  ("POST", "/v1/search"): lambda: self.search(body or {}),
                  ("GET", "/v1/pins"): lambda: self.pins()}
        fn = routes.get((method, url.path))
        if fn is None:
            known = {p for _, p in routes}
            return (405 if url.path in known else 404), {"ok": False, "error": f"No {method} {url.path}."}
        try:
            return 200, fn()
        except ApiError as exc:
            return exc.status, {"ok": False, "error": exc.message, "hint": exc.hint}
        except SmartpmError as exc:
            return 422, {"ok": False, "error": exc.message, "hint": exc.hint}


def _str(body: dict[str, Any], key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ApiError(400, f"'{key}' is required (a non-empty string).")
    return value.strip()


def _speech(action: str, items: list[dict[str, Any]]) -> str:
    """One sentence a voice assistant can read out before asking for confirmation."""
    doing = [f"{i['will']} {i['ref']}" + (f" {i['to']}" if i.get("to") and i["will"] != "uninstall" else "") for i in items
             if i["will"] not in ("nothing", "refused")]
    refused = [i["ref"] for i in items if i["will"] == "refused"]
    parts = []
    if doing:
        parts.append("I will " + ", ".join(doing) + ". Shall I go ahead?")
    if refused:
        parts.append("I can't " + action + " " + ", ".join(refused) + ".")
    return " ".join(parts) or "Nothing to do."


#: Content-Security-Policy for the dashboard page: its own inline code only, talks only to this server.
PAGE_CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; "
            "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def dashboard_page() -> bytes:
    from importlib import resources

    return resources.files("smartpm").joinpath("data/dashboard.html").read_bytes()


def make_handler(api: Api, token: str, port_ref: list[int], page: bytes | None = None) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = f"smartpm/{__version__}"
        sys_version = ""

        def log_message(self, fmt: str, *args: Any) -> None:  # quiet; the audit log records changes
            if os.environ.get("SMARTPM_SERVE_LOG"):
                sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

        def _drain(self) -> None:
            """Read an unread request body before answering early (401/403/413/415).

            The connection closes after every answer; closing a socket with unread data makes the
            OS send a reset (Windows especially), and the client may then see a dropped connection
            instead of the answer. Bodies above the drain limit are not read: the socket just closes.
            """
            if getattr(self, "_body_read", False):
                return
            self._body_read = True
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                return
            if 0 < length <= 16 * MAX_BODY:
                self.rfile.read(length)

        def _send(self, status: int, payload: dict[str, Any]) -> None:
            self._drain()
            data = json.dumps(payload, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def _guard(self) -> bool:
            host = (self.headers.get("Host") or "").lower()
            allowed = {f"127.0.0.1:{port_ref[0]}", f"localhost:{port_ref[0]}"}
            if host not in allowed:
                self._send(403, {"ok": False, "error": "Host not allowed."})
                return False
            if urlparse(self.path).path == "/v1/health" or (page is not None and urlparse(self.path).path == "/"):
                return True
            auth = self.headers.get("Authorization") or ""
            given = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
            if not given or not hmac.compare_digest(given.encode(), token.encode()):
                self._send(401, {"ok": False, "error": "Missing or wrong bearer token.",
                                 "hint": "smartpm serve --show-token prints it."})
                return False
            return True

        def _send_page(self) -> None:
            assert page is not None
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", PAGE_CSP)
            self.end_headers()
            self.wfile.write(page)

        def do_GET(self) -> None:  # noqa: N802 - http.server API
            if not self._guard():
                return
            if page is not None and urlparse(self.path).path == "/":
                self._send_page()
            else:
                self._send(*api.handle("GET", self.path, None))

        def do_POST(self) -> None:  # noqa: N802
            if not self._guard():
                return
            if not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
                self._send(415, {"ok": False, "error": "Send JSON (Content-Type: application/json)."})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY:
                self.close_connection = True  # _send drains a moderately large body first
                self._send(413, {"ok": False, "error": f"Body must be at most {MAX_BODY} bytes."})
                return
            self._body_read = True
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                self._send(400, {"ok": False, "error": "Body is not valid JSON."})
                return
            if not isinstance(body, dict):
                self._send(400, {"ok": False, "error": "Body must be a JSON object."})
                return
            self._send(*api.handle("POST", self.path, body))

        def do_PUT(self) -> None:  # noqa: N802
            self._send(405, {"ok": False, "error": "Method not allowed."})

        do_DELETE = do_PATCH = do_PUT  # noqa: N815

        def do_OPTIONS(self) -> None:  # noqa: N802 - no CORS: browsers may not call this API
            self._send(405, {"ok": False, "error": "Method not allowed."})

    return Handler


def make_server(api: Api, token: str, port: int = DEFAULT_PORT, page: bytes | None = None) -> ThreadingHTTPServer:
    """A server bound to 127.0.0.1 (``port`` 0 = any free port). ``page``: also serve the dashboard at ``/``."""
    port_ref = [port]
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(api, token, port_ref, page))
    port_ref[0] = server.server_address[1]
    server.daemon_threads = True
    return server
