"""Attendance adapter with a SQLite queue, local CLI executor, and scoped MCP client."""
import asyncio
import base64
from contextlib import asynccontextmanager, suppress
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import parse_qs

from fastmcp import Client
from starlette.applications import Starlette
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route
from starlette.requests import ClientDisconnect
import uvicorn

from .attendance_media import capture, cleanup, prepare
from .bridge import Bridge, MAX_BODY, normalize, private_text, settings
from .local_carousel import demo_visual_catalog_request, resolve_local_carousel_actions
from .result import extract_text_urls, load_staged_actions, validate_actions

MAX_ACTION_BODY = 1024 * 1024


class ActionForbidden(ValueError):
    pass


def unique_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON member")
    return value


def invalid_constant(_):
    raise ValueError("invalid JSON constant")


def bearer_matches(request, key):
    values = request.headers.getlist("authorization")
    return len(values) == 1 and hmac.compare_digest(
        values[0].encode("latin-1"), b"Bearer " + key.encode()
    )



def verify_dispatch_gate(config):
    if type(config.get("dispatch_enabled")) is not bool:
        raise ValueError("dispatch_enabled must be boolean")
    civ = config.get("context_isolation_verified")
    if type(civ) is not bool:
        raise ValueError("context_isolation_verified must be boolean")
    if config["dispatch_enabled"] and civ is not True:
        raise ValueError("context isolation must be verified before enabling dispatch")


