"""Durable fenced control journal for the bounded M4D runtime candidate."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from flrh_harness.canonical import canonical_bytes, digest


class ControlJournalError(RuntimeError):
    pass


class ControlConflictError(ControlJournalError):
    pass


class ControlFenceError(ControlJournalError):
    pass


_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
_TERMINAL_STATES = {
    "SUCCEEDED",
    "FAILED_PERMANENT",
    "RETRY_EXHAUSTED",
    "BUDGET_EXHAUSTED",
    "TIMED_OUT",
    "CANCELED",
    "RULE_BUDGET_EXHAUSTED",
    "NO_PROGRESS",
    "EFFECT_OUTCOME_UNKNOWN",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS control_runs(
  run_id TEXT PRIMARY KEY,
  profile_id TEXT NOT NULL,
  workflow_version TEXT NOT NULL,
  state_schema_version TEXT NOT NULL,
  state TEXT NOT NULL,
  status TEXT NOT NULL,
  sequence INTEGER NOT NULL,
  generation INTEGER NOT NULL,
  lease_owner TEXT,
  lease_expires_epoch INTEGER
) STRICT;
CREATE TABLE IF NOT EXISTS control_events(
  run_id TEXT NOT NULL REFERENCES control_runs(run_id),
  sequence INTEGER NOT NULL,
  event_id TEXT NOT NULL,
  event_digest TEXT NOT NULL,
  event_json TEXT NOT NULL,
  result_digest TEXT NOT NULL,
  result_json TEXT NOT NULL,
  source_state TEXT NOT NULL,
  target_state TEXT NOT NULL,
  transition_id TEXT,
  PRIMARY KEY(run_id, sequence),
  UNIQUE(run_id, event_id)
) STRICT;
CREATE TABLE IF NOT EXISTS terminal_receipts(
  run_id TEXT PRIMARY KEY REFERENCES control_runs(run_id),
  receipt_digest TEXT NOT NULL,
  receipt_json TEXT NOT NULL
) STRICT;
"""


