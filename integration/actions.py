"""Versioned campaign action boundary; browser-test effects never touch live operations."""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from agrobot.commands import _contact, blocked
from agrobot.knowledge import KnowledgeStore
from agrobot.publication import current_view
from agrobot.storage import connect
from agrobot.tools import authorize_tool, available_tools
from agrobot.refusals import RefusalStore
from .contracts import DialogueEffect, ToolIntent, ToolReceipt


def as_dict(value):
    return value.model_dump(mode="json") if hasattr(value, "model_dump") else dict(value)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def at_path(value, path):
    for key in path.split("."):
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value


class ActionJournal:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS integrated_tool_receipts (
                owner_id TEXT NOT NULL, campaign_id TEXT NOT NULL, attempt_id TEXT NOT NULL,
                operation_key TEXT NOT NULL, request_digest TEXT NOT NULL,
                intent TEXT NOT NULL, receipt TEXT, PRIMARY KEY(owner_id,campaign_id,attempt_id,operation_key))""")
            db.execute("""CREATE TABLE IF NOT EXISTS integrated_tool_receipt_history (
                receipt_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, campaign_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL, operation_key TEXT NOT NULL, receipt TEXT NOT NULL)""")

    def connect(self):
        return sqlite3.connect(self.path, timeout=5)

    def claim(self, scope, key, fingerprint, intent):
        identity = (scope["owner_id"], scope["campaign_id"], scope["attempt_id"], key)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prev = db.execute("SELECT request_digest,receipt FROM integrated_tool_receipts WHERE owner_id=? AND campaign_id=? AND attempt_id=? AND operation_key=?", identity).fetchone()
            if prev is not None:
                if prev[0] != fingerprint:
                    return "conflict", None
                return "duplicate", json.loads(prev[1]) if prev[1] else None
            if intent.get("mode") == "write" and intent.get("recipient_id") is not None:
                unresolved = db.execute("""SELECT 1 FROM integrated_tool_receipts WHERE owner_id=? AND campaign_id=?
                    AND json_extract(intent,'$.recipient_id')=? AND json_extract(intent,'$.tool_id')=?
                    AND json_extract(intent,'$.inputs')=json_extract(?,'$.inputs')
                    AND (receipt IS NULL OR json_extract(receipt,'$.outcome')='unknown') LIMIT 1""",
                    (scope["owner_id"], scope["campaign_id"], intent["recipient_id"], intent["tool_id"], encode(intent))).fetchone()
                if unresolved:
                    return "unresolved", None
            db.execute("INSERT INTO integrated_tool_receipts VALUES (?,?,?,?,?,?,NULL)", (*identity, fingerprint, encode(intent)))
            return "claimed", None

    def complete(self, scope, key, fingerprint, receipt, *, reconciled=False):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            identity = (scope["owner_id"], scope["campaign_id"], scope["attempt_id"], key)
            row = db.execute("SELECT receipt,request_digest FROM integrated_tool_receipts WHERE owner_id=? AND campaign_id=? AND attempt_id=? AND operation_key=?", identity).fetchone()
            if row is None or row[1] != fingerprint:
                return False
            if row[0] is not None:
                previous = json.loads(row[0])
                if not reconciled or previous["outcome"] != "unknown" or receipt["outcome"] != "succeeded":
                    return False
            db.execute("UPDATE integrated_tool_receipts SET receipt=? WHERE owner_id=? AND campaign_id=? AND attempt_id=? AND operation_key=?", (encode(receipt), *identity))
            db.execute("INSERT INTO integrated_tool_receipt_history VALUES (?,?,?,?,?,?)", (receipt["receipt_id"], *identity, encode(receipt)))
            return True


class CampaignActions:
    def __init__(self, knowledge_db, journal_db, snapshot, scope, *, mock_responses=None, allowed_hosts=(), transport=None):
        self.knowledge_db = Path(knowledge_db)
        self.scope = as_dict(scope)
        self.snapshot = as_dict(snapshot)
        self.test_mode = self.scope["mode"] == "browser_test"
        if self.test_mode and Path(journal_db).resolve() == self.knowledge_db.resolve():
            raise ValueError("browser test must use isolated action journal")
        self.journal = ActionJournal(journal_db)
        self.mock_responses = mock_responses or {}
        self.allowed_hosts = frozenset(allowed_hosts)
        self.transport = transport

    def _live_current(self, db):
        scope = self.scope
        contact = _contact(db, scope, scope["contact_id"])
        if contact is None or contact["recipient_id"] != scope["recipient_id"] or blocked(contact):
            return False
        candidate = db.execute("""SELECT 1 FROM attempts a JOIN attempt_runs r ON r.id=a.run
            JOIN attempt_jobs j ON j.run=a.run AND j.job_id=a.job_id
            JOIN reservations s ON s.run=j.run AND s.job_id=j.job_id
            JOIN attempt_calls k ON k.run=a.run AND k.attempt_id=a.attempt_id
            WHERE r.owner_id=:owner_id AND r.campaign_id=:campaign_id AND r.run_id=:run_id
              AND a.attempt_id=:attempt_id AND a.contact_id=:contact_id AND a.line_id=:line_id
              AND j.job_id=:job_id AND j.plan_version=:plan_version AND k.call_id=:call_id
              AND s.reservation_id=:reservation_id AND s.admission_version=:admission_version
              AND s.claim_version=:claim_version AND s.released_at IS NULL
              AND a.status='answered' AND a.ended_at IS NULL""", scope).fetchone()
        return candidate is not None

    def _tool(self, intent):
        view = self.snapshot
        tools = available_tools(view["profile"]["skills"], view["blocks"]["actions"]["tools"])
        tool = next((t for t in tools if t["id"] == intent.tool_id and t["mode"] == intent.mode), None)
        if tool is None:
            raise ValueError("tool unavailable in snapshot")
        if not self.test_mode:
            with closing(connect(self.knowledge_db)) as db:
                if not self._live_current(db):
                    raise ValueError("call authorization expired")
                current = current_view(db, self.scope["owner_id"], self.scope["campaign_id"])
                if tool not in available_tools(current["profile"]["skills"], current["blocks"]["actions"]["tools"]):
                    raise ValueError("tool revoked")
        request = authorize_tool(tool, view["profile"]["skills"], view["blocks"]["actions"]["tools"], intent.inputs,
                                 consent=bool(intent.consent_ref), idempotency_key=intent.idempotency_key)
        return tool, request

    def _receipt(self, intent, outcome, *, result=None, external_id=None, reason=None, fingerprint=None):
        receipt_id = uuid4().hex
        return ToolReceipt(receipt_id=receipt_id, tool_call_id=intent.tool_call_id,
                           scope=intent.scope, mode=intent.mode, outcome=outcome,
                           result=result, external_id=external_id,
                           result_ref=receipt_id if result is not None else None,
                           source_refs=[receipt_id] if result is not None else [],
                           operation_key=intent.idempotency_key, request_fingerprint=fingerprint,
                           reason=reason)

    def _knowledge(self, tool, intent):
        snapshot = self.snapshot
        mid, cid = snapshot["manager_id"], snapshot["campaign_id"]
        versions = snapshot.get("kb_versions", {})
        query = next((str(value) for value in intent.inputs.values() if value is not None), "")
        if not query:
            return {"rows": []}
        with closing(KnowledgeStore(self.knowledge_db)) as kb:
            rows = kb.search(query, manager_id=mid, manager_version=versions[mid], campaign_id=cid,
                             campaign_version=versions[cid], commercial=True, source_id=tool["lookup"]["source_id"])
        # Validate all declared matching columns where CSV provides named fields.
        keys = tool["lookup"]["match"]
        rows = [r for r in rows if isinstance(r.get("csv_fields"), dict) and all(
            str(r["csv_fields"].get(column, "")).casefold() == str(intent.inputs[name]).casefold()
            for name, column in keys.items())]
        return {"rows": rows[:12], "source_id": tool["lookup"]["source_id"]}

    def _general_knowledge(self, query):
        if not isinstance(query, str) or not query.strip() or len(query) > 300:
            raise ValueError("knowledge query must be a short literal phrase")
        if not self.test_mode:
            with closing(connect(self.knowledge_db)) as db:
                if not self._live_current(db):
                    raise ValueError("call authorization expired")
        snapshot = self.snapshot
        mid, cid = snapshot["manager_id"], snapshot["campaign_id"]
        versions = snapshot["kb_versions"]
        with closing(KnowledgeStore(self.knowledge_db)) as store:
            rows = store.search(query, manager_id=mid, manager_version=versions.get(mid, 0), campaign_id=cid,
                                campaign_version=versions.get(cid, 0), commercial=False)
        # Preserve source identity and a verbatim excerpt. Only noncommercial
        # knowledge is exposed here; commercial data requires declared lookup.
        keys = ("scope", "owner_id", "version", "document_id", "locator", "commercial")
        return {"rows": [{**{k: row[k] for k in keys}, "fragment": row["fragment"][:800]}
                         for row in rows[:3]], "query": query}

    async def _request(self, tool, request, intent):
        if tool["kind"] == "knowledge":
            return "succeeded", await asyncio.to_thread(self._knowledge, tool, intent), None, None
        if self.test_mode:
            mock = self.mock_responses.get(tool["id"])
            if not isinstance(mock, dict):
                if intent.mode == "read":
                    return "rejected", None, None, "no browser-test response configured"
                return "succeeded", {"test_only": True, "inputs": intent.inputs}, "test-" + uuid4().hex, None
            delay = mock.get("delay_ms", 0)
            if type(delay) is not int or not 0 <= delay <= 10000:
                raise ValueError("invalid browser-test fixture delay")
            if delay:
                await asyncio.sleep(delay / 1000)
            outcome = mock.get("outcome", "succeeded")
            external_id = mock.get("external_id")
            if intent.mode == "write" and outcome == "succeeded" and external_id is None:
                external_id = "test-" + uuid4().hex
            return outcome, dict(mock.get("result") or {}, test_only=True), external_id, mock.get("reason")
        hostname = urlsplit(request["url"]).hostname
        if hostname not in self.allowed_hosts:
            return "forbidden", None, None, "destination is not permitted"
        secret = os.environ.get("CALL_BOT_SECRET_" + tool["secret_ref"].upper().replace("-", "_"))
        if not secret:
            return "forbidden", None, None, "tool credential unavailable"
        headers = dict(request.get("headers", {}), Authorization="Bearer " + secret)
        kwargs = {"params" if request["method"] in ("GET", "HEAD") else "json": request["params"]}
        async with httpx.AsyncClient(timeout=3, follow_redirects=False, transport=self.transport) as client:
            async with client.stream(request["method"], request["url"], headers=headers, **kwargs) as response:
                if response.status_code == 409:
                    return "conflict", None, None, "external conflict; reconcile before new intent"
                if response.status_code >= 500:
                    return ("unknown" if intent.mode == "write" else "rejected"), None, None, "provider error"
                if not response.is_success:
                    return "rejected", None, None, "invalid provider response"
                raw = bytearray()
                async for part in response.aiter_bytes(chunk_size=8192):
                    if len(raw) + len(part) > 1024 * 1024:
                        return ("unknown" if intent.mode == "write" else "rejected"), None, None, "response too large"
                    raw.extend(part)
                payload = json.loads(raw)
        selected = {name: at_path(payload, path) for name, path in tool["result_paths"].items()}
        if str(selected.get("status")) != tool["success_status"]:
            return ("unknown" if intent.mode == "write" else "rejected"), None, None, "unconfirmed status"
        external_id = selected.get("external_id")
        if intent.mode == "write" and (not isinstance(external_id, str) or not external_id.strip()):
            return "unknown", None, None, "missing external id"
        if secret in encode(selected):
            return "unknown", None, None, "provider returned forbidden data"
        return "succeeded", selected, external_id, None

    async def _reconcile(self, tool, intent, key, fingerprint):
        # A duplicate uncertain write may only query the provider about the
        # original idempotency key. Never send the write again on uncertainty.
        policy = tool.get("verification")
        if not policy:
            return None
        try:
            status_tool = next(t for t in self.snapshot["blocks"]["actions"]["tools"] if t.get("id") == policy["status_tool_id"])
            values = {**intent.inputs, policy["key_input"]: key}
            status_intent = ToolIntent(tool_call_id=uuid4().hex, scope=intent.scope, turn_id=intent.turn_id,
                tool_id=status_tool["id"], mode="read", inputs={k: values[k] for k in status_tool["inputs"]})
            permitted, request = self._tool(status_intent)
            async with asyncio.timeout(3):
                outcome, data, external_id, _ = await self._request(permitted, request, status_intent)
            expected = sha256(encode(intent.inputs).encode()).hexdigest()
            if (outcome != "succeeded" or not isinstance(data, dict) or not external_id or
                    data.get("input_fingerprint") != expected or not data.get("resource")):
                return None
            proof = self._receipt(intent, "succeeded", external_id=external_id,
                                  result={"verification": data, "status_tool_call_id":status_intent.tool_call_id},
                                  fingerprint=fingerprint)
            if self.journal.complete(self.scope, key, fingerprint, proof.model_dump(mode="json"), reconciled=True):
                return proof
        except (ValueError, KeyError, TypeError, StopIteration, TimeoutError, httpx.HTTPError):
            pass
        return None

    def _refuse(self, effect):
        if self.test_mode:
            return None
        scope = self.scope
        actor = {k: scope[k] for k in ("owner_id", "campaign_id", "run_id")}
        event = dict(scope=actor, contact_id=scope["contact_id"], attempt_id=scope["attempt_id"],
                     line_id=scope["line_id"], event_id=effect.effect_id, reason=effect.refusal_reason,
                     quote=effect.text or "Отказ подтверждён в диалоге", occurred_at=datetime.now(timezone.utc).isoformat())
        with closing(RefusalStore(self.knowledge_db, lambda: datetime.now(timezone.utc))) as store:
            receipt = store.apply_refusal(actor, event)
        if receipt.get("outcome") != "applied":
            raise RuntimeError("refusal requires reconciliation")
        return None

    async def execute(self, effect: DialogueEffect):
        if as_dict(effect.scope) != self.scope:
            raise ValueError("effect scope mismatch")
        if effect.kind == "refusal":
            return await asyncio.to_thread(self._refuse, effect)
        if effect.kind not in ("read", "write"):
            return None
        intent = effect.intent
        if intent is None or as_dict(intent.scope) != self.scope or intent.mode != effect.kind:
            raise ValueError("intent scope mismatch")
        if intent.tool_id == "published_knowledge_search":
            if intent.mode != "read" or set(intent.inputs) != {"query"}:
                return self._receipt(intent, "forbidden", reason="invalid knowledge request")
            try:
                async with asyncio.timeout(min(intent.deadline_ms, 3000) / 1000):
                    result = await asyncio.to_thread(self._general_knowledge, intent.inputs["query"])
                receipt = self._receipt(intent, "succeeded", result=result)
                identity = {"tool_id": intent.tool_id, "mode": "read", "inputs": intent.inputs,
                            "snapshot_id": self.scope["snapshot_id"]}
                fingerprint = sha256(encode(identity).encode()).hexdigest()
                status, saved = self.journal.claim(self.scope, intent.tool_call_id, fingerprint, identity)
                if status == "conflict":
                    return self._receipt(intent, "conflict", reason="knowledge request identity conflict")
                if status == "duplicate" and saved:
                    return ToolReceipt.model_validate(saved)
                self.journal.complete(self.scope, intent.tool_call_id, fingerprint, receipt.model_dump(mode="json"))
                return receipt
            except TimeoutError:
                return self._receipt(intent, "timeout", reason="knowledge deadline")
            except (ValueError, KeyError, TypeError):
                return self._receipt(intent, "forbidden", reason="knowledge snapshot unavailable")
        try:
            tool, request = self._tool(intent)
        except (ValueError, KeyError):
            return self._receipt(intent, "forbidden", reason="tool unavailable or invalid input")
        # The key refers to immutable destination, arguments and consent. A different
        # transport turn may retrieve a completed receipt but cannot repeat a write.
        identity = {"tool_id": intent.tool_id, "mode": intent.mode, "inputs": intent.inputs,
                    "consent_ref": intent.consent_ref, "snapshot_id": self.scope["snapshot_id"],
                    "recipient_id": self.scope.get("recipient_id")}
        fingerprint = sha256(encode(identity).encode()).hexdigest()
        key = intent.idempotency_key if intent.mode == "write" else intent.tool_call_id
        if not key or intent.mode == "write" and not intent.consent_ref:
            return self._receipt(intent, "forbidden", reason="consent or operation key absent")
        status, saved = self.journal.claim(self.scope, key, fingerprint, identity)
        if status == "conflict":
            return self._receipt(intent, "conflict", reason="operation key conflicts", fingerprint=fingerprint)
        if status == "unresolved":
            return self._receipt(intent, "unknown", reason="prior operation for this recipient requires reconciliation", fingerprint=fingerprint)
        if status == "duplicate":
            if intent.mode == "write" and (saved is None or saved["outcome"] == "unknown"):
                proof = await self._reconcile(tool, intent, key, fingerprint)
                if proof is not None:
                    return proof
            if saved is not None:
                return ToolReceipt.model_validate(saved).model_copy(update={"tool_call_id": intent.tool_call_id})
            return self._receipt(intent, "unknown", reason="previous action requires reconciliation", fingerprint=fingerprint)
        try:
            async with asyncio.timeout(min(intent.deadline_ms, 3000) / 1000):
                outcome, result, external_id, reason = await self._request(tool, request, intent)
                if intent.mode == "write" and outcome == "conflict" and not (result and result.get("options")):
                    policy = tool.get("verification", {})
                    route = policy.get("options_tool_id")
                    if route:
                        published = self.snapshot["blocks"]["actions"]["tools"]
                        options_tool = next((t for t in published if t.get("id") == route), None)
                        if options_tool:
                            values = {**intent.inputs, policy["key_input"]: intent.idempotency_key}
                            options_intent = ToolIntent(tool_call_id=uuid4().hex, scope=intent.scope,
                                turn_id=intent.turn_id, tool_id=route, mode="read",
                                inputs={k: values[k] for k in options_tool["inputs"]})
                            allowed_tool, options_request = self._tool(options_intent)
                            options_outcome, options, _, _ = await self._request(allowed_tool, options_request, options_intent)
                            if options_outcome == "succeeded" and options:
                                result = {"options": options.get("options"), "source": options_intent.tool_call_id}
            if intent.mode == "write" and outcome == "succeeded" and not external_id:
                outcome, reason = "unknown", "external id missing"
        except (TimeoutError, httpx.TimeoutException):
            outcome, result, external_id, reason = ("unknown" if intent.mode == "write" else "timeout"), None, None, "deadline"
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            outcome, result, external_id, reason = ("unknown" if intent.mode == "write" else "rejected"), None, None, "provider error"
        receipt = self._receipt(intent, outcome, result=result, external_id=external_id, reason=reason, fingerprint=fingerprint)
        self.journal.complete(self.scope, key, fingerprint, receipt.model_dump(mode="json"))
        return receipt
