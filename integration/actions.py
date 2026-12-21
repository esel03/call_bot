"""Versioned campaign action boundary; browser-test effects never touch live operations."""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from time import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from agrobot.commands import _contact, blocked
from agrobot.knowledge import KnowledgeStore
from agrobot.publication import PublicationStore, current_view
from agrobot.storage import connect
from agrobot.tools import authorize_tool, available_tools
from agrobot.refusals import RefusalStore
from .contracts import CallScope, CampaignSnapshot, DialogueEffect, ToolIntent, ToolReceipt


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
            db.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in db.execute("PRAGMA table_info(integrated_tool_receipts)")}
            recovery = {"reconcile_due": "REAL NOT NULL DEFAULT 0", "reconcile_lease_until": "REAL",
                        "reconcile_generation": "INTEGER NOT NULL DEFAULT 0", "reconcile_attempts": "INTEGER NOT NULL DEFAULT 0",
                        "reconcile_error": "TEXT"}
            for name, declaration in recovery.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE integrated_tool_receipts ADD COLUMN {name} {declaration}")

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
                # Scope-local retries may read the original receipt. A write key
                # used by another live attempt must never initiate another send.
                if db.execute("""SELECT 1 FROM integrated_tool_receipts WHERE owner_id=? AND operation_key=?
                    AND json_extract(intent,'$.mode')='write' LIMIT 1""", (scope["owner_id"], key)).fetchone():
                    return "conflict", None
                unresolved = db.execute("""SELECT 1 FROM integrated_tool_receipts WHERE owner_id=? AND campaign_id=?
                    AND json_extract(intent,'$.recipient_id')=? AND json_extract(intent,'$.tool_id')=?
                    AND json_extract(intent,'$.inputs')=json_extract(?,'$.inputs')
                    AND (receipt IS NULL OR json_extract(receipt,'$.outcome')='unknown') LIMIT 1""",
                    (scope["owner_id"], scope["campaign_id"], intent["recipient_id"], intent["tool_id"], encode(intent))).fetchone()
                if unresolved:
                    return "unresolved", None
            db.execute("""INSERT INTO integrated_tool_receipts(owner_id,campaign_id,attempt_id,operation_key,
                request_digest,intent,receipt,reconcile_due) VALUES(?,?,?,?,?,?,NULL,?)""",
                (*identity, fingerprint, encode(intent), time()+3.0))
            return "claimed", None

    def complete(self, scope, key, fingerprint, receipt, *, reconciled=False, late=False):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            identity = (scope["owner_id"], scope["campaign_id"], scope["attempt_id"], key)
            row = db.execute("SELECT receipt,request_digest FROM integrated_tool_receipts WHERE owner_id=? AND campaign_id=? AND attempt_id=? AND operation_key=?", identity).fetchone()
            if row is None or row[1] != fingerprint:
                return False
            if row[0] is not None:
                previous = json.loads(row[0])
                if not (reconciled or late) or previous["outcome"] != "unknown" or receipt["outcome"] != "succeeded":
                    return False
            db.execute("""UPDATE integrated_tool_receipts SET receipt=?, reconcile_due=?, reconcile_lease_until=NULL,
                reconcile_error=NULL WHERE owner_id=? AND campaign_id=? AND attempt_id=? AND operation_key=?""",
                (encode(receipt), time(), *identity))
            db.execute("INSERT INTO integrated_tool_receipt_history VALUES (?,?,?,?,?,?)", (receipt["receipt_id"], *identity, encode(receipt)))
            return True


    def saved(self, scope, key):
        identity = (scope["owner_id"], scope["campaign_id"], scope["attempt_id"], key)
        with closing(self.connect()) as db:
            row = db.execute("""SELECT receipt FROM integrated_tool_receipts WHERE owner_id=? AND campaign_id=?
                AND attempt_id=? AND operation_key=?""", identity).fetchone()
        return json.loads(row[0]) if row and row[0] else None

    def claim_recovery(self, owner, *, max_attempts=3, lease_seconds=10):
        """Claim a historical unresolved live write without reopening its call."""
        now = time()
        with closing(self.connect()) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""UPDATE integrated_tool_receipts SET reconcile_generation=reconcile_generation+1,
                reconcile_attempts=reconcile_attempts+1,reconcile_lease_until=? WHERE rowid=(
                SELECT rowid FROM integrated_tool_receipts WHERE owner_id=?
                AND json_extract(intent,'$.mode')='write' AND json_extract(intent,'$.recipient_id') IS NOT NULL
                AND (receipt IS NULL OR json_extract(receipt,'$.outcome')='unknown')
                AND reconcile_attempts<? AND reconcile_due<=?
                AND (reconcile_lease_until IS NULL OR reconcile_lease_until<=?)
                ORDER BY reconcile_due,rowid LIMIT 1) RETURNING *""",
                (now+lease_seconds, owner, max_attempts, now, now)).fetchone()
        return dict(row) if row else None

    def finish_recovery(self, job, *, proof=None, uncertain=None, error=None):
        identity = tuple(job[k] for k in ("owner_id","campaign_id","attempt_id","operation_key"))
        for candidate, outcome in ((proof, "succeeded"), (uncertain, "unknown")):
            if candidate is not None and ((candidate.scope.owner_id, candidate.scope.campaign_id,
                    candidate.scope.attempt_id, candidate.operation_key) != identity or candidate.scope.mode != "live"
                    or candidate.mode != "write" or candidate.outcome != outcome
                    or candidate.request_fingerprint != job["request_digest"]):
                return False
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT receipt,request_digest,reconcile_generation,reconcile_lease_until
                FROM integrated_tool_receipts WHERE owner_id=? AND campaign_id=? AND attempt_id=? AND operation_key=?""", identity).fetchone()
            if (row is None or row[1]!=job["request_digest"] or row[2]!=job["reconcile_generation"]
                    or row[3] is None or row[3]<=time()):
                return False
            saved = json.loads(row[0]) if row[0] else None
            if saved and saved["outcome"] != "unknown":
                return False
            receipt = proof.model_dump(mode="json") if proof else (uncertain.model_dump(mode="json") if uncertain and not saved else None)
            if receipt is not None:
                db.execute("UPDATE integrated_tool_receipts SET receipt=? WHERE owner_id=? AND campaign_id=? AND attempt_id=? AND operation_key=?",
                           (encode(receipt), *identity))
                db.execute("INSERT INTO integrated_tool_receipt_history VALUES (?,?,?,?,?,?)", (receipt["receipt_id"], *identity, encode(receipt)))
            db.execute("""UPDATE integrated_tool_receipts SET reconcile_lease_until=NULL,reconcile_due=?,reconcile_error=?
                WHERE owner_id=? AND campaign_id=? AND attempt_id=? AND operation_key=?""",
                (time()+min(60,5*2**job["reconcile_attempts"]), error, *identity))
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
        if (contact is None or contact["recipient_id"] != scope["recipient_id"] or blocked(contact)
                or contact["holder"] != scope["contact_id"] or contact["claim_version"] != scope["claim_version"]):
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
              AND json_extract(s.snapshot,'$.snapshot_id')=:snapshot_id
              AND a.status='answered' AND a.ended_at IS NULL""",
              dict(scope, admission_version=scope.get("admission_version") or scope["reservation_version"])).fetchone()
        return candidate is not None

    def _historical_current(self, db):
        # Status-only recovery must still resolve the actual original attempt,
        # including its snapshot and reservation, even after release or DNC.
        scope = self.scope
        return db.execute("""SELECT 1 FROM attempts a JOIN attempt_runs r ON r.id=a.run
            JOIN campaign_contacts c ON c.contact_id=a.contact_id AND c.campaign_id=r.campaign_id
            JOIN recipients n ON n.recipient_id=c.recipient_id AND n.owner_id=r.owner_id
            JOIN reservations s ON s.run=a.run AND s.job_id=a.job_id
            JOIN attempt_calls k ON k.run=a.run AND k.attempt_id=a.attempt_id
            WHERE r.owner_id=:owner_id AND r.campaign_id=:campaign_id AND r.run_id=:run_id
              AND a.attempt_id=:attempt_id AND a.contact_id=:contact_id AND a.line_id=:line_id
              AND a.job_id=:job_id AND c.recipient_id=:recipient_id AND k.call_id=:call_id
              AND s.reservation_id=:reservation_id AND s.admission_version=:admission_version
              AND s.claim_version=:claim_version AND json_extract(s.snapshot,'$.snapshot_id')=:snapshot_id
              AND json_extract(s.snapshot,'$.plan_version')=:plan_version""",
              dict(scope, admission_version=scope.get("admission_version") or scope["reservation_version"])).fetchone() is not None

    def _tool(self, intent, *, historical=False):
        view = self.snapshot
        tools = available_tools(view["profile"]["skills"], view["blocks"]["actions"]["tools"])
        tool = next((t for t in tools if t["id"] == intent.tool_id and t["mode"] == intent.mode), None)
        if tool is None:
            raise ValueError("tool unavailable in snapshot")
        if not self.test_mode:
            with closing(connect(self.knowledge_db)) as db:
                if not (self._historical_current(db) if historical else self._live_current(db)):
                    raise ValueError("call authorization expired")
                published = PublicationStore(db).snapshot(self.scope["owner_id"], self.scope["snapshot_id"])
                if (published.get("campaign_id") != self.scope["campaign_id"] or published.get("manager_id") != self.scope["manager_id"]
                        or tool not in available_tools(published["profile"]["skills"], published["blocks"]["actions"]["tools"])):
                    raise ValueError("tool not in reserved publication")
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
            scope = dict(manager_id=mid, manager_version=versions.get(mid, 0), campaign_id=cid,
                         campaign_version=versions.get(cid, 0), commercial=False)
            rows = [dict(row, matched_query=query) for row in store.search(query, **scope)]
            if not rows:
                # The LLM supplies the search phrase. Try its longest terms if
                # the whole phrase is absent, retaining verifiable matches.
                terms = sorted(set(re.findall(r'\w{4,}', query.casefold())), key=lambda term: (-len(term), term))[:3]
                matched = {}
                for term in terms:
                    for row in store.search(term, **scope):
                        key = (row['scope'], row['owner_id'], row['version'], row['document_id'], row['locator'])
                        if key in matched:
                            matched[key][1] += 1
                        else:
                            matched[key] = [dict(row, matched_query=term), 1]
                rows = [row for row, _ in sorted(matched.values(), key=lambda entry: -entry[1])]
        # Preserve source identity and a verbatim excerpt. Only noncommercial
        # knowledge is exposed here; commercial data requires declared lookup.
        keys = ("scope", "owner_id", "version", "document_id", "locator", "commercial")
        return {"rows": [{**{k: row[k] for k in keys}, "fragment": row["fragment"][:800],
                          "matched_query": row["matched_query"]}
                         for row in rows[:3]], "query": query}

    @staticmethod
    def _secret(tool):
        return os.environ.get("CALL_BOT_SECRET_" + tool["secret_ref"].upper().replace("-", "_"))

    @staticmethod
    def _contains_secret(value, secret):
        if isinstance(value, str):
            return bool(secret and secret in value)
        if isinstance(value, dict):
            return any(CampaignActions._contains_secret(k, secret) or CampaignActions._contains_secret(v, secret)
                       for k, v in value.items())
        if isinstance(value, list):
            return any(CampaignActions._contains_secret(v, secret) for v in value)
        return False

    async def _request(self, tool, request, intent, *, historical=False):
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
        secret = self._secret(tool)
        if not secret:
            return "forbidden", None, None, "tool credential unavailable"
        if historical and intent.mode != "read":
            return "forbidden", None, None, "historical writes are prohibited"
        if self._contains_secret(request, secret):
            return "forbidden", None, None, "credential must not be a request argument"
        headers = dict(request.get("headers", {}), Authorization="Bearer " + secret)
        kwargs = {"params" if request["method"] in ("GET", "HEAD") else "json": request["params"]}
        async def authorize_before_send(_request):
            try:
                current, authorized = self._tool(intent, historical=historical)
            except (ValueError, KeyError) as error:
                raise PermissionError("tool authorization changed") from error
            if current != tool or authorized != request or self._secret(tool) != secret:
                raise PermissionError("tool authorization changed")
        async with httpx.AsyncClient(timeout=3, follow_redirects=False, trust_env=False, transport=self.transport,
                event_hooks={"request": [authorize_before_send]}) as client:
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
        if self._contains_secret(selected, secret):
            return "unknown", None, None, "provider returned forbidden data"
        return "succeeded", selected, external_id, None

    async def _verify(self, tool, intent, key, fingerprint, *, historical=False):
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
            permitted, request = self._tool(status_intent, historical=historical)
            async with asyncio.timeout(min(intent.deadline_ms, 3000) / 1000):
                outcome, data, external_id, _ = await self._request(permitted, request, status_intent, historical=historical)
            expected = sha256(encode(intent.inputs).encode()).hexdigest()
            if (outcome != "succeeded" or not isinstance(data, dict) or not isinstance(external_id,str) or not external_id.strip() or
                    data.get("input_fingerprint") != expected or not isinstance(data.get("resource"),str) or not data["resource"].strip()
                    or ("idempotency_key" in data and data["idempotency_key"] != key)):
                return None
            proof = self._receipt(intent, "succeeded", external_id=external_id,
                                  result={"verification": data, "status_tool_call_id":status_intent.tool_call_id},
                                  fingerprint=fingerprint)
            return proof
        except (ValueError, KeyError, TypeError, StopIteration, TimeoutError, httpx.HTTPError, PermissionError):
            pass
        return None

    async def _reconcile(self, tool, intent, key, fingerprint):
        proof = await self._verify(tool,intent,key,fingerprint)
        if proof and self.journal.complete(self.scope,key,fingerprint,proof.model_dump(mode="json"),reconciled=True):
            return proof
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
        if not self.test_mode and tool["kind"] != "knowledge" and self._contains_secret(intent.inputs, self._secret(tool)):
            return self._receipt(intent, "forbidden", reason="credential must not be an input")
        journal_intent = dict(identity, scope=self.scope, tool_call_id=intent.tool_call_id, turn_id=intent.turn_id)
        status, saved = self.journal.claim(self.scope, key, fingerprint, journal_intent)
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
        outcome = None
        try:
            async with asyncio.timeout(min(intent.deadline_ms, 3000) / 1000):
                outcome, result, external_id, reason = await self._request(tool, request, intent)
                if (intent.mode == "write" and outcome == "conflict" and tool.get("conflict_policy") == "reconfirm"
                        and not (result and result.get("options"))):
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
        except asyncio.CancelledError:
            if intent.mode == "write":
                receipt=self._receipt(intent,"conflict" if outcome=="conflict" else "unknown",reason="cancelled delivery",fingerprint=fingerprint)
                self.journal.complete(self.scope,key,fingerprint,receipt.model_dump(mode="json"))
            raise
        except (TimeoutError, httpx.TimeoutException):
            outcome, result, external_id, reason = ("conflict" if outcome=="conflict" else "unknown" if intent.mode == "write" else "timeout"), None, None, "deadline"
        except PermissionError:
            outcome, result, external_id, reason = ("conflict" if outcome=="conflict" else "forbidden"), None, None, "tool authorization revoked"
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            outcome, result, external_id, reason = ("conflict" if outcome=="conflict" else "unknown" if intent.mode == "write" else "rejected"), None, None, "provider error"
        receipt = self._receipt(intent, outcome, result=result, external_id=external_id, reason=reason, fingerprint=fingerprint)
        if not self.journal.complete(self.scope, key, fingerprint, receipt.model_dump(mode="json"),late=intent.mode=="write"):
            saved=self.journal.saved(self.scope,key)
            if saved is not None:
                return ToolReceipt.model_validate(saved).model_copy(update={"tool_call_id":intent.tool_call_id})
        return receipt


async def recover_unknown_writes(knowledge_db, journal_db, owner_id, allowed_hosts=(), *, limit=4, transport=None):
    """Recover uncertain historical writes via authorized status-only reads.

    This is safe to invoke after restart, at hangup, or periodically. The original
    sealed attempt and idempotency key remain unchanged. A lost, old intent with
    no recoverable identity is retained for manager review, never resent.
    """
    journal=ActionJournal(journal_db)
    totals={"claimed":0,"reconciled":0,"unresolved":0,"stale":0}
    for _ in range(limit):
        job=journal.claim_recovery(owner_id)
        if job is None:
            break
        totals["claimed"]+=1
        proof=uncertain=None
        intent=None
        error="reconciliation_unproven"
        try:
            stored=json.loads(job["intent"])
            previous=json.loads(job["receipt"]) if job["receipt"] else None
            raw_scope=stored.get("scope") or (previous or {}).get("scope")
            if not raw_scope:
                raise ValueError("legacy context missing")
            scope=CallScope.model_validate(raw_scope)
            if (scope.mode!="live" or (scope.owner_id,scope.campaign_id,scope.attempt_id)!=(
                    job["owner_id"],job["campaign_id"],job["attempt_id"])
                    or scope.owner_id!=owner_id or scope.recipient_id!=stored.get("recipient_id")
                    or scope.snapshot_id!=stored.get("snapshot_id")):
                raise PermissionError("foreign recovery scope")
            identity={k:stored.get(k) for k in ("tool_id","mode","inputs","consent_ref","snapshot_id","recipient_id")}
            if sha256(encode(identity).encode()).hexdigest()!=job["request_digest"]:
                raise ValueError("recovery fingerprint mismatch")
            intent=ToolIntent(tool_call_id=stored.get("tool_call_id") or previous["tool_call_id"], scope=scope,
                turn_id=stored.get("turn_id") or "historical_recovery",tool_id=stored["tool_id"],mode="write",
                inputs=stored["inputs"],consent_ref=stored.get("consent_ref"),idempotency_key=job["operation_key"])
            uncertain=ToolReceipt(receipt_id=uuid4().hex,tool_call_id=intent.tool_call_id,scope=scope,mode="write",
                outcome="unknown",operation_key=intent.idempotency_key,request_fingerprint=job["request_digest"],
                reason="previous write requires reconciliation")
            with closing(connect(knowledge_db)) as db:
                view=PublicationStore(db).snapshot(scope.owner_id,scope.snapshot_id)
            snapshot=CampaignSnapshot.from_view(view,scope)
            port=CampaignActions(knowledge_db,journal_db,snapshot,scope,allowed_hosts=allowed_hosts,transport=transport)
            # Authorize original declaration and the status route against current
            # publication, without requiring the old contact claim to remain held.
            # Only status intent is passed into HTTP transport.
            tool,_=port._tool(intent,historical=True)
            if tool.get("verification"):
                proof=await port._verify(tool,intent,intent.idempotency_key,job["request_digest"],historical=True)
                if proof:
                    error=None
            else:
                error="status_route_unavailable"
        except asyncio.CancelledError:
            # The lease expires and a future worker may query status again.
            raise
        except (ValueError,KeyError,TypeError,AttributeError,sqlite3.Error,PermissionError):
            error="recovery_scope_or_rights_unavailable" if intent else "recovery_context_unavailable"
        applied=journal.finish_recovery(job,proof=proof,uncertain=uncertain,error=error)
        totals["reconciled" if applied and proof else "unresolved" if applied else "stale"]+=1
    return totals


async def run_action_recovery(knowledge_db, journal_db, owner_id, allowed_hosts, stop, *, poll_seconds=5):
    if poll_seconds < .25:
        raise ValueError("recovery polling interval too short")
    while not stop.is_set():
        try:
            await recover_unknown_writes(knowledge_db,journal_db,owner_id,allowed_hosts)
        except sqlite3.Error:
            # A temporary writer lock must not stop future recovery attempts.
            pass
        try:
            await asyncio.wait_for(stop.wait(),timeout=poll_seconds)
        except TimeoutError:
            pass


def _display_safe(value):
    """Return only bounded, non-secret result data to manager-facing views."""
    from agrobot.evidence import _permitted_json
    try:
        _permitted_json(value)
        body=encode(value)
        if len(body.encode())>16*1024:
            return False
        return not any(CampaignActions._contains_secret(value, credential)
                       for name,credential in os.environ.items() if name.startswith('CALL_BOT_SECRET_') and credential)
    except (ValueError,TypeError,OverflowError,RecursionError):
        return False


def action_receipt_history(db, actor, attempt_id):
    """Read the current action journal in the existing authorized log snapshot.

    This is not a modification of the immutable `attempt_finished` packet,
    historical business decision, or export. Pending recovery and later proof
    retain their separate identities, including the original unknown receipt.
    """
    from agrobot.evidence import _attempt
    _attempt(db,actor,attempt_id)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='integrated_tool_receipts'").fetchone():
        return []
    rows=db.execute('''SELECT * FROM integrated_tool_receipts WHERE owner_id=? AND campaign_id=? AND attempt_id=?
        ORDER BY rowid''',(actor['owner_id'],actor['campaign_id'],attempt_id)).fetchall()
    result=[]
    for record in rows:
        row=dict(record)
        try:
            metadata=json.loads(row['intent']); latest=json.loads(row['receipt']) if row['receipt'] else None
        except (ValueError,TypeError):
            continue
        if (not isinstance(metadata,dict) or metadata.get('mode') not in ('read','write')
                or latest is not None and not isinstance(latest,dict)):
            continue
        tool=metadata.get('tool_id')
        if not isinstance(tool,str) or not _display_safe(tool):
            continue
        identity=(row['owner_id'],row['campaign_id'],row['attempt_id'],row['operation_key'])
        history=db.execute('''SELECT receipt_id,receipt FROM integrated_tool_receipt_history
            WHERE owner_id=? AND campaign_id=? AND attempt_id=? AND operation_key=? ORDER BY rowid''',identity).fetchall()
        entries=[(item[0],item[1]) for item in history]
        if latest and not any(rid==latest.get('receipt_id') for rid,_ in entries):
            entries.append((latest.get('receipt_id'),row['receipt']))
        common=dict(tool_id=tool,mode=metadata.get('mode'),journal='integrated_action',
                    operation_key_sha256=sha256(row['operation_key'].encode()).hexdigest())
        for receipt_id,raw in entries:
            try:
                receipt=ToolReceipt.model_validate_json(raw)
            except (ValueError,TypeError):
                continue
            if (receipt.receipt_id!=receipt_id or receipt.scope.mode!='live'
                    or (receipt.scope.owner_id,receipt.scope.campaign_id,receipt.scope.attempt_id)!=identity[:3]
                    or receipt.mode!=metadata.get('mode')
                    or receipt.mode=='write' and receipt.operation_key!=identity[3]
                    or receipt.request_fingerprint is not None and receipt.request_fingerprint!=row['request_digest']
                    or not _display_safe(receipt.receipt_id) or not _display_safe(receipt.tool_call_id)):
                continue
            current=latest is not None and latest.get('receipt_id')==receipt_id
            item=dict(common,receipt_id=receipt_id,tool_call_id=receipt.tool_call_id,status=receipt.outcome,
                      source_id=f'action-receipt:{attempt_id}:{receipt_id}',current=current)
            for key in ('reason','external_id','result'):
                value=getattr(receipt,key)
                if value is not None:
                    if _display_safe(value):item[key]=value
                    else:item[key+'_redacted']=True
            if current:
                item.update(reconcile_attempts=row.get('reconcile_attempts',0),
                            reconciliation_pending=receipt.outcome=='unknown')
                if row.get('reconcile_error') and _display_safe(row['reconcile_error']):
                    item['reconcile_error']=row['reconcile_error']
            result.append(item)
        if latest is None:
            item=dict(common,status='unknown',current=True,reconciliation_pending=True,
                      reconcile_attempts=row.get('reconcile_attempts',0))
            if row.get('reconcile_error') and _display_safe(row['reconcile_error']):item['reconcile_error']=row['reconcile_error']
            result.append(item)
    return result


def action_receipt_source(db,actor,attempt_id,source_id):
    # The receipt is visible only under its original owner/campaign/attempt;
    # neither raw operation keys nor receipts from another attempt are accepted.
    source=next((item for item in action_receipt_history(db,actor,attempt_id)
                 if item.get('source_id')==source_id),None)
    if source is None:
        raise PermissionError('Недоступная квитанция операции')
    return dict(kind='tool_receipt',source_id=source_id,attempt_id=attempt_id,tool=source)
