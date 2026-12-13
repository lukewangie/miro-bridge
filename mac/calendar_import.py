"""Import calendar_export_YYYYMMDD.json (made by tools/export_calendar.ps1) into ONE Apple Calendar.

Python validates and normalises; the Swift helper (cal_sync) is the only thing that touches Calendar, and it is
only ever told one calendar name. Events we create carry MARKER in their notes; only marked events inside the
file's window are ever deleted.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

FILE_RE = re.compile(r"^calendar_export_(\d{8})(?: \([0-9a-f]{8}\))?\.json$")
MARKER = "MIRO-BRIDGE-IMPORT"
MAX_EVENTS = 3000
MAX_WINDOW_DAYS = 62
MAX_FILE_BYTES = 8 * 1024 * 1024
RETRY_SECONDS = 300
URL_RE = re.compile(r"(?i)\b(?:https?|ftp)://\S+|\bwww\.\S+")
CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
BUSY_VALUES = {"Free", "Tentative", "Busy", "OutOfOffice", "WorkingElsewhere"}


class CalendarFileError(ValueError):
    pass


def file_date(name: str) -> str | None:
    m = FILE_RE.match(name)
    return m.group(1) if m else None


def _text(v: Any, limit: int = 500) -> str:
    return CTRL_RE.sub("", v if isinstance(v, str) else "").strip()[:limit]


def _names(v: Any) -> list[str]:
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        return []
    return [t for t in (_text(x, 120) for x in v[:200]) if t]


def _day(s: Any, what: str) -> date:
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        raise CalendarFileError(f"bad {what} date: {s!r}") from None


def _moment(s: Any, what: str) -> datetime:
    try:
        d = datetime.fromisoformat(str(s))
    except ValueError:
        raise CalendarFileError(f"bad {what} time: {s!r}") from None
    if d.tzinfo is None:
        d = d.astimezone()  # naive -> this Mac's local zone
    return d


def short_id(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def build_notes(ev: dict[str, Any]) -> str:
    lines = []
    if ev["organizer"]:
        lines.append(f"Organizer: {ev['organizer']}")
    if ev["required"]:
        lines.append("Required: " + "; ".join(ev["required"]))
    if ev["optional"]:
        lines.append("Optional: " + "; ".join(ev["optional"]))
    lines.append(f"Status: {ev['busy']}")
    lines += ["", f"{MARKER} v1 id={ev['uid']}"]
    return "\n".join(lines)


def load_calendar_file(path: Path) -> dict[str, Any]:
    """Parse + validate. Returns {window_start, window_end (epoch secs), events: [...]}; raises CalendarFileError."""
    if path.stat().st_size > MAX_FILE_BYTES:
        raise CalendarFileError("file too large")
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CalendarFileError(f"not valid JSON: {exc}") from None
    if not isinstance(doc, dict) or doc.get("version") != 1 or not isinstance(doc.get("events"), list):
        raise CalendarFileError("unexpected layout (need version 1 and an events list)")
    win = doc.get("window")
    if not isinstance(win, dict):
        raise CalendarFileError("missing window")
    w_start, w_end = _day(win.get("start"), "window start"), _day(win.get("end"), "window end")
    if not 0 < (w_end - w_start).days <= MAX_WINDOW_DAYS:
        raise CalendarFileError(f"window must be 1..{MAX_WINDOW_DAYS} days")
    if len(doc["events"]) > MAX_EVENTS:
        raise CalendarFileError("too many events")
    events: dict[str, dict[str, Any]] = {}
    for i, raw in enumerate(doc["events"]):
        if not isinstance(raw, dict):
            raise CalendarFileError(f"event {i} is not an object")
        all_day = raw.get("allDay") is True
        ev: dict[str, Any] = {
            "title": _text(raw.get("subject")) or "(no title)",
            "allDay": all_day,
            "location": _text(URL_RE.sub("", _text(raw.get("location"), 1000))),
            "organizer": _text(raw.get("organizer"), 120),
            "required": _names(raw.get("required")),
            "optional": _names(raw.get("optional")),
            "busy": raw.get("busy") if raw.get("busy") in BUSY_VALUES else "Busy",
            "uid": short_id(_text(raw.get("id"), 400) or f"{raw.get('subject')}|{raw.get('start')}"),
        }
        if all_day:
            s, e = _day(raw.get("start"), "start"), _day(raw.get("end"), "end")  # Outlook's end is exclusive
            ev["startDay"], ev["endDay"] = s.isoformat(), max(s, e - timedelta(days=1)).isoformat()
        else:
            s, e = _moment(raw.get("start"), "start"), _moment(raw.get("end"), "end")
            if e <= s:
                e = s + timedelta(minutes=30)
            ev["start"], ev["end"] = s.timestamp(), e.timestamp()
        ev["notes"] = build_notes(ev)
        events[ev["uid"]] = ev  # same id twice -> last wins
    start_ts = datetime.combine(w_start, datetime.min.time()).astimezone().timestamp()
    end_ts = datetime.combine(w_end, datetime.min.time()).astimezone().timestamp()
    return {"window_start": start_ts, "window_end": end_ts, "events": list(events.values())}


def run_helper(helper: Path) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def run(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            proc = subprocess.run([str(helper)], input=json.dumps(payload), capture_output=True, text=True, timeout=240)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "Calendar helper timed out (waiting for the Calendar permission prompt?)"}
        except OSError as exc:
            return {"ok": False, "error": f"cannot run calendar helper: {exc}"}
        try:
            return json.loads(proc.stdout.strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError):
            return {"ok": False, "error": (proc.stderr or proc.stdout or f"helper exit {proc.returncode}").strip()[:300]}

    return run


class CalendarImporter:
    """Imports each new calendar_export file once; failures are retried (RETRY_SECONDS apart). Never blocks the caller."""

    def __init__(self, out_dir: Path, calendar_name: str, runner: Callable[[dict[str, Any]], dict[str, Any]],
                 state_path: Path, log: Callable[[str], None] = print, retry_seconds: float = RETRY_SECONDS) -> None:
        self.out_dir, self.calendar_name, self.runner = out_dir, calendar_name, runner
        self.state_path, self.log, self.retry_seconds = state_path, log, retry_seconds
        self._lock = threading.Lock()
        self._running = False
        self._thread: threading.Thread | None = None
        self.state = self._load()

    def _load(self) -> dict[str, Any]:
        try:
            s = json.loads(self.state_path.read_text(encoding="utf-8"))
            return s if isinstance(s, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1), encoding="utf-8")
        tmp.replace(self.state_path)

    def summary(self) -> dict[str, Any]:
        return {"calendar": self.calendar_name, "last": self.state.get("last"), "busy": self._running}

    def _pending(self, candidates: list[tuple[str, Path]]) -> tuple[str, Path] | None:
        """Newest-dated candidate that is not yet imported and not waiting out a retry delay."""
        done = self.state.get("done", {})
        latest_done = max([v["date"] for v in done.values()] or ["0"])
        best: tuple[str, Path] | None = None
        for tid, p in candidates:
            d = file_date(p.name)
            if d is None or tid in done:
                continue
            if d < latest_done:
                done[tid] = {"date": d, "status": "skipped-older", "time": time.time()}
                continue
            fail = self.state.get("failed", {}).get(tid)
            if fail and time.time() - fail["time"] < self.retry_seconds:
                continue
            if best is None or d > (file_date(best[1].name) or ""):
                best = (tid, p)
        self.state["done"] = done
        return best

    def offer(self, candidates: list[tuple[str, Path]]) -> bool:
        """candidates: (transfer id, landed file) pairs seen this poll. Starts a background import if needed."""
        with self._lock:
            if self._running:
                return False
            job = self._pending([(t, p) for t, p in candidates if p.is_file()])
            if job is None:
                return False
            self._running = True
        self._thread = threading.Thread(target=self._run_job, args=job, daemon=True, name="calendar-import")
        self._thread.start()
        return True

    def wait(self, timeout: float = 30) -> None:
        if self._thread:
            self._thread.join(timeout)

    def _run_job(self, tid: str, path: Path) -> None:
        try:
            result = self.import_file(path)
            with self._lock:
                if result.get("ok"):
                    self.state.setdefault("done", {})[tid] = {"date": file_date(path.name), "status": "ok", "time": time.time()}
                    self.state.get("failed", {}).pop(tid, None)
                    self.state["last"] = {"file": path.name, "ok": True, "time": time.time(),
                                          "created": result.get("created"), "deleted": result.get("deleted")}
                    self.log(f"Calendar import {path.name}: +{result.get('created')} -{result.get('deleted')} in {self.calendar_name!r}")
                else:
                    err = str(result.get("error") or "unknown error")[:300]
                    self.state.setdefault("failed", {})[tid] = {"time": time.time(), "error": err}
                    self.state["last"] = {"file": path.name, "ok": False, "time": time.time(), "error": err}
                    self.log(f"Calendar import {path.name} FAILED: {err}")
                self._save()
        finally:
            with self._lock:
                self._running = False

    def import_file(self, path: Path) -> dict[str, Any]:
        try:
            data = load_calendar_file(path)
        except (CalendarFileError, OSError) as exc:
            return {"ok": False, "error": f"{path.name}: {exc}"}
        payload = {"calendar": self.calendar_name, "marker": MARKER, **data}
        try:
            return self.runner(payload)
        except Exception as exc:  # a runner bug must not kill the pull loop
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