class ControlJournal:
    """Append-only control history with lease fencing and terminal atomicity."""

    def __init__(self, path: Path, *, now: Callable[[], int]):
        self.path = Path(path)
        self.now = now
        self.connection = sqlite3.connect(str(self.path), isolation_level=None)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=FULL")
        self.connection.execute("PRAGMA trusted_schema=OFF")
        self.connection.executescript(_SCHEMA)

    def close(self) -> None:
        if getattr(self, "connection", None) is not None:
            self.connection.close()
            self.connection = None

    def _begin(self) -> None:
        self.connection.execute("BEGIN IMMEDIATE")

    def _run(self, run_id: str) -> sqlite3.Row:
        row = self.connection.execute(
            "SELECT * FROM control_runs WHERE run_id=?", (run_id,)
        ).fetchone()
        if row is None:
            raise KeyError(run_id)
        return row

    def create_run(
        self,
        run_id: str,
        *,
        profile_id: str,
        workflow_version: str,
        state_schema_version: str,
    ) -> bool:
        for value in (run_id, profile_id, workflow_version, state_schema_version):
            if not isinstance(value, str) or not _ID.fullmatch(value):
                raise ValueError("invalid control run identity")
        self._begin()
        try:
            existing = self.connection.execute(
                "SELECT profile_id,workflow_version,state_schema_version FROM control_runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
            expected = (profile_id, workflow_version, state_schema_version)
            if existing is not None:
                if tuple(existing) == expected:
                    self.connection.rollback()
                    return False
                raise ControlConflictError("run identity conflict")
            self.connection.execute(
                "INSERT INTO control_runs VALUES(?,?,?,?,?,'active',0,0,NULL,NULL)",
                (run_id, profile_id, workflow_version, state_schema_version, "INIT"),
            )
            self.connection.commit()
            return True
        except Exception:
            self.connection.rollback()
            raise

    def acquire_lease(self, run_id: str, owner: str, *, ttl_seconds: int) -> str:
        if not isinstance(owner, str) or not _ID.fullmatch(owner):
            raise ValueError("invalid owner")
        if not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool) or ttl_seconds <= 0:
            raise ValueError("positive ttl required")
        self._begin()
        try:
            row = self._run(run_id)
            current_epoch = self.now()
            if (
                row["lease_expires_epoch"] is not None
                and current_epoch < row["lease_expires_epoch"]
                and row["lease_owner"] != owner
            ):
                raise ControlFenceError("active lease held")
            generation = row["generation"] + 1
            changed = self.connection.execute(
                "UPDATE control_runs SET generation=?,lease_owner=?,lease_expires_epoch=? "
                "WHERE run_id=? AND generation=?",
                (generation, owner, current_epoch + ttl_seconds, run_id, row["generation"]),
            )
            if changed.rowcount != 1:
                raise ControlFenceError("lease compare-and-swap lost")
            self.connection.commit()
            return f"{run_id}|{owner}|{generation}"
        except Exception:
            self.connection.rollback()
            raise

    def _check_token(self, token: str) -> tuple[str, int]:
        try:
            run_id, owner, generation_text = token.rsplit("|", 2)
            generation = int(generation_text)
        except (AttributeError, TypeError, ValueError) as error:
            raise ControlFenceError("malformed fence") from error
        row = self._run(run_id)
        if (
            row["generation"] != generation
            or row["lease_owner"] != owner
            or row["lease_expires_epoch"] is None
            or self.now() >= row["lease_expires_epoch"]
        ):
            raise ControlFenceError("stale fence")
        return run_id, generation

    def append(
        self,
        token: str,
        event: Dict[str, Any],
        result: Dict[str, Any],
        *,
        terminal_receipt: Optional[Dict[str, Any]] = None,
    ) -> bool:
        run_id, _ = self._check_token(token)
        if not isinstance(event, dict) or not isinstance(result, dict):
            raise ValueError("control event and result must be objects")
        event_id = event.get("event_id")
        if not isinstance(event_id, str) or not _ID.fullmatch(event_id):
            raise ValueError("invalid event_id")
        if result.get("accepted") is not True:
            raise ControlJournalError("rejected control result cannot be appended")
        source_state = result.get("source_state")
        target_state = result.get("target_state")
        transition_id = result.get("transition_id")
        if not isinstance(source_state, str) or not isinstance(target_state, str):
            raise ValueError("control result lacks states")
        if transition_id is not None and not isinstance(transition_id, str):
            raise ValueError("invalid transition_id")
        event_json = canonical_bytes(event).decode("utf-8")
        result_json = canonical_bytes(result).decode("utf-8")
        event_digest = digest(event)
        result_digest = digest(result)
        if result.get("event_digest") != event_digest:
            raise ControlConflictError("control result is not bound to the supplied event")
        receipt_json = None
        receipt_digest = None
        if terminal_receipt is not None:
            if not isinstance(terminal_receipt, dict):
                raise ValueError("terminal receipt must be an object")
            receipt_json = canonical_bytes(terminal_receipt).decode("utf-8")
            receipt_digest = digest(terminal_receipt)
        if target_state == "SUCCEEDED" and terminal_receipt is None:
            raise ControlJournalError("SUCCEEDED requires an atomic terminal receipt")
        if target_state != "SUCCEEDED" and terminal_receipt is not None:
            raise ControlJournalError("terminal receipt is only valid for SUCCEEDED")
        if target_state == "SUCCEEDED":
            if (
                source_state != "VERIFY_COMPLETION"
                or transition_id != "succeed-after-verification"
                or event.get("type") != "VERIFIED_COMPLETE"
                or not isinstance(event.get("payload"), dict)
                or event["payload"].get("independent_closure_receipt") != terminal_receipt
                or event["payload"].get("empty_unknown_effect_ledger")
                != {"kind": "M4DUnknownEffectLedger", "entries": []}
            ):
                raise ControlConflictError("terminal receipt is not bound to verified completion")

        self._begin()
        try:
            self._check_token(token)
            run = self._run(run_id)
            existing = self.connection.execute(
                "SELECT event_digest,result_digest FROM control_events WHERE run_id=? AND event_id=?",
                (run_id, event_id),
            ).fetchone()
            if existing is not None:
                if tuple(existing) == (event_digest, result_digest):
                    if target_state == "SUCCEEDED":
                        stored_receipt = self.connection.execute(
                            "SELECT receipt_digest FROM terminal_receipts WHERE run_id=?",
                            (run_id,),
                        ).fetchone()
                        if stored_receipt is None or stored_receipt[0] != receipt_digest:
                            raise ControlConflictError(
                                "duplicate terminal identity has different receipt"
                            )
                    self.connection.rollback()
                    return False
                raise ControlConflictError("duplicate event identity with different content")
            if run["status"] != "active":
                raise ControlJournalError("terminal run cannot advance")
            if run["state"] != source_state:
                raise ControlConflictError("control state changed before append")
            sequence = run["sequence"] + 1
            self.connection.execute(
                "INSERT INTO control_events VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    sequence,
                    event_id,
                    event_digest,
                    event_json,
                    result_digest,
                    result_json,
                    source_state,
                    target_state,
                    transition_id,
                ),
            )
            status = "active" if target_state not in _TERMINAL_STATES else target_state.lower()
            self.connection.execute(
                "UPDATE control_runs SET state=?,status=?,sequence=? WHERE run_id=?",
                (target_state, status, sequence, run_id),
            )
            if terminal_receipt is not None:
                self.connection.execute(
                    "INSERT INTO terminal_receipts VALUES(?,?,?)",
                    (run_id, receipt_digest, receipt_json),
                )
            self.connection.commit()
            return True
        except Exception:
            self.connection.rollback()
            raise

    def state(self, run_id: str) -> str:
        return str(self._run(run_id)["state"])

    def status(self, run_id: str) -> str:
        return str(self._run(run_id)["status"])

    def history(self, run_id: str) -> List[Dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM control_events WHERE run_id=? ORDER BY sequence", (run_id,)
        ).fetchall()
        return [
            {
                "sequence": row["sequence"],
                "event": json.loads(row["event_json"]),
                "event_digest": row["event_digest"],
                "result": json.loads(row["result_json"]),
                "result_digest": row["result_digest"],
                "source_state": row["source_state"],
                "target_state": row["target_state"],
                "transition_id": row["transition_id"],
            }
            for row in rows
        ]

    def terminal_receipt(self, run_id: str) -> Optional[Dict[str, Any]]:
        row = self.connection.execute(
            "SELECT receipt_json FROM terminal_receipts WHERE run_id=?", (run_id,)
        ).fetchone()
        return None if row is None else json.loads(row["receipt_json"])

    def verify(self, run_id: str) -> Dict[str, Any]:
        errors: List[str] = []
        run = self._run(run_id)
        rows = self.connection.execute(
            "SELECT * FROM control_events WHERE run_id=? ORDER BY sequence", (run_id,)
        ).fetchall()
        if [row["sequence"] for row in rows] != list(range(1, len(rows) + 1)):
            errors.append("SEQUENCE")
        expected_state = "INIT"
        for row in rows:
            try:
                event = json.loads(row["event_json"])
                result = json.loads(row["result_json"])
            except (json.JSONDecodeError, TypeError):
                errors.append("JSON")
                continue
            if canonical_bytes(event).decode("utf-8") != row["event_json"] or digest(event) != row["event_digest"]:
                errors.append("EVENT_INTEGRITY")
            if canonical_bytes(result).decode("utf-8") != row["result_json"] or digest(result) != row["result_digest"]:
                errors.append("RESULT_INTEGRITY")
            if result.get("accepted") is not True:
                errors.append("RESULT_REJECTED")
            if result.get("event_digest") != row["event_digest"]:
                errors.append("EVENT_RESULT_BINDING")
            if row["source_state"] != expected_state or result.get("source_state") != expected_state:
                errors.append("STATE_CHAIN")
            if result.get("target_state") != row["target_state"]:
                errors.append("TARGET_LINK")
            if result.get("transition_id") != row["transition_id"]:
                errors.append("TRANSITION_LINK")
            expected_state = row["target_state"]
        if expected_state != run["state"] or len(rows) != run["sequence"]:
            errors.append("RUN_HEAD")
        receipt_row = self.connection.execute(
            "SELECT * FROM terminal_receipts WHERE run_id=?", (run_id,)
        ).fetchone()
        if run["state"] == "SUCCEEDED":
            if receipt_row is None:
                errors.append("TERMINAL_RECEIPT_MISSING")
            else:
                try:
                    receipt = json.loads(receipt_row["receipt_json"])
                    if digest(receipt) != receipt_row["receipt_digest"]:
                        errors.append("TERMINAL_RECEIPT_INTEGRITY")
                    if not rows:
                        errors.append("TERMINAL_RECEIPT_BINDING")
                    else:
                        final_event = json.loads(rows[-1]["event_json"])
                        if (
                            rows[-1]["source_state"] != "VERIFY_COMPLETION"
                            or rows[-1]["transition_id"] != "succeed-after-verification"
                            or final_event.get("type") != "VERIFIED_COMPLETE"
                            or final_event.get("payload", {}).get(
                                "independent_closure_receipt"
                            )
                            != receipt
                            or final_event.get("payload", {}).get(
                                "empty_unknown_effect_ledger"
                            )
                            != {"kind": "M4DUnknownEffectLedger", "entries": []}
                        ):
                            errors.append("TERMINAL_RECEIPT_BINDING")
                except (json.JSONDecodeError, TypeError, ValueError):
                    errors.append("TERMINAL_RECEIPT_INTEGRITY")
        elif receipt_row is not None:
            errors.append("NONTERMINAL_RECEIPT")
        expected_status = (
            "active" if run["state"] not in _TERMINAL_STATES else run["state"].lower()
        )
        if run["status"] != expected_status:
            errors.append("RUN_STATUS")
        if self.connection.execute("PRAGMA foreign_key_check").fetchall():
            errors.append("FOREIGN_KEY")
        return {
            "kind": "M4DControlJournalVerification",
            "run_id": run_id,
            "profile_id": run["profile_id"],
            "workflow_version": run["workflow_version"],
            "state_schema_version": run["state_schema_version"],
            "valid": not errors,
            "errors": sorted(set(errors)),
            "state": run["state"],
            "status": run["status"],
            "transition_count": len(rows),
        }


__all__ = [
    "ControlConflictError",
    "ControlFenceError",
    "ControlJournal",
    "ControlJournalError",
]