class Attendance(Bridge):
    def __init__(self, config_path, database, transport=None, cli_runner=None):
        super().__init__(config_path, database, transport, cli_runner=cli_runner)
        self.lock = asyncio.Lock()
        self.media_dir = Path(database).parent / "media-inbox"
        self.results_dir = Path(database).parent / "results"
        self.send_locks = {}
        self.mcp = None
        with self.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS activity(chat TEXT PRIMARY KEY, human_until REAL NOT NULL DEFAULT 0, latest TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS outgoing(id TEXT PRIMARY KEY, chat TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS event_outgoing(event_id TEXT NOT NULL, outgoing_id TEXT NOT NULL, PRIMARY KEY(event_id, outgoing_id))")
            db.execute("CREATE TABLE IF NOT EXISTS effects(id TEXT PRIMARY KEY, operation TEXT NOT NULL, card_count INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS action_payload(id TEXT PRIMARY KEY, digest TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS action_controls(id TEXT PRIMARY KEY, state TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS transcript(id TEXT PRIMARY KEY, chat TEXT NOT NULL, direction TEXT NOT NULL, content TEXT NOT NULL, created REAL NOT NULL)")

    def _candidate_outgoing_ids(self, payload):
        event_id = payload.get("message_id", "")
        chat = payload.get("chat_jid", "")
        chats = {chat}
        with suppress(Exception):
            cfg = settings(self.config_path)
            mgr = cfg.get("manager_jid", "")
            if mgr:
                chats.add(mgr)
                chats.add(cfg.get("chat_aliases", {}).get(mgr, mgr))
            chats.add(cfg.get("chat_aliases", {}).get(chat, chat))
        action_keys = [f"result-{i}" for i in range(10)] + ["outside-hours"]
        candidates = set()
        for target_chat in chats:
            if not target_chat:
                continue
            for action_key in action_keys:
                ident = "AVBOT" + hashlib.sha256(json.dumps([event_id, target_chat, action_key]).encode()).hexdigest()[:24].upper()
                candidates.add(ident)
        return event_id, candidates

    def _outgoing_states_for_event(self, payload):
        event_id, candidates = self._candidate_outgoing_ids(payload)
        states = []
        with self.db() as db:
            if event_id:
                rows = db.execute(
                    "SELECT o.state FROM outgoing o JOIN event_outgoing eo ON o.id = eo.outgoing_id WHERE eo.event_id = ?",
                    (event_id,),
                ).fetchall()
                states.extend(r["state"] for r in rows)
            if candidates:
                placeholders = ",".join("?" for _ in candidates)
                rows = db.execute(
                    f"SELECT state FROM outgoing WHERE id IN ({placeholders})",
                    tuple(candidates),
                ).fetchall()
                states.extend(r["state"] for r in rows)
        return states

    def has_outgoing_for_event(self, payload):
        return bool(self._outgoing_states_for_event(payload))

    def has_uncertain_outgoing_for_event(self, payload):
        return any(state != "accepted" for state in self._outgoing_states_for_event(payload))

    def receive(self, raw, content_type, now):
        config = settings(self.config_path)
        if content_type == "application/x-www-form-urlencoded":
            form = parse_qs(raw.decode(), strict_parsing=True)
            value = json.loads(form["jsonData"][0])
            value["userID"] = form["userID"][0]
        else:
            value = json.loads(raw)
        info = value.get("event", {}).get("Info", {})
        if info.get("Chat") in config.get("chat_aliases", {}):
            info["Chat"] = config["chat_aliases"][info["Chat"]]
        own = info.get("IsFromMe")
        if type(own) is not bool:
            return False
        info["IsFromMe"] = False
        item = normalize(json.dumps(value).encode(), "application/json", config, now)
        if not item:
            return False
        key, payload = item
        payload["sender_name"] = str(info.get("PushName", ""))[:200]
        payload["sender_alt"] = str(info.get("SenderAlt", ""))[:100]
        chat, ident = payload["chat_jid"], payload["message_id"]
        if chat in config.get("excluded_chats", []):
            return False
        with self.db() as db:
            has_unfinished = db.execute(
                "SELECT 1 FROM events WHERE state IN ('pending','human_paused','submitted','running','dispatching','uncertain') LIMIT 1"
            ).fetchone()
            if self._get_active_engine(db) is None or not has_unfinished:
                self._set_active_engine(db, config.get("engine", "codex"))
            if db.execute("SELECT 1 FROM transcript WHERE id=?", (key,)).fetchone():
                return False
            is_bot = bool(db.execute("SELECT 1 FROM outgoing WHERE id=? AND chat=?", (ident, chat)).fetchone())
            direction = "bot" if own and is_bot else "human" if own else "customer"
            if direction == "customer":
                capture(value, payload, key, self.media_dir)
            db.execute("INSERT INTO transcript VALUES(?,?,?,?,?)", (key, chat, direction, payload["text"][:2000], now))
            db.execute("INSERT OR IGNORE INTO activity(chat) VALUES(?)", (chat,))
            if direction == "customer":
                db.execute("UPDATE activity SET latest=? WHERE chat=?", (json.dumps(payload), chat))
                for queued in db.execute("SELECT id,payload FROM events WHERE state IN ('pending','human_paused')").fetchall():
                    prior = json.loads(queued["payload"])
                    if prior["chat_jid"] == chat and prior.get("recheck_after_human"):
                        db.execute("UPDATE events SET state='superseded',updated=? WHERE id=?", (now, queued["id"]))
            if direction == "human":
                stamp = __import__("datetime").datetime.fromisoformat(payload["timestamp"]).timestamp()
                db.execute("UPDATE activity SET human_until=MAX(human_until,?) WHERE chat=?", (stamp + 300, chat))
                row = db.execute("SELECT latest FROM activity WHERE chat=?", (chat,)).fetchone()
                if row["latest"]:
                    pending = [
                        r
                        for r in db.execute("SELECT id,payload FROM events WHERE state IN ('pending','human_paused')")
                        if json.loads(r["payload"])["chat_jid"] == chat
                    ]
                    for entry in pending:
                        db.execute("UPDATE events SET created=?,updated=? WHERE id=?", (now, now, entry["id"]))
                    if not pending:
                        prior = json.loads(row["latest"])
                        prior["recheck_after_human"] = True
                        recheck = "human-" + key
                        db.execute(
                            "INSERT INTO events(id,payload,state,created,updated) VALUES(?,?,'pending',?,?) "
                            "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,state='pending',created=excluded.created,updated=excluded.updated "
                            "WHERE events.state IN ('completed','failed','held')",
                            (recheck, json.dumps(prior), now, now),
                        )
            # Ingestion and queue insert commit together: no lost event after a crash.
            if not own:
                db.execute(
                    "INSERT OR IGNORE INTO events(id,payload,created,updated) VALUES(?,?,?,?)",
                    (key, json.dumps(payload, ensure_ascii=False), now, now),
                )
        return True

    def context(self, chat, now):
        with self.db() as db:
            row = db.execute("SELECT human_until FROM activity WHERE chat=?", (chat,)).fetchone()
            history = [
                dict(r)
                for r in db.execute(
                    "SELECT direction,content,created FROM transcript WHERE chat=? ORDER BY created DESC LIMIT 8",
                    (chat,),
                )
            ][::-1]
            # Keep earlier requests retrievable after a context reset; do not silently lose an open question.
            cutoff = history[0]["created"] if history else now
            earlier = [
                dict(r)
                for r in db.execute(
                    "SELECT direction,content,created FROM transcript WHERE chat=? AND created<? ORDER BY created",
                    (chat, cutoff),
                )
            ]
        return {
            "human_until": row["human_until"] if row else 0,
            "now": now,
            "history": history,
            "earlier_history": earlier,
        }

    async def on_submitted(self, payload):
        for operation, body in [
            ("read", {}),
            ("presence", {"State": "composing"}),
        ]:
            await self.action(
                {
                    "chat_jid": payload["chat_jid"],
                    "event_id": payload["message_id"],
                    "action_id": "backend-" + operation,
                    "operation": operation,
                    "body": body,
                }
            )

    async def on_aborted(self, payload):
        with suppress(Exception):
            await self.action(
                {
                    "chat_jid": payload["chat_jid"],
                    "event_id": payload["message_id"],
                    "action_id": "backend-paused",
                    "operation": "presence",
                    "body": {"State": "paused"},
                }
            )

    async def _resolve_actions_ref(self, ident, config, payload):
        results_dir = Path(config["results_dir"]) if config.get("results_dir") else self.results_dir
        expected_job_id = payload.get("job_id")
        allowed_url_hosts = config.get("allowed_url_hosts", [])
        local_candidate = results_dir / (ident + ".json")
        if (
            expected_job_id is not None
            or local_candidate.exists()
            or local_candidate.is_symlink()
            or not config.get("connector_url")
        ):
            return load_staged_actions(
                ident,
                results_dir,
                expected_job_id=expected_job_id,
                require_job_binding=True,
                allowed_url_hosts=allowed_url_hosts,
            )
        from .connector import endpoint
        import httpx2 as httpx

        async with httpx.AsyncClient(timeout=25, trust_env=False, follow_redirects=False) as client:
            async with client.stream(
                "GET",
                endpoint(config["connector_url"]) + "/results/" + ident,
                headers={"Authorization": "Bearer " + private_text(Path(config["connector_key_file"]))},
            ) as response:
                if response.status_code != 200:
                    raise ValueError("result unavailable")
                raw = bytearray()
                async for part in response.aiter_bytes():
                    if len(raw) + len(part) > 4 * 1024 * 1024:
                        raise ValueError("result too large")
                    raw.extend(part)
        return json.loads(raw)

    async def on_finished(self, payload, answer=None):
        try:
            config = settings(self.config_path)
            if config.get("reply_mode") == "actions" and answer is not None:
                value = json.loads(answer)
                if isinstance(value, dict) and set(value) == {"actions_ref"}:
                    ident = value["actions_ref"]
                    if not isinstance(ident, str) or not re.fullmatch(r"[a-f0-9]{32}", ident):
                        raise ValueError("invalid result reference")
                    value = await self._resolve_actions_ref(ident, config, payload)
                validate_actions(value, allowed_url_hosts=config.get("allowed_url_hosts", []))
                catalog_request = demo_visual_catalog_request(payload.get("text"), config=config)
                if catalog_request is not None:
                    value = catalog_request
                value = resolve_local_carousel_actions(value, config=config)
                validate_actions(value, allowed_url_hosts=config.get("allowed_url_hosts", []))
                for index, action in enumerate(value["actions"]):
                    action_body = dict(action["body"])
                    request = {
                        "chat_jid": payload["chat_jid"],
                        "event_id": payload["message_id"],
                        "action_id": "result-" + str(index),
                        "operation": action["operation"],
                        "body": action_body,
                    }
                    if action["operation"] == "handoff":
                        request.update(
                            operation="text",
                            chat_jid=config["manager_jid"],
                            source_chat=payload["chat_jid"],
                        )
                    result = await self.action(request)
                    if result["status"] in {"human_paused", "stale_event", "inactive_event"}:
                        break
                    if result["status"] == "outside_online_hours":
                        if action["operation"] == "handoff":
                            raise ValueError("handoff not accepted")
                        outside_res = await self.action(
                            {
                                "chat_jid": payload["chat_jid"],
                                "event_id": payload["message_id"],
                                "action_id": "outside-hours",
                                "operation": "text",
                                "body": {"Body": "Os pedidos online estão fechados neste horário."},
                            }
                        )
                        if outside_res["status"] == "uncertain":
                            raise ValueError("guarded action uncertain")
                        break
                    if result["status"] == "uncertain":
                        raise ValueError("guarded action uncertain")
                    if result["status"] != "accepted":
                        raise ValueError("guarded action not accepted")
        finally:
            with suppress(Exception):
                await self.action(
                    {
                        "chat_jid": payload["chat_jid"],
                        "event_id": payload["message_id"],
                        "action_id": "backend-paused",
                        "operation": "presence",
                        "body": {"State": "paused"},
                    }
                )

    async def call_mcp(self, arguments):
        if self.mcp is None:
            raise RuntimeError("MCP unavailable")
        return await self.mcp.call_tool("api_call", arguments)

    async def download_media(self, kind, body):
        config = settings(self.config_path)
        path = "/chat/downloadaudio" if kind == "audioMessage" else "/chat/downloadimage"
        result = await self.call_mcp(
            {
                "method": "POST",
                "path_template": path,
                "instance_id": config["instance_ids"][0],
                "body": body,
                "confirmed": True,
            }
        )
        if result.is_error:
            raise ValueError("download unavailable")
        value = result.data
        for _ in range(4):
            if isinstance(value, str):
                value = json.loads(value)
            elif isinstance(value, dict) and "Data" in value:
                break
            elif isinstance(value, dict) and "data" in value:
                value = value["data"]
            else:
                raise ValueError("invalid download response")
        encoded = value["Data"].split(",", 1)[1]
        if len(encoded) > 16 * 1024 * 1024:
            raise ValueError("media too large")
        return base64.b64decode(encoded, validate=True)

    async def prepare_media(self, now):
        cleanup(self.media_dir)
        with self.db() as db:
            rows = db.execute("SELECT id,payload FROM events WHERE state='pending' ORDER BY created").fetchall()
        for row in rows:
            payload = json.loads(row["payload"])
            if self.context(payload["chat_jid"], now)["human_until"] > now:
                continue
            if payload.get("media_status") not in ("pending", "download_pending"):
                continue
            await prepare(payload, self.media_dir, self.download_media)
            with self.db() as db:
                db.execute("UPDATE events SET payload=? WHERE id=?", (json.dumps(payload), row["id"]))
                latest = db.execute("SELECT latest FROM activity WHERE chat=?", (payload["chat_jid"],)).fetchone()
                if latest and latest["latest"] and json.loads(latest["latest"])["message_id"] == payload["message_id"]:
                    db.execute("UPDATE activity SET latest=? WHERE chat=?", (json.dumps(payload), payload["chat_jid"]))
                db.execute(
                    "UPDATE transcript SET content=? WHERE id=?",
                    (payload["text"][:2000], payload.get("media_id", row["id"])),
                )

    async def step(self, now=None):
        now = time.time() if now is None else now
        # Delay only the relevant chat. Other chats stay eligible.
        with self.db() as db:
            for row in db.execute("SELECT id,payload,state FROM events WHERE state IN ('pending','human_paused')").fetchall():
                payload = json.loads(row["payload"])
                ctx = self.context(payload["chat_jid"], now)
                state = "human_paused" if ctx["human_until"] > now else "pending"
                payload["attendance_context"] = ctx
                db.execute("UPDATE events SET state=?,payload=? WHERE id=?", (state, json.dumps(payload), row["id"]))
        await super().step(now)

    async def action(self, value, *, external=False):
        if not isinstance(value, dict) or set(value) - {
            "chat_jid", "event_id", "action_id", "operation", "body", "source_chat",
        }:
            raise ValueError("invalid action request")
        chat = value.get("chat_jid")
        op = value.get("operation")
        body = value.get("body", {})
        if not isinstance(chat, str) or not isinstance(op, str) or not isinstance(body, dict):
            raise ValueError("invalid action request")
        body = dict(body)
        config = settings(self.config_path)
        requested_chat = chat
        chat = config.get("chat_aliases", {}).get(chat, chat)
        if not re.fullmatch(r"[0-9]+@(s\.whatsapp\.net|lid)", chat):
            raise ValueError("private chat required")
        if not config["dispatch_enabled"] or not config["policy_approved"] or (
            external and not config["context_isolation_verified"]
        ):
            raise ActionForbidden("attendance disabled")
        is_manager = chat in {
            config.get("manager_jid", ""),
            config.get("chat_aliases", {}).get(config.get("manager_jid", ""), config.get("manager_jid", "")),
        }
        if is_manager and not config.get("allow_manager", False):
            raise ActionForbidden("manager disabled in test")
        if not is_manager and (
            chat in config.get("excluded_chats", [])
            or (not config["allow_all_private"] and chat not in config["allowed_chats"])
        ):
            raise ActionForbidden("chat not allowed")
        if op == "status":
            with self.db() as db:
                row = db.execute("SELECT latest FROM activity WHERE chat=?", (chat,)).fetchone()
            return {
                "status": "authenticated_local_receiver",
                "test_mode": not config["allow_all_private"],
                "chat_jid": chat,
                "latest_incoming": json.loads(row["latest"]) if row and row["latest"] else None,
                **self.context(chat, time.time()),
            }
        event_id = value.get("event_id")
        if not isinstance(event_id, str) or not event_id:
            raise ValueError("event_id required")
        source_chat = value.get("source_chat", chat)
        if not isinstance(source_chat, str) or not re.fullmatch(r"[0-9]+@(s\.whatsapp\.net|lid)", source_chat):
            raise ValueError("invalid source chat")
        source_chat = config.get("chat_aliases", {}).get(source_chat, source_chat)
        if source_chat != chat and not is_manager:
            raise ActionForbidden("source chat does not match destination")
        if source_chat in config.get("excluded_chats", []) or (
            source_chat != chat and not config["allow_all_private"] and source_chat not in config["allowed_chats"]
        ):
            raise ActionForbidden("source chat not allowed")
        action_key = value.get("action_id")
        if not isinstance(action_key, str) or not 1 <= len(action_key) <= 128:
            raise ValueError("action_id required")
        allowed = {
            "text": "/chat/send/text",
            "carousel": "/chat/send/carousel",
            "read": "/chat/markread",
            "presence": "/chat/presence",
            "react": "/chat/react",
            "buttons": "/chat/send/buttons",
        }
        if op not in allowed:
            raise ValueError("operation not allowed")
        if is_manager and op != "text":
            raise ActionForbidden("manager accepts handoff text only")
        if op == "read":
            if set(body) - {"Id", "ChatPhone", "SenderPhone", "Chat"} or body.get("Id", [event_id]) != [event_id]:
                raise ValueError("invalid read body")
            for field in ("Chat", "ChatPhone", "SenderPhone"):
                if body.get(field, chat) not in (requested_chat, chat):
                    raise ValueError("invalid read destination")
            body = {"Id": [event_id], "ChatPhone": chat, "SenderPhone": chat}
        if op == "presence" and (set(body) != {"State"} or body["State"] not in ("composing", "paused")):
            raise ValueError("invalid presence")
        if op in {"text", "buttons", "carousel", "react"}:
            validation_body = dict(body)
            if op == "react" and "Id" in validation_body:
                if validation_body["Id"] != event_id:
                    raise ValueError("forbidden destination or identifier in action body")
                validation_body.pop("Id")
            validate_actions(
                {"actions": [{"operation": op, "body": validation_body}]},
                allowed_url_hosts=config.get("allowed_url_hosts", []),
            )
        if op == "text" and extract_text_urls(body["Body"]):
            if config.get("require_link_preview", False):
                body["LinkPreview"] = True
        if external:
            # The upstream fetcher owns DNS and redirect handling. HTTP callers cannot request fetches.
            if op == "text":
                if body.get("LinkPreview") is True:
                    raise ActionForbidden("remote preview unavailable over HTTP")
                body["LinkPreview"] = False
            images = [body.get("Image")] if op == "buttons" else [
                card["Image"] for card in body.get("Cards", [])
            ]
            if any(image is not None and not image.startswith("data:") for image in images):
                raise ActionForbidden("remote media unavailable over HTTP")
        async with self.send_locks.setdefault(chat, asyncio.Lock()):
            with self.db() as db:
                latest = db.execute("SELECT latest FROM activity WHERE chat=?", (source_chat,)).fetchone()
                if not latest or not latest["latest"] or json.loads(latest["latest"])["message_id"] != event_id:
                    return {"status": "stale_event"}
                if not db.execute(
                    """SELECT 1 FROM events WHERE state IN ('submitted','running')
                       AND json_extract(payload, '$.chat_jid') = ?
                       AND json_extract(payload, '$.message_id') = ? LIMIT 1""",
                    (source_chat, event_id),
                ).fetchone():
                    return {"status": "inactive_event"}
            ctx = self.context(source_chat, time.time())
            if ctx["human_until"] > time.time():
                return {"status": "human_paused", "until": ctx["human_until"]}
            if config.get("online_hours_guard_enabled", True) and (
                op in {"carousel", "buttons"} or (op == "text" and bool(extract_text_urls(body.get("Body", ""))))
            ):
                from datetime import datetime
                from zoneinfo import ZoneInfo

                local = datetime.now(ZoneInfo("America/Sao_Paulo"))
                if local.weekday() > 4 or not 600 <= local.hour * 60 + local.minute < 900:
                    return {"status": "outside_online_hours"}
            if op in {"text", "carousel", "buttons", "react"}:
                ident = "AVBOT" + hashlib.sha256(json.dumps([event_id, chat, action_key]).encode()).hexdigest()[:24].upper()
                if op == "react":
                    body["Id"] = event_id
                else:
                    body["Id"] = ident
                with self.db() as db:
                    digest = hashlib.sha256(json.dumps([op, body], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                    known = db.execute("SELECT digest FROM action_payload WHERE id=?", (ident,)).fetchone()
                    if known and known["digest"] != digest:
                        raise ValueError("action_id reused with different content")
                    prior = db.execute("SELECT state FROM outgoing WHERE id=?", (ident,)).fetchone()
                    if prior:
                        return {
                            "status": prior["state"] if prior["state"] == "accepted" else "uncertain",
                            "message_id": ident,
                        }
                    db.execute("INSERT INTO outgoing VALUES(?,?,?,?)", (ident, chat, "attempting", time.time()))
                    db.execute("INSERT OR IGNORE INTO event_outgoing VALUES(?,?)", (event_id, ident))
                    db.execute("INSERT INTO action_payload VALUES(?,?)", (ident, digest))
                    db.execute("INSERT INTO effects VALUES(?,?,?)", (ident, op, len(body.get("Cards", []))))
            else:
                ident = None
            control = None
            if op in {"read", "presence"}:
                control = hashlib.sha256(json.dumps([event_id, chat, op, body.get("State")]).encode()).hexdigest()
                with self.db() as db:
                    inserted = db.execute(
                        "INSERT OR IGNORE INTO action_controls VALUES(?, 'attempting')", (control,)
                    ).rowcount
                    if not inserted:
                        prior = db.execute("SELECT state FROM action_controls WHERE id=?", (control,)).fetchone()
                        return {"status": "accepted" if prior["state"] == "accepted" else "uncertain", "message_id": None}
            if op != "read":
                body["Phone"] = chat
            # Use an instance-scoped credential without admin privileges.
            try:
                result = await self.call_mcp(
                    {
                        "method": "POST",
                        "path_template": allowed[op],
                        "instance_id": config["instance_ids"][0],
                        "body": body,
                        "confirmed": True,
                    }
                )
            except Exception:
                if ident:
                    with self.db() as db:
                        db.execute("UPDATE outgoing SET state='uncertain' WHERE id=?", (ident,))
                return {"status": "uncertain", "message_id": ident}
            if control and not result.is_error:
                with self.db() as db:
                    db.execute("UPDATE action_controls SET state='accepted' WHERE id=?", (control,))
            if ident:
                with self.db() as db:
                    db.execute(
                        "UPDATE outgoing SET state=? WHERE id=?",
                        ("uncertain" if result.is_error else "accepted", ident),
                    )
                    if not result.is_error:
                        event_key = hashlib.sha256(
                            json.dumps([config["instance_ids"][0], chat, ident]).encode()
                        ).hexdigest()
                        db.execute(
                            "INSERT OR IGNORE INTO transcript VALUES(?,?,?,?,?)",
                            (event_key, chat, "bot_accepted", str(body.get("Body", ""))[:2000], time.time()),
                        )
            return {
                "status": "uncertain" if result.is_error else "accepted",
                "message_id": ident,
                }


def app_for(bridge):
    async def webhook(request):
        try:
            config = settings(bridge.config_path)
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > MAX_BODY:
                    return JSONResponse({"error": "too large"}, 413)
                raw.extend(chunk)
            signature = request.headers.get("x-hmac-signature", "").removeprefix("sha256=")
            key = private_text(Path(config["hmac_key_file"]))
            if len(key) < 32:
                return JSONResponse({"error": "configuration"}, 503)
            expected = hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature.encode("latin-1"), expected.encode("ascii")):
                return JSONResponse({"error": "signature"}, 401)
            async with bridge.lock:
                accepted = bridge.receive(raw, request.headers.get("content-type", "").split(";")[0], time.time())
            return JSONResponse({"status": "accepted" if accepted else "ignored"})
        except (ValueError, KeyError, TypeError, AttributeError):
            return JSONResponse({"error": "invalid event"}, 400)

    async def action(request):
        try:
            config = settings(bridge.config_path)
            key = private_text(Path(config["action_key_file"]))
            if len(key) < 32:
                raise ValueError("invalid action key")
        except (OSError, ValueError, KeyError, TypeError):
            return JSONResponse({"error": "configuration"}, 503)
        if not bearer_matches(request, key):
            return JSONResponse({"error": "authorization"}, 401)
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return JSONResponse({"error": "unsupported content type"}, 415)
        try:
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > MAX_ACTION_BODY:
                    return JSONResponse({"error": "too large"}, 413)
                raw.extend(chunk)
            value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=invalid_constant)
        except (ValueError, RecursionError, ClientDisconnect):
            return JSONResponse({"error": "invalid JSON"}, 400)
        try:
            return JSONResponse(await bridge.action(value, external=True))
        except ActionForbidden:
            return JSONResponse({"error": "action forbidden"}, 403)
        except ValueError:
            return JSONResponse({"error": "invalid action"}, 400)
        except Exception:
            return JSONResponse({"status": "uncertain"}, 502)

    async def media(request):
        config = settings(bridge.config_path)
        key = private_text(Path(config["action_key_file"]))
        if len(key) < 32 or not bearer_matches(request, key):
            return JSONResponse({"error": "unauthorized"}, 401)
        ident = request.path_params["ident"]
        if not re.fullmatch("[a-f0-9]{64}", ident):
            return JSONResponse({"error": "invalid media"}, 400)
        path = bridge.media_dir / (ident + ".jpg")
        if path.is_symlink() or not path.is_file() or time.time() - path.stat().st_mtime > 86400:
            return JSONResponse({"error": "media unavailable"}, 404)
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    async def health(request):
        return JSONResponse({"status": "ok"})

    async def worker(media=False):
        while True:
            try:
                if media:
                    if settings(bridge.config_path)["dispatch_enabled"]:
                        await bridge.prepare_media(time.time())
                else:
                    await bridge.step()
            except Exception as e:
                print("adapter step unavailable:", type(e).__name__, flush=True)
            await asyncio.sleep(1)

    @asynccontextmanager
    async def lifespan(app):
        config = settings(bridge.config_path)
        async with Client(config["mcp_url"], auth=private_text(Path(config["mcp_key_file"])), timeout=60) as client:
            await client.call_tool("get_usage_guide", {})
            bridge.mcp = client
            tasks = [asyncio.create_task(worker()), asyncio.create_task(worker(True))]
            try:
                yield
            finally:
                for task in tasks:
                    task.cancel()
                for task in tasks:
                    with suppress(asyncio.CancelledError):
                        await task
                bridge.mcp = None
                from .attendance_media import POOL

                await asyncio.to_thread(POOL.shutdown, wait=True, cancel_futures=True)

    app = Starlette(
        routes=[
            Route("/media/{ident}", media),
            Route("/webhook", webhook, methods=["POST"]),
            Route("/action", action, methods=["POST"]),
            Route("/healthz", health),
        ],
        lifespan=lifespan,
    )
    app.router.redirect_slashes = False
    return app


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--data", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    config = settings(Path(args.config))
    verify_dispatch_gate(config)
    from .backup import exclusive

    with exclusive(Path(args.data)):
        uvicorn.run(
            app_for(Attendance(Path(args.config), Path(args.data) / "bridge.sqlite")),
            host=config.get("bind_host", "127.0.0.1"),
            port=config["listen_port"],
            access_log=False,
        )


if __name__ == "__main__":
    main()
