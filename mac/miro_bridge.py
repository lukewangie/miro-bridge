#!/usr/bin/env python3
"""Zero-token Work <-> Miro <-> Mac mini bidirectional file bridge.

Uses Python standard library only. Never prints or logs the Miro API token.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import html
import hmac
import http.server
import io
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_BOARD_ID = ""
DEFAULT_TOKEN_PATH = Path.home() / ".config" / "miro" / "token"
DEFAULT_ENV_PATH = Path.home() / ".miro-bridge" / "bridge.env"
SEEN_FILENAME = ".miro_bridge_seen.json"
VALID_SIDES = ("mac", "client")
# Miro silently truncates a text item at 30000 chars; header+marker take ~300, so keep payload at 28000.
DEFAULT_CHUNK_SIZE = 28000
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_OUTPUT_BYTES = 200 * 1024 * 1024  # largest decompressed result we accept
MAX_ZIP_MEMBERS = 2000
END_MARKER = "---END-MIRO-BRIDGE---"
HEADER_MARKER = "MIRO-BRIDGE-V1"

TEXT_EXTENSIONS = {
    ".sas",
    ".sql",
    ".csv",
    ".json",
    ".md",
    ".txt",
    ".py",
    ".yml",
    ".yaml",
    ".tsv",
    ".log",
}

ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
BLOCK_BREAK_RE = re.compile(r"(?i)<br\s*/?>|</(?:p|div|li|h[1-6]|tr)>")
HTML_TAG_RE = re.compile(r"<[^>]+>")


def clean_miro_html(raw: str) -> str:
    """Strip Miro HTML tags, convert line/block breaks, unescape entities, and remove zero-width chars."""
    if not raw:
        return ""
    text = BLOCK_BREAK_RE.sub("\n", raw)
    text = HTML_TAG_RE.sub("", text)
    text = html.unescape(text)
    text = ZERO_WIDTH_RE.sub("", text)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def format_bridge_message(
    transfer_id: str,
    filename: str,
    mode: str,
    sha256_hex: str,
    chunk_idx: int,
    chunk_total: int,
    payload: str,
    origin: str | None = None,
) -> str:
    """Format a single MIRO-BRIDGE-V1 chunk message. origin="mac" marks Mac-sent items."""
    return "\n".join(
        [
            HEADER_MARKER,
            f"id: {transfer_id}",
            f"filename: {filename}",
            f"mode: {mode}",
            f"sha256: {sha256_hex}",
            f"chunk: {chunk_idx}/{chunk_total}",
            *([f"from: {origin}"] if origin else []),
            "---",
            payload,
            END_MARKER,
        ]
    )


def parse_all_bridge_messages(raw: str) -> list[dict[str, Any]]:
    """Parse every MIRO-BRIDGE-V1 block in one text (several chunks may be pasted into one Miro item)."""
    cleaned = clean_miro_html(raw)
    out: list[dict[str, Any]] = []
    for piece in cleaned.split(END_MARKER)[:-1]:
        parsed = parse_bridge_message(piece + END_MARKER)
        if parsed is not None:
            out.append(parsed)
    return out


def parse_bridge_message(raw: str) -> dict[str, Any] | None:
    """Parse a MIRO-BRIDGE-V1 payload from raw or Miro-HTML text."""
    cleaned = clean_miro_html(raw).strip()
    start_idx = cleaned.find(HEADER_MARKER)
    if start_idx == -1:
        return None
    cleaned = cleaned[start_idx:]
    end_idx = cleaned.find(END_MARKER)
    if end_idx == -1:
        return None

    block = cleaned[:end_idx]
    lines = block.split("\n")
    sep_idx = None
    for idx, line in enumerate(lines):
        if line.strip() == "---":
            sep_idx = idx
            break
    if sep_idx is None:
        # Miro Docs turn `from: client\n---` (or `chunk: n/m\n---`) into a Setext <h2> heading, eating `---`.
        # Advance past all consecutive known header lines so `from:` never leaks into the payload.
        last_hdr = None
        for idx in range(1, len(lines)):
            stripped = lines[idx].strip()
            if not stripped:
                continue
            if re.match(r"^(?:id|filename|mode|sha256|chunk|from)\s*:", stripped, flags=re.I):
                last_hdr = idx
            else:
                break
        if last_hdr is not None:
            lines.insert(last_hdr + 1, "---")
            sep_idx = last_hdr + 1
    if sep_idx is None:
        return None

    meta: dict[str, str] = {}
    for line in lines[1:sep_idx]:
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip().lower()] = v.strip()

    required = {"id", "filename", "mode", "sha256", "chunk"}
    if not required.issubset(meta.keys()):
        return None

    if not re.fullmatch(r"[0-9a-f]{8}", meta["id"]):
        return None

    chunk_match = re.fullmatch(r"(\d+)/(\d+)", meta["chunk"])
    if not chunk_match:
        return None
    chunk_idx, chunk_total = int(chunk_match.group(1)), int(chunk_match.group(2))
    if chunk_idx < 1 or chunk_total < 1 or chunk_idx > chunk_total:
        return None

    payload = "\n".join(lines[sep_idx + 1 :])
    if payload.endswith("\n"):  # drop only the separator newline before the end marker
        payload = payload[:-1]
    return {
        "id": meta["id"],
        "filename": meta["filename"],
        "mode": meta["mode"],
        "sha256": meta["sha256"].lower(),
        "chunk_idx": chunk_idx,
        "chunk_total": chunk_total,
        "origin": meta.get("from", "").lower(),
        "payload": payload,
    }


def _land_path(out_dir: Path, filename: str, tid: str, data: bytes) -> Path:
    """Where to write a received file: never replace a different local file."""
    dest = (out_dir / filename).resolve()
    if out_dir.resolve() not in dest.parents:
        raise ValueError(f"Invalid output path: {dest}")
    if not dest.exists() or dest.read_bytes() == data:
        return dest
    alt = dest.with_name(f"{dest.stem} ({tid}){dest.suffix}")
    if alt.exists() and alt.read_bytes() != data:
        raise ValueError(f"Refusing to overwrite existing file: {alt}")
    return alt


def safe_extract_zip(zip_bytes: bytes, out_dir: Path) -> list[Path]:
    """Extract zip_bytes into out_dir while rejecting any zip-slip or absolute paths."""
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[Path] = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        members = zf.infolist()
        if len(members) > MAX_ZIP_MEMBERS:
            raise ValueError(f"Zip has too many members ({len(members)} > {MAX_ZIP_MEMBERS})")
        if sum(i.file_size for i in members) > MAX_OUTPUT_BYTES:
            raise ValueError(f"Zip would expand beyond {MAX_OUTPUT_BYTES} bytes")
        for info in members:
            member_path = Path(info.filename)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise ValueError(f"Unsafe zip member path rejected: {info.filename}")
            target = (out_dir / member_path).resolve()
            if target != out_dir and out_dir not in target.parents:
                raise ValueError(f"Zip-slip traversal rejected: {info.filename}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                member_data = zf.read(info.filename)
                if target.exists() and target.read_bytes() != member_data:
                    raise ValueError(f"Refusing to overwrite existing file: {target}")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(member_data)
                extracted.append(target)
    return extracted


def _build_zip_bytes(path: Path) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if path.is_file():
            zf.write(path, arcname=path.name)
        else:
            base_parent = path.parent
            for item in sorted(path.rglob("*")):
                if item.is_file():
                    zf.write(item, arcname=str(item.relative_to(base_parent)))
    return buf.getvalue()


def _gunzip_limited(data: bytes) -> bytes:
    d = zlib.decompressobj(wbits=31)
    out = d.decompress(data, MAX_OUTPUT_BYTES + 1)
    if len(out) > MAX_OUTPUT_BYTES or d.unconsumed_tail:
        raise ValueError(f"Decompressed data exceeds {MAX_OUTPUT_BYTES} bytes")
    return out


def _get_fernet(key: bytes | None) -> tuple[Any, type[Exception]]:
    if not key:
        raise ValueError("BRIDGE_KEY is required for encrypted transfers (run `keygen` or set BRIDGE_KEY)")
    try:
        from cryptography.fernet import Fernet, InvalidToken
    except ImportError as exc:
        raise RuntimeError("`cryptography` package is required for Fernet encryption (pip install cryptography)") from exc
    try:
        return Fernet(key), InvalidToken
    except Exception as exc:
        raise ValueError("Invalid BRIDGE_KEY format (expected URL-safe base64 32-byte Fernet key)") from exc


def encode_path(
    path: Path,
    mode: str = "auto",
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    transfer_id: str | None = None,
    origin: str | None = None,
    key: bytes | None = None,
) -> list[dict[str, Any]]:
    """Encode a file or directory into one or more MIRO-BRIDGE-V1 chunk dicts."""
    if not path.exists():
        raise FileNotFoundError(f"Path not found: {path}")
    if chunk_size < 200:
        raise ValueError("chunk_size must be >= 200")

    tid = transfer_id or uuid.uuid4().hex[:8]
    chosen_mode = mode
    if chosen_mode == "fernet":
        chosen_mode = "fernet-gzip" if path.is_file() else "fernet-zip"
    elif chosen_mode == "auto":
        if path.is_file() and path.suffix.lower() in TEXT_EXTENSIONS:
            try:
                data_bytes = path.read_bytes()
                text_data = data_bytes.decode("utf-8")
                if b"\r" not in data_bytes and END_MARKER not in text_data and HEADER_MARKER not in text_data:
                    chosen_mode = "text"
                else:
                    chosen_mode = "zip-base64"
            except UnicodeDecodeError:
                chosen_mode = "zip-base64"
        else:
            chosen_mode = "zip-base64"

    if chosen_mode == "text":
        if not path.is_file():
            raise ValueError("text mode requires a single file")
        raw_bytes = path.read_bytes()
        text_body = raw_bytes.decode("utf-8")
        if b"\r" in raw_bytes:
            raise ValueError("text mode cannot carry CR/CRLF line endings (Miro would change them); use zip-base64 or fernet")
        if END_MARKER in text_body or HEADER_MARKER in text_body:
            raise ValueError("text mode cannot carry a MIRO-BRIDGE marker; use zip-base64 or fernet")
        sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
        out_name = path.name
        payload_str = text_body
    elif chosen_mode == "zip-base64":
        raw_zip = _build_zip_bytes(path)
        sha256_hex = hashlib.sha256(raw_zip).hexdigest()
        out_name = f"{path.name}.zip" if not path.name.endswith(".zip") else path.name
        payload_str = base64.b64encode(raw_zip).decode("ascii")
    elif chosen_mode == "fernet-gzip":
        if not path.is_file():
            raise ValueError("fernet-gzip mode requires a single file")
        fernet, _ = _get_fernet(key)
        raw_bytes = path.read_bytes()
        sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
        out_name = path.name
        payload_str = fernet.encrypt(gzip.compress(raw_bytes)).decode("ascii")
    elif chosen_mode == "fernet-zip":
        fernet, _ = _get_fernet(key)
        raw_zip = _build_zip_bytes(path)
        sha256_hex = hashlib.sha256(raw_zip).hexdigest()
        out_name = f"{path.name}.zip" if not path.name.endswith(".zip") else path.name
        payload_str = fernet.encrypt(raw_zip).decode("ascii")
    else:
        raise ValueError(f"Unsupported mode: {chosen_mode}")

    chunks = [payload_str[i : i + chunk_size] for i in range(0, max(1, len(payload_str)), chunk_size)]
    total = len(chunks)
    result: list[dict[str, Any]] = []
    for idx, chunk_payload in enumerate(chunks, start=1):
        msg = format_bridge_message(tid, out_name, chosen_mode, sha256_hex, idx, total, chunk_payload, origin)
        result.append(
            {
                "id": tid,
                "filename": out_name,
                "mode": chosen_mode,
                "sha256": sha256_hex,
                "chunk_idx": idx,
                "chunk_total": total,
                "payload": chunk_payload,
                "message": msg,
            }
        )
    return result


def transfer_origin(chunk: dict[str, Any]) -> str:
    """Who sent this transfer; a block without `from:` counts as client (the web app)."""
    return chunk.get("origin") or "client"


def decode_chunks(
    messages: list[dict[str, Any]], out_dir: Path, key: bytes | None = None, require_encrypted: bool = False
) -> Path:
    """Reassemble chunks for one transfer, verify sha256, and write/extract into out_dir."""
    if not messages:
        raise ValueError("No chunks provided")

    first = messages[0]
    tid = first["id"]
    expected_total = first["chunk_total"]
    expected_sha = first["sha256"]
    mode = first["mode"]
    if require_encrypted and mode in {"text", "zip-base64"}:
        raise ValueError(f"Plaintext transfer {tid} rejected: BRIDGE_KEY is set (use --allow-plaintext to accept)")
    filename = Path(first["filename"]).name
    if not filename or filename in {".", ".."}:
        raise ValueError(f"Invalid filename in header: {first['filename']}")

    by_idx: dict[int, dict[str, Any]] = {}
    for m in messages:
        if m["id"] != tid or m["sha256"] != expected_sha or m["mode"] != mode:
            raise ValueError("Inconsistent chunk metadata")
        by_idx[m["chunk_idx"]] = m

    missing = [i for i in range(1, expected_total + 1) if i not in by_idx]
    if missing:
        raise ValueError(f"Missing chunks for transfer {tid}: {missing}")

    ordered_parts = [by_idx[i]["payload"] for i in range(1, expected_total + 1)]
    out_dir.mkdir(parents=True, exist_ok=True)

    if mode == "text":
        full_text = "".join(ordered_parts)
        raw_bytes = full_text.encode("utf-8")
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if actual_sha != expected_sha:
            raise ValueError(f"SHA-256 mismatch for {tid}: expected {expected_sha}, got {actual_sha}")
        dest = _land_path(out_dir, filename, tid, raw_bytes)
        dest.write_bytes(raw_bytes)
        return dest

    if mode == "zip-base64":
        b64_clean = re.sub(r"\s+", "", "".join(ordered_parts))
        raw_zip = base64.b64decode(b64_clean, validate=True)
        actual_sha = hashlib.sha256(raw_zip).hexdigest()
        if actual_sha != expected_sha:
            raise ValueError(f"SHA-256 mismatch for {tid}: expected {expected_sha}, got {actual_sha}")
        extract_root = out_dir / tid if filename.endswith(".zip") else out_dir
        safe_extract_zip(raw_zip, extract_root)
        return extract_root

    if mode in {"fernet-gzip", "fernet-zip"}:
        if key is None:
            raise ValueError(f"Transfer {tid} is encrypted: please set the password in the Mac web UI first")
        fernet, invalid_token_cls = _get_fernet(key)
        token_bytes = re.sub(r"\s+", "", "".join(ordered_parts)).encode("ascii")
        try:
            decrypted = fernet.decrypt(token_bytes)
        except invalid_token_cls:
            raise ValueError(f"Decryption failed for {tid}: wrong BRIDGE_KEY or corrupted ciphertext") from None
        if mode == "fernet-gzip":
            raw_bytes = _gunzip_limited(decrypted)
            actual_sha = hashlib.sha256(raw_bytes).hexdigest()
            if actual_sha != expected_sha:
                raise ValueError(f"SHA-256 mismatch for {tid}: expected {expected_sha}, got {actual_sha}")
            dest = _land_path(out_dir, filename, tid, raw_bytes)
            dest.write_bytes(raw_bytes)
            return dest
        actual_sha = hashlib.sha256(decrypted).hexdigest()
        if actual_sha != expected_sha:
            raise ValueError(f"SHA-256 mismatch for {tid}: expected {expected_sha}, got {actual_sha}")
        extract_root = out_dir / tid if filename.endswith(".zip") else out_dir
        safe_extract_zip(decrypted, extract_root)
        return extract_root

    raise ValueError(f"Unsupported mode: {mode}")


def load_env_file(env_path: Path | None = None) -> dict[str, str]:
    """Parse KEY=VALUE lines from bridge.env without printing or mutating os.environ."""
    p = env_path or DEFAULT_ENV_PATH
    if not p.exists():
        return {}
    out: dict[str, str] = {}
    for raw_line in p.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
            v = v[1:-1]
        if k:
            out[k] = v
    return out


def _chmod_600(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_token(token_path: Path | None = None, env_path: Path | None = None) -> str:
    env_tok = os.environ.get("MIRO_TOKEN", "").strip()
    if env_tok:
        return env_tok
    env_file_tok = load_env_file(env_path).get("MIRO_TOKEN", "").strip()
    if env_file_tok:
        return env_file_tok
    p = token_path or DEFAULT_TOKEN_PATH
    if not p.exists():
        raise FileNotFoundError(f"Miro token file not found at {p}")
    tok = p.read_text(encoding="utf-8").strip()
    if not tok:
        raise ValueError(f"Miro token file is empty: {p}")
    return tok


def load_board_id(board_arg: str | None = None, env_path: Path | None = None) -> str:
    if board_arg:
        return board_arg
    env_board = os.environ.get("MIRO_BOARD_ID", "").strip()
    if env_board:
        return env_board
    file_board = load_env_file(env_path).get("MIRO_BOARD_ID", "").strip()
    bid = file_board or DEFAULT_BOARD_ID
    if not bid:
        raise RuntimeError("MIRO_BOARD_ID is required (set it in ~/.miro-bridge/bridge.env or pass --board)")
    return bid


def load_side(side_arg: str | None = None, env_path: Path | None = None) -> str:
    side = (side_arg or os.environ.get("BRIDGE_SIDE", "") or load_env_file(env_path).get("BRIDGE_SIDE", "") or "mac").strip().lower()
    if side not in VALID_SIDES:
        raise ValueError(f"Invalid side {side!r}; expected one of {VALID_SIDES}")
    return side


# Passphrase -> Fernet key. These three values MUST match webapp/index.html (deriveKeyFromPassphrase).
PASSPHRASE_SALT = b"miro-bridge-v1-fernet-key"
PASSPHRASE_ITERATIONS = 100_000


def derive_key_from_passphrase(passphrase: str) -> bytes:
    """PBKDF2-HMAC-SHA256(NFC(passphrase.strip()), fixed salt, 100k rounds) -> 32 bytes -> url-safe base64 Fernet key."""
    import unicodedata

    text = unicodedata.normalize("NFC", passphrase.strip())
    if not text:
        raise ValueError("Passphrase is empty")
    raw = hashlib.pbkdf2_hmac("sha256", text.encode("utf-8"), PASSPHRASE_SALT, PASSPHRASE_ITERATIONS, 32)
    return base64.urlsafe_b64encode(raw)


def key_fingerprint(key: bytes | None) -> str:
    """4-char uppercase SHA-256 fingerprint of the derived Fernet key, to visually verify both sides match."""
    return hashlib.sha256(key).hexdigest()[:4].upper() if key else ""


def load_bridge_key(env_path: Path | None = None) -> bytes | None:
    """Load BRIDGE_PASSPHRASE from env or bridge.env and derive the Fernet key, or None if not set."""
    env = load_env_file(env_path)
    phrase = os.environ.get("BRIDGE_PASSPHRASE", "").strip() or env.get("BRIDGE_PASSPHRASE", "").strip()
    if phrase:
        return derive_key_from_passphrase(phrase)
    return None


MIN_PASSPHRASE_CHARS = 4
_BAD_PASSPHRASE_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def normalize_passphrase(passphrase: Any) -> str:
    """Same trim/NFC rules as the work page, plus the 4-character minimum. Raises ValueError (never echoes the value)."""
    import unicodedata

    if not isinstance(passphrase, str):
        raise ValueError("密码必须是文字")
    text = unicodedata.normalize("NFC", passphrase.strip())
    if _BAD_PASSPHRASE_CHARS.search(text):
        raise ValueError("密码不能包含换行或控制字符")
    if len(text) < MIN_PASSPHRASE_CHARS:
        raise ValueError(f"密码至少 {MIN_PASSPHRASE_CHARS} 个字符（首尾空格不算）")
    return text


def credential_kind(env_path: Path | None = None) -> str:
    """'passphrase', 'key' or 'none' -- which secret load_bridge_key would use. Never returns a value."""
    env = load_env_file(env_path)
    if os.environ.get("BRIDGE_PASSPHRASE", "").strip() or env.get("BRIDGE_PASSPHRASE", "").strip():
        return "passphrase"
    if os.environ.get("BRIDGE_KEY", "").strip() or env.get("BRIDGE_KEY", "").strip():
        return "key"
    return "none"


def save_passphrase(env_path: Path, passphrase: str) -> bytes:
    """Write BRIDGE_PASSPHRASE into env_path (replace that line, or append it); every other line is kept byte for byte.
    The file is rewritten atomically and stays mode 600. Returns the derived Fernet key."""
    text = normalize_passphrase(passphrase)
    key = derive_key_from_passphrase(text)
    value = f'"{text}"' if text[0] in "\"'" or text[-1] in "\"'" else text  # the reader strips one matching quote layer
    new_line = f"BRIDGE_PASSPHRASE={value}"
    env_path.parent.mkdir(parents=True, exist_ok=True)
    old = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    lines = old.splitlines(keepends=True)
    out: list[str] = []
    done = False
    for ln in lines:
        if ln.strip().startswith("BRIDGE_PASSPHRASE=") or ln.strip().startswith("BRIDGE_PASSPHRASE ="):
            if not done:
                out.append(new_line + ("\n" if ln.endswith("\n") else ""))
                done = True
            continue  # a second BRIDGE_PASSPHRASE line would be ambiguous; drop it
        out.append(ln)
    if not done:
        if out and not out[-1].endswith("\n"):
            out[-1] += "\n"
        out.append(new_line + "\n")
    tmp = env_path.with_name(env_path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("".join(out))
        os.chmod(tmp, 0o600)
        os.replace(tmp, env_path)
    finally:
        if tmp.exists():
            tmp.unlink()
    return key


def generate_bridge_key(env_path: Path, force: bool = False) -> bytes:
    """Generate a new Fernet BRIDGE_KEY and store it in env_path with 0600 permissions."""
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise RuntimeError("`cryptography` package is required for keygen (pip install cryptography)") from exc
    existing = load_env_file(env_path)
    if existing.get("BRIDGE_KEY") and not force:
        raise FileExistsError(f"BRIDGE_KEY already exists in {env_path} (pass --force to overwrite)")
    new_key = Fernet.generate_key()
    env_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(env_path.parent, 0o700)
    except OSError:
        pass
    lines: list[str] = []
    if env_path.exists():
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            if raw_line.strip().startswith("BRIDGE_KEY="):
                continue
            lines.append(raw_line)
    lines.append(f"BRIDGE_KEY={new_key.decode('ascii')}")
    existed = env_path.exists()
    fd = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    if existed:
        _chmod_600(env_path)  # an older file may have looser permissions
    return new_key


class ItemGone(RuntimeError):
    """A board item disappeared between listing and reading it."""


class MiroClient:
    """Minimal Miro REST v2 client using stdlib urllib."""

    def __init__(self, board_id: str, token: str) -> None:
        self._sleep = time.sleep  # tests replace this
        self.board_id = board_id
        self.board_enc = urllib.parse.quote(board_id, safe="")
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"https://api.miro.com/v2{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers=self._headers, method=method)
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                code = exc.code
                if code == 404 and method == "GET":
                    raise ItemGone(f"Miro item not found: {path}") from None
                if code == 404 and method == "DELETE":
                    return {}  # already gone
                if (code == 429 or code >= 500) and attempt < 3:
                    delay = 2 ** (attempt + 1)
                    if code == 429:
                        try:
                            delay = min(float(exc.headers.get("Retry-After", delay)), 60.0)
                        except (TypeError, ValueError, AttributeError):
                            pass
                    self._sleep(delay)
                    continue
                raise RuntimeError(f"Miro API {method} {path} failed ({code})") from None
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt < 3:
                    self._sleep(2 ** (attempt + 1))
                    continue
                raise RuntimeError(f"Miro API {method} {path} failed ({type(exc).__name__})") from None
        raise RuntimeError(f"Miro API {method} {path} failed")  # pragma: no cover

    def list_items(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            qs = "?limit=50" + (f"&cursor={urllib.parse.quote(cursor)}" if cursor else "")
            page = self._request("GET", f"/boards/{self.board_enc}/items{qs}")
            items.extend(page.get("data", []))
            cursor = page.get("cursor")
            if not cursor:
                break
        return items

    def get_item(self, item_id: str) -> dict[str, Any]:
        return self._request("GET", f"/boards/{self.board_enc}/items/{item_id}")

    def create_text_item(self, plain_text: str, x: int = 0, y: int = 0) -> dict[str, Any]:
        escaped = html.escape(plain_text, quote=False).replace("\n", "<br>")
        return self._request(
            "POST",
            f"/boards/{self.board_enc}/texts",
            {"data": {"content": escaped}, "position": {"x": x, "y": y}},
        )

    def create_sticky(self, plain_text: str, x: int, y: int, color: str = "light_green") -> dict[str, Any]:
        escaped = html.escape(plain_text, quote=False).replace("\n", "<br>")
        return self._request(
            "POST",
            f"/boards/{self.board_enc}/sticky_notes",
            {"data": {"content": escaped, "shape": "rectangle"}, "style": {"fillColor": color},
             "position": {"x": x, "y": y}, "geometry": {"width": 400}},
        )

    def delete_item(self, item_id: str) -> None:
        self._request("DELETE", f"/boards/{self.board_enc}/items/{item_id}")


def scan_board_transfers(client: MiroClient) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for summary in client.list_items():
        itype = summary.get("type")
        if itype not in {"text", "doc_format"}:
            continue
        item_id = summary["id"]
        content = (summary.get("data") or {}).get("content", "")
        if itype == "doc_format" or not content:
            try:
                detail = client.get_item(item_id)
            except ItemGone:  # deleted while we were scanning (e.g. user still editing)
                continue
            content = (detail.get("data") or {}).get("content", "")
        for parsed in parse_all_bridge_messages(content):
            parsed["miro_item_id"] = item_id
            parsed["miro_type"] = itype
            grouped.setdefault(parsed["id"], []).append(parsed)
    return grouped


MIRO_ITEM_LIMIT = 29500  # Miro rejects/truncates a text item above 30000 chars of HTML


def miro_html_len(plain_text: str) -> int:
    """Length of the HTML Miro stores for this text (newlines become <br>, & < > are escaped)."""
    return len(html.escape(plain_text, quote=False).replace("\n", "<br>"))


def encode_for_miro(
    path: Path, mode: str, chunk_size: int, origin: str | None, key: bytes | None = None
) -> list[dict[str, Any]]:
    """Encode, shrinking the chunk size until every chunk fits one Miro text item."""
    size = chunk_size
    while True:
        chunks = encode_path(path, mode=mode, chunk_size=size, origin=origin, key=key)
        if max(miro_html_len(c["message"]) for c in chunks) <= MIRO_ITEM_LIMIT:
            return chunks
        size = int(size * 0.8)
        if size < 500:
            raise ValueError("Cannot fit chunks into Miro text items")


NOTE_MARKER = "MIRO-BRIDGE-NOTE"
MAC_OUTBOX_MAX_AGE_HOURS = 24


def load_seen(out_dir: Path) -> set[tuple[str, str]]:
    """Load previously landed (sha256, filename) pairs for idempotent pulls."""
    p = out_dir / SEEN_FILENAME
    if not p.exists():
        return set()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return {(str(item[0]).lower(), str(item[1])) for item in raw if isinstance(item, list) and len(item) == 2}
    except Exception:
        return set()


def save_seen(out_dir: Path, seen: set[tuple[str, str]]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / SEEN_FILENAME
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(sorted([list(x) for x in seen]), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def _file_matches(path: Path, sha256_hex: str) -> bool:
    return path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == sha256_hex


def pull_transfers(
    client: Any,
    targets: dict[str, list[dict[str, Any]]],
    out_dir: Path,
    keep: bool = False,
    all_transfers: dict[str, list[dict[str, Any]]] | None = None,
    key: bytes | None = None,
    seen: set[tuple[str, str]] | None = None,
    allow_plaintext: bool = True,
) -> list[tuple[str, Path]]:
    """Decode each transfer; delete a Miro item only once every transfer inside it has verified (sha256)."""
    done: list[tuple[str, Path]] = []
    first_error: Exception | None = None
    for tid, chunks in targets.items():
        first = chunks[0]
        seen_key = (first["sha256"].lower(), Path(first["filename"]).name)
        if seen is not None and seen_key in seen and first["mode"] in {"text", "fernet-gzip"}:
            existing = out_dir / seen_key[1]
            if _file_matches(existing, seen_key[0]):
                done.append((tid, existing))
                continue
        try:
            landed = decode_chunks(chunks, out_dir, key=key, require_encrypted=key is not None and not allow_plaintext)
            done.append((tid, landed))
            if seen is not None:
                seen.add(seen_key)
        except ValueError as exc:
            first_error = first_error or exc
    if not keep:
        ok = {tid for tid, _ in done}
        item_tids: dict[str, set[str]] = {}
        for tid, chunks in (all_transfers or targets).items():
            for c in chunks:
                item_tids.setdefault(c["miro_item_id"], set()).add(tid)
        for item_id, tids in item_tids.items():
            if tids <= ok:
                client.delete_item(item_id)
    if first_error is not None:
        raise first_error
    return done


def prune_mac_outbox(
    client: Any,
    max_age_hours: float = MAC_OUTBOX_MAX_AGE_HOURS,
    now: datetime | None = None,
    side: str = "mac",
) -> list[str]:
    """Delete side-sent chunks and their banner notes once older than max_age_hours."""
    now = now or datetime.now(timezone.utc)
    removed: list[str] = []
    for item in client.list_items():
        content = (item.get("data") or {}).get("content", "")
        if item.get("type") not in {"text", "sticky_note"} or not content:
            continue
        text = clean_miro_html(content)
        parsed = parse_bridge_message(content)
        is_side_chunk = parsed is not None and parsed.get("origin") == side
        is_side_note = NOTE_MARKER in text and (
            f"from={side}" in text or (side == "mac" and "from=" not in text)
        )
        if not (is_side_chunk or is_side_note):
            continue
        created = item.get("createdAt")
        if not created:
            continue
        age = now - datetime.fromisoformat(created.replace("Z", "+00:00"))
        if age.total_seconds() >= max_age_hours * 3600:
            client.delete_item(item["id"])
            removed.append(item["id"])
    return removed


def banner_text(
    transfer_id: str,
    filename: str,
    chunks: int,
    now: datetime | None = None,
    side: str = "mac",
) -> str:
    stamp = (now or datetime.now()).strftime("%Y-%m-%d %H:%M")
    sender = "Mac" if side == "mac" else "Client"
    hint = "下方是文件块，复制到另一端解码。" if side == "mac" else "下方是文件块，Mac 端自动拉取解码。"
    return (
        f"⬇ 来自 {sender} · {filename}\n"
        f"{stamp} · 共 {chunks} 块\n"
        f"{hint}\n"
        f"{MAC_OUTBOX_MAX_AGE_HOURS} 小时后自动清理，也可直接删除。\n"
        f"{NOTE_MARKER} id={transfer_id} from={side}"
    )


def watch_once(
    client: Any,
    out_dir: Path,
    side: str = "mac",
    key: bytes | None = None,
    keep: bool = False,
    incomplete_timeout: float = 300.0,
    seen: set[tuple[str, str]] | None = None,
    first_seen: dict[str, float] | None = None,
    now_ts: float | None = None,
    allow_plaintext: bool = True,
) -> dict[str, Any]:
    """Run one watcher poll cycle: pull complete incoming transfers, flag timed-out incomplete ones."""
    now_val = time.monotonic() if now_ts is None else now_ts
    tracker = first_seen if first_seen is not None else {}
    all_found = scan_board_transfers(client)
    incoming = {t: c for t, c in all_found.items() if transfer_origin(c[0]) != side}

    pulled: list[tuple[str, Path]] = []
    incomplete: list[str] = []
    errors: list[tuple[str, str]] = []

    for tid, chunks in incoming.items():
        expected_total = chunks[0]["chunk_total"]
        present_idxs = {c["chunk_idx"] for c in chunks}
        if len(present_idxs) < expected_total:
            started = tracker.setdefault(tid, now_val)
            if now_val - started >= incomplete_timeout:
                incomplete.append(tid)
            continue
        try:
            done = pull_transfers(
                client,
                {tid: chunks},
                out_dir,
                keep=keep,
                all_transfers=all_found,
                key=key,
                seen=seen,
                allow_plaintext=allow_plaintext,
            )
            pulled.extend(done)
            tracker.pop(tid, None)
        except (ValueError, RuntimeError, OSError, zipfile.BadZipFile) as exc:
            errors.append((tid, str(exc)))

    for tid in list(tracker):
        if tid not in incoming:
            tracker.pop(tid, None)

    return {"pulled": pulled, "incomplete": incomplete, "errors": errors}


def watch_cycle(
    client: Any,
    out_dir: Path,
    side: str,
    key: bytes | None,
    keep: bool,
    incomplete_timeout: float,
    seen: set[tuple[str, str]],
    first_seen: dict[str, float],
    allow_plaintext: bool = True,
) -> dict[str, Any]:
    """One watch poll: pull, remember what landed, and report on stdout/stderr."""
    res = watch_once(
        client,
        out_dir,
        side=side,
        key=key,
        keep=keep,
        incomplete_timeout=incomplete_timeout,
        seen=seen,
        first_seen=first_seen,
        allow_plaintext=allow_plaintext,
    )
    if res["pulled"]:
        save_seen(out_dir, seen)
        for tid, out_path in res["pulled"]:
            print(f"Pulled {tid} -> {out_path}")
    for tid in res["incomplete"]:
        print(f"Incomplete transfer {tid} (waiting > {incomplete_timeout}s)", file=sys.stderr)
    for tid, msg in res["errors"]:
        print(f"Error on {tid}: {msg}", file=sys.stderr)
    return res


def watch_loop(
    cycle: Any, interval: float, once: bool = False, sleep: Any = time.sleep, max_cycles: int | None = None
) -> int:
    """Run cycle() forever; a failing cycle is reported and retried with backoff (max 300 s)."""
    failures = 0
    count = 0
    while True:
        try:
            res = cycle()
            failures = 0
            rc = 1 if res["errors"] else 0
        except Exception as exc:
            failures += 1
            print(f"watch cycle failed ({type(exc).__name__}): {exc}", file=sys.stderr)
            rc = 1
        count += 1
        if once or (max_cycles is not None and count >= max_cycles):
            return rc
        sleep(min(interval * 2**failures, 300))


_SERVE_HTML = r"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Miro Bridge</title>
<style>
  body{margin:0;background:#0f172a;color:#f8fafc;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif;padding:24px}
  .wrap{max-width:980px;margin:0 auto} h1{font-size:20px;margin:0 0 6px} .sub{color:#94a3b8;font-size:13px;margin-bottom:18px}
  .card{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:18px;margin-bottom:16px}
  .card h2{font-size:15px;margin:0 0 10px}
  button{background:#38bdf8;color:#0f172a;border:none;border-radius:8px;padding:6px 12px;font-weight:600;cursor:pointer}
  button.sec{background:#334155;color:#f8fafc} button:disabled{opacity:.5;cursor:default}
  .row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
  .mono{font-family:ui-monospace,Menlo,monospace;font-size:12px;color:#94a3b8}
  .status{margin-top:10px;font-size:13px} .ok{color:#22c55e} .err{color:#ef4444}
  #drop{border:2px dashed #475569;border-radius:12px;padding:26px;text-align:center;color:#94a3b8;cursor:pointer}
  #drop.over{border-color:#38bdf8;color:#f8fafc;background:#0f172a}
  table{width:100%;border-collapse:collapse;font-size:13px} th,td{text-align:left;padding:7px 8px;border-bottom:1px solid #334155;vertical-align:middle}
  th{color:#94a3b8;font-weight:600} td.n{white-space:nowrap}
  .tag{display:inline-block;border-radius:6px;padding:1px 7px;font-size:12px;font-weight:600}
  .in{background:#0c4a6e;color:#7dd3fc} .out{background:#4c1d95;color:#c4b5fd}
  pre{background:#0f172a;border:1px solid #334155;border-radius:8px;padding:10px;max-height:220px;overflow:auto;font-size:12px;color:#cbd5e1;margin:8px 0 0;white-space:pre-wrap}
  .kv{display:grid;grid-template-columns:max-content 1fr;gap:4px 14px;font-size:13px} .kv span:nth-child(odd){color:#94a3b8}
  .dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px;background:#64748b} .dot.on{background:#22c55e} .dot.bad{background:#ef4444}
</style></head><body><div class="wrap">
  <h1>Miro Bridge</h1>
  <div class="sub">Mac 端 · 与另一台电脑加密互传 · 收到的文件落在 <code id="out">...</code></div>

  <div class="card">
    <h2>加密密码</h2>
    <div id="pass-state" class="status" style="margin:0 0 8px">读取中…</div>
    <form id="pass-form" autocomplete="off" style="display:flex;gap:8px;flex-wrap:wrap">
      <input id="pass-input" type="password" autocomplete="new-password" spellcheck="false" placeholder="输入密码（至少 4 位，两边输一样的即可）" style="flex:1;min-width:240px;background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:8px;padding:6px 10px">
      <button id="pass-toggle" type="button" class="sec">显示</button>
      <button id="pass-save" type="submit">保存密码</button>
    </form>
    <div id="pass-status" class="status"></div>
  </div>

  <div class="card">
    <h2>发送到另一端（生成单个加密 .md，可上传 Milanote 等）</h2>
    <div id="drop">把文件拖到这里，或点击选择文件 → 自动生成单个加密 .md 下载（不再同步到 Miro）</div>
    <input id="file" type="file" multiple style="display:none">
    <div id="push-status" class="status"></div>
  </div>

  <div class="card">
    <div class="row" style="justify-content:space-between"><h2 style="margin:0">传输历史</h2>
      <div class="row"><span class="mono" id="last-sync"></span><button class="sec" onclick="refreshAll()">刷新</button><button onclick="pullNow()">立即拉取</button></div></div>
    <div id="pull-status" class="status"></div>
    <div id="history"></div>
  </div>

  <div class="card">
    <h2>服务状态</h2>
    <div class="kv" id="svc"></div>
    <pre id="logs">（暂无日志）</pre>
  </div>

  <div class="card">
    <h2>板上现有传输</h2>
    <div id="list" class="mono">…</div>
  </div>
</div>
<script>
let timer = null, busy = false;
const TOKEN = (location.hash.match(/[#&]t=([^&]+)/) || [])[1] || '';
function api(path, opts){
  opts = opts || {};
  opts.headers = Object.assign({'X-Bridge-Token': TOKEN}, opts.headers || {});
  return fetch(path, opts);
}
function esc(s){ return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function human(n){ if(n==null) return ''; const u=['B','KB','MB','GB']; let i=0; while(n>=1024&&i<3){n/=1024;i++;} return (i?n.toFixed(1):n)+' '+u[i]; }
function fmtTime(t){ const d=new Date(t); return isNaN(d)?t:d.toLocaleString('zh-CN',{hour12:false}); }
async function getJson(path){ const r = await api(path); const d = await r.json(); if(!r.ok) throw new Error(d.error || ('HTTP ' + r.status)); return d; }

function renderHistory(d){
  const el = document.getElementById('history');
  if(!d.items.length){ el.innerHTML = '<div class="mono">还没有传输记录。</div>'; return; }
  el.innerHTML = '<table><tr><th>时间</th><th>方向</th><th>文件名</th><th>大小</th><th>sha256</th><th>传输 ID</th><th></th></tr>' +
    d.items.map(t => `<tr><td class="n">${esc(fmtTime(t.time))}</td>
      <td><span class="tag ${t.dir==='in'?'in':'out'}">${t.dir==='in'?'收到':'已发出'}</span></td>
      <td>${esc(t.filename)}</td><td class="n">${esc(human(t.size))}</td>
      <td class="mono" title="${esc(t.sha256)}">${esc((t.sha256||'').slice(0,12))}</td><td class="mono">${esc(t.id)}</td>
      <td class="n">${t.exists ? `<button class="sec" onclick="download('${esc(t.dir)}','${esc(t.id)}','${esc(t.filename).replace(/'/g,'')}')">下载</button> <button class="sec" onclick="reveal('${esc(t.dir)}','${esc(t.id)}')">打开位置</button>` : '<span class="mono">文件已不在</span>'}</td></tr>`).join('') + '</table>';
}
function renderPass(s){
  const d = s.decrypt || {status:'none'};
  const fp = s.fingerprint ? '<strong>' + esc(s.fingerprint) + '</strong>' : '';
  const cred = s.encrypted ? ('已设置密码 · 校验码 ' + fp + '（与另一端网页一致即必通）') : '尚未设置密码（请先在下方设置至少 4 位密码）';
  const dec = d.status === 'ok' ? '<span class="ok">最近一次解密成功 ' + esc(fmtTime(d.time)) + '</span>'
    : (d.status === 'failed' ? '<span class="err">最近一次解密失败（密码与另一端不一致？）' + esc(fmtTime(d.time)) + '</span>' : '');
  document.getElementById('pass-state').innerHTML = '<i class="dot ' + (s.encrypted ? 'on' : 'bad') + '"></i>' + cred + (dec ? ' · ' + dec : '');
}
document.getElementById('pass-toggle').addEventListener('click', () => {
  const inp = document.getElementById('pass-input'), btn = document.getElementById('pass-toggle');
  const hidden = inp.type === 'password';
  inp.type = hidden ? 'text' : 'password';
  btn.textContent = hidden ? '隐藏' : '显示';
});
document.addEventListener('submit', async ev => {
  if(ev.target.id !== 'pass-form') return;
  ev.preventDefault();
  const inp = document.getElementById('pass-input'), st = document.getElementById('pass-status'), btn = document.getElementById('pass-save');
  const v = inp.value;
  if(v.trim().length < 4){ st.className = 'status err'; st.textContent = '密码至少 4 个字符'; return; }
  btn.disabled = true; st.className = 'status'; st.textContent = '保存中…';
  try{
    const r = await api('/api/passphrase', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({passphrase: v})});
    const d = await r.json().catch(() => ({}));
    if(!r.ok){ st.className = 'status err'; st.textContent = d.error || ('HTTP ' + r.status); }
    else { inp.value = ''; st.className = 'status ok'; st.textContent = '已保存！校验码 ' + (d.fingerprint || '') + '（另一端输入同样密码后会显示相同校验码）。立即拉取：收到 ' + d.pulled + ' 个' + (d.errors ? '，' + d.errors + ' 个出错（见下方服务状态）' : '') + '。'; }
  }catch(e){ st.className = 'status err'; st.textContent = '保存失败: ' + (e && e.message ? e.message : e); }
  btn.disabled = false; refreshAll();
});
function renderService(s, logs){
  renderPass(s);
  document.getElementById('out').textContent = s.out_dir;
  const ok = s.watching && !s.last_error;
  document.getElementById('svc').innerHTML =
    `<span>自动拉取</span><span><i class="dot ${ok?'on':(s.last_error?'bad':'')}"></i>${s.watching ? '运行中，每 '+s.interval+' 秒' : '未开启'}</span>` +
    `<span>最近一次轮询</span><span>${s.last_poll ? esc(fmtTime(s.last_poll)) : '—'}</span>` +
    `<span>最近错误</span><span class="${s.last_error?'err':''}">${s.last_error ? esc(s.last_error) : '无'}</span>` +
    `<span>轮询次数</span><span>${s.polls}</span>` +
    `<span>加密</span><span>${s.encrypted ? 'Fernet 端到端加密（校验码 ' + esc(s.fingerprint) + '）' : '未设置密码'}</span>` +
    `<span>拉取后</span><span>${s.keep ? '保留板上的项（不删除）' : '从板上删除已拉取的项'}</span>` +
    `<span>本端</span><span>${esc(s.side)}</span>` +
    (s.calendar ? `<span>日历同步</span><span>${s.calendar.last ? (s.calendar.last.ok ? '<i class="dot on"></i>' + esc(s.calendar.last.file) + ' 已写入「' + esc(s.calendar.calendar) + '」（新增 ' + s.calendar.last.created + '，替换 ' + s.calendar.last.deleted + '）' : '<i class="dot bad"></i><span class="err">' + esc(s.calendar.last.file) + ' 失败: ' + esc(s.calendar.last.error) + '</span>') : '等待 calendar_export_*.json（写入「' + esc(s.calendar.calendar) + '」）'}</span>` : '');
  const pre = document.getElementById('logs');
  const stick = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 8;
  pre.textContent = logs.lines.length ? logs.lines.join('\n') : '（暂无日志）';
  if(stick) pre.scrollTop = pre.scrollHeight;
}
function renderBoard(d){
  const el = document.getElementById('list');
  if(!d.transfers.length){ el.textContent = '板上没有传输。'; return; }
  el.innerHTML = d.transfers.map(t => `<div style="padding:3px 0"><strong style="color:#f8fafc">${esc(t.filename)}</strong> [${esc(t.direction)}] ${t.chunks}/${t.total} · ${esc(t.mode)} · ${esc(t.id)}</div>`).join('');
}
async function refreshAll(){
  try{
    const [h, s, l, b] = await Promise.all([getJson('/api/history'), getJson('/api/service'), getJson('/api/logs'), getJson('/api/status')]);
    renderHistory(h); renderService(s, l); renderBoard(b);
    document.getElementById('last-sync').textContent = '刷新于 ' + new Date().toLocaleTimeString('zh-CN',{hour12:false});
  }catch(e){
    const st = document.getElementById('pull-status'); st.className = 'status err'; st.textContent = '刷新失败: ' + (e && e.message ? e.message : e);
  }
}
async function download(dir, id, name){
  const r = await api('/api/download?dir=' + dir + '&id=' + encodeURIComponent(id));
  if(!r.ok){ const d = await r.json().catch(() => ({})); alert(d.error || '下载失败'); return; }
  const url = URL.createObjectURL(await r.blob()); const a = document.createElement('a');
  a.href = url; a.download = name; document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(url), 5000);
}
async function reveal(dir, id){
  const r = await api('/api/reveal?dir=' + dir + '&id=' + encodeURIComponent(id), {method:'POST'});
  if(!r.ok){ const d = await r.json().catch(() => ({})); alert(d.error || '打开失败'); }
}
async function pushFiles(files){
  const st = document.getElementById('push-status');
  if(busy) return; busy = true;
  try{
    for(const f of files){
      st.className = 'status'; st.textContent = '正在加密打包 ' + f.name + ' …';
      const r = await api('/api/push', {method:'POST', headers:{'X-Filename': encodeURIComponent(f.name)}, body: await f.arrayBuffer()});
      if(!r.ok){
        const d = await r.json().catch(() => ({}));
        st.className = 'status err'; st.textContent = f.name + ' 打包失败: ' + (d.error || r.status);
        return;
      }
      const hdrName = r.headers.get('X-Bridge-Filename');
      const mdName = hdrName ? decodeURIComponent(hdrName) : (f.name + '.md');
      const url = URL.createObjectURL(await r.blob());
      const a = document.createElement('a');
      a.href = url; a.download = mdName; document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
      st.className = 'status ok'; st.textContent = f.name + ' 已加密打包为 ' + mdName + '（直接拖进 Milanote 即可）';
    }
  }catch(e){
    st.className = 'status err'; st.textContent = '打包失败: ' + (e && e.message ? e.message : e);
  }finally{ busy = false; await refreshAll(); }
}
async function pullNow(){
  const st = document.getElementById('pull-status'); st.className = 'status'; st.textContent = '拉取中…';
  try{
    const r = await api('/api/pull', {method:'POST'}); const d = await r.json();
    if(!r.ok){ st.className = 'status err'; st.textContent = d.error || '拉取失败'; }
    else if(d.errors && d.errors.length){ st.className = 'status err'; st.textContent = d.errors.map(x => x[0] + ': ' + x[1]).join('; '); }
    else { st.className = 'status ok'; st.textContent = '已检查，共 ' + d.pulled.length + ' 个收到的文件'; }
  }catch(e){ st.className = 'status err'; st.textContent = '拉取失败: ' + (e && e.message ? e.message : e); }
  await refreshAll();
}
const drop = document.getElementById('drop'), fileIn = document.getElementById('file');
drop.addEventListener('click', () => fileIn.click());
fileIn.addEventListener('change', () => { if(fileIn.files.length) pushFiles(Array.from(fileIn.files)); fileIn.value = ''; });
['dragenter','dragover'].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.add('over'); }));
['dragleave','drop'].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.remove('over'); }));
drop.addEventListener('drop', e => { if(e.dataTransfer.files.length) pushFiles(Array.from(e.dataTransfer.files)); });
refreshAll(); timer = setInterval(refreshAll, 5000);
</script></body></html>
"""


def _require_crypto_if_key(key: bytes | None) -> None:
    if key is None:
        return
    try:
        import cryptography.fernet  # noqa: F401
    except ImportError:
        raise SystemExit("BRIDGE_KEY is set but the `cryptography` package is missing (pip install cryptography)") from None


def _require_key_or_plaintext(key: bytes | None, allow_plaintext: bool) -> None:
    return


def _push_to_board(
    client: Any, path: Path, mode: str, chunk_size: int, side: str, key: bytes | None, allow_plaintext: bool = True
) -> dict[str, Any]:
    _require_key_or_plaintext(key, allow_plaintext)
    chosen = mode
    if chosen == "auto" and key is not None:
        chosen = "fernet"
    prune_mac_outbox(client, side=side)
    chunks = encode_for_miro(path, chosen, chunk_size, side, key=key)
    created_ids: list[str] = []  # chunk items
    everything: list[str] = []  # chunk items + banner note, for rollback
    try:
        note = client.create_sticky(banner_text(chunks[0]["id"], chunks[0]["filename"], len(chunks), side=side), x=0, y=-320)
        everything.append(str(note.get("id")))
        for idx, c in enumerate(chunks):
            resp = client.create_text_item(c["message"], x=idx * 450, y=0)
            created_ids.append(str(resp.get("id")))
            everything.append(str(resp.get("id")))
            if parse_bridge_message((resp.get("data") or {}).get("content", "")) is None:
                raise RuntimeError("Miro truncated a chunk (item too long). Nothing left on board; use a smaller --chunk-size.")
    except BaseException:
        for iid in everything:
            try:
                client.delete_item(iid)
            except Exception:
                pass
        raise
    return {"id": chunks[0]["id"], "chunks": len(chunks), "items": created_ids, "mode": chunks[0]["mode"]}


HISTORY_DIRNAME = ".miro_bridge"  # inside the landing dir: history.jsonl + sent/<id>/<file>
HISTORY_FILENAME = "history.jsonl"


def _state_dir(out_dir: Path) -> Path:
    return out_dir / HISTORY_DIRNAME


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def load_history(out_dir: Path) -> list[dict[str, Any]]:
    """History entries, oldest first. Unreadable lines are skipped."""
    path = _state_dir(out_dir) / HISTORY_FILENAME
    items: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return items
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("dir") in ("in", "out") and entry.get("id"):
            items.append(entry)
    return items


def record_history(out_dir: Path, entry: dict[str, Any]) -> bool:
    """Append one entry unless (dir, id) is already recorded. Returns True when it was new."""
    if any(e["dir"] == entry["dir"] and e["id"] == entry["id"] for e in load_history(out_dir)):
        return False
    state = _state_dir(out_dir)
    state.mkdir(parents=True, exist_ok=True)
    with (state / HISTORY_FILENAME).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return True


def record_incoming(out_dir: Path, tid: str, landed: Path) -> bool:
    """Record a transfer that landed in out_dir (file, or folder for zip transfers)."""
    try:
        rel = str(landed.resolve().relative_to(out_dir.resolve()))
    except ValueError:
        rel = landed.name
    if landed.is_file():
        size, digest = landed.stat().st_size, _sha256_of(landed)
    else:
        size = sum(f.stat().st_size for f in landed.rglob("*") if f.is_file()) if landed.is_dir() else 0
        digest = ""
    return record_history(out_dir, {"time": _utc_now_iso(), "dir": "in", "id": tid, "filename": landed.name,
                                    "size": size, "sha256": digest, "path": rel})


def record_outgoing(out_dir: Path, tid: str, filename: str, data: bytes) -> bool:
    """Record a push and keep a copy of what was sent (inside the state dir)."""
    rel = Path("sent") / tid / filename
    target = _state_dir(out_dir) / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return record_history(out_dir, {"time": _utc_now_iso(), "dir": "out", "id": tid, "filename": filename,
                                    "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "path": str(rel)})


def history_file_path(out_dir: Path, entry: dict[str, Any]) -> Path | None:
    """Absolute path of an entry's file, or None when it is missing or points outside its base folder."""
    base = (out_dir if entry["dir"] == "in" else _state_dir(out_dir)).resolve()
    try:
        target = (base / str(entry.get("path", ""))).resolve()
    except (OSError, ValueError):
        return None
    if base not in target.parents or not target.is_file():
        return None
    return target


def _reveal_in_finder(path: Path) -> None:
    subprocess.run(["open", "-R", str(path)], check=True, timeout=10)


def tail_lines(path: Path | None, count: int = 80) -> list[str]:
    if path is None:
        return []
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 64 * 1024))
            data = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    return data.splitlines()[-count:]


def board_status_payload(client: Any, side: str, out_dir: Path, encrypted: bool) -> dict[str, Any]:
    """Build the JSON status payload for the local serve UI."""
    found = scan_board_transfers(client)
    items = []
    for tid, chunks in found.items():
        f = chunks[0]
        origin = transfer_origin(f)
        items.append({
            "id": tid,
            "filename": f["filename"],
            "mode": f["mode"],
            "chunks": len(chunks),
            "total": f["chunk_total"],
            "incoming": origin != side,
            "complete": len({c["chunk_idx"] for c in chunks}) >= f["chunk_total"],
            "direction": f"{origin}→{'client' if origin == 'mac' else 'mac'}",
        })
    return {"side": side, "encrypted": encrypted, "out_dir": str(out_dir), "transfers": items}


def make_server(
    client: Any,
    out_dir: Path,
    side: str,
    key: bytes | None,
    port: int = 8777,
    allow_plaintext: bool = True,
    token: str | None = None,
    keep: bool = False,
    allow_hosts: tuple[str, ...] = (),
    log_file: Path | None = None,
    calendar_importer: Any = None,
    env_path: Path | None = None,
) -> http.server.ThreadingHTTPServer:
    """Build (not start) the loopback-only web UI server. httpd.bridge_token holds the session token.

    allow_hosts: extra Host header values (e.g. a tailscale-serve name:port). A request for one of them is
    trusted only when tailscale-serve vouches for the caller with a Tailscale-User-Login header (no token needed).
    httpd.poll_once() runs one locked pull cycle; serve_local_ui calls it on a timer so one process does both jobs.
    """
    import tempfile

    _require_key_or_plaintext(key, allow_plaintext)
    session_token = token or secrets.token_urlsafe(24)
    seen = load_seen(out_dir)
    lock = threading.Lock()
    first_seen: dict[str, float] = {}
    svc: dict[str, Any] = {"watching": False, "interval": None, "last_poll": None, "last_error": None, "polls": 0}
    extra_hosts = frozenset(allow_hosts)
    key_box: list[bytes | None] = [key]  # the live key; replaced when a passphrase is saved from the page
    svc["decrypt"] = {"status": "none", "time": None}
    env_file = env_path or DEFAULT_ENV_PATH

    def poll_once() -> dict[str, Any]:
        with lock:
            svc["polls"] += 1
            svc["last_poll"] = _utc_now_iso()
            try:
                res = watch_once(client, out_dir, side=side, key=key_box[0], keep=keep, seen=seen,
                                 first_seen=first_seen, allow_plaintext=allow_plaintext)
            except Exception as exc:
                svc["last_error"] = f"{type(exc).__name__}: {exc}"
                raise
            save_seen(out_dir, seen)
            for tid, landed in res["pulled"]:
                if record_incoming(out_dir, tid, landed):
                    print(f"Pulled {tid} -> {landed}", flush=True)
            for tid, msg in res["errors"]:
                print(f"Error on {tid}: {msg}", file=sys.stderr, flush=True)
            if any("Decryption failed" in m for _, m in res["errors"]):
                svc["decrypt"] = {"status": "failed", "time": _utc_now_iso()}
            elif res["pulled"]:
                svc["decrypt"] = {"status": "ok", "time": _utc_now_iso()}
            if calendar_importer is not None:
                calendar_importer.offer(list(res["pulled"]))  # background thread; never blocks the pull loop
            svc["last_error"] = "; ".join(f"{t}: {m}" for t, m in res["errors"]) or None
            return res

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # quiet, never log secrets
            return

        def _check_origin(self) -> bool:
            real_port = self.server.server_address[1]
            host = self.headers.get("Host", "")
            if host not in (f"127.0.0.1:{real_port}", f"localhost:{real_port}") and host not in extra_hosts:
                self.send_error(403, "Forbidden Host")
                return False
            origin = self.headers.get("Origin", "")
            good_origins = {f"http://127.0.0.1:{real_port}", f"http://localhost:{real_port}"}
            good_origins |= {f"https://{h}" for h in extra_hosts}
            if origin and origin not in good_origins:
                self.send_error(403, "Forbidden Origin")
                return False
            return True

        def _check_token(self) -> bool:
            if self.headers.get("Host", "") in extra_hosts:
                # Only tailscale-serve sets Tailscale-User-Login; it is the tailnet's proof of who is calling.
                if self.headers.get("Tailscale-User-Login"):
                    return True
                self.send_error(403, "Forbidden: not a tailnet user")
                return False
            supplied = self.headers.get("X-Bridge-Token", "")
            if not hmac.compare_digest(supplied.encode("utf-8"), session_token.encode("utf-8")):
                self.send_error(403, "Forbidden Token")
                return False
            return True

        def _json(self, code: int, obj: dict[str, Any]) -> None:
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if code >= 400:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if not self._check_origin():
                return
            if self.path == "/":
                body = _SERVE_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            parts = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(parts.query)
            if parts.path == "/api/status":
                if not self._check_token():
                    return
                try:
                    self._json(200, board_status_payload(client, side, out_dir, key_box[0] is not None))
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if parts.path == "/api/history":
                if not self._check_token():
                    return
                items = []
                for e in reversed(load_history(out_dir)):
                    items.append({**e, "exists": history_file_path(out_dir, e) is not None})
                self._json(200, {"items": items[:300]})
                return
            if parts.path == "/api/service":
                if not self._check_token():
                    return
                cal_info = calendar_importer.summary() if calendar_importer is not None else None
                self._json(200, {**svc, "calendar": cal_info, "side": side, "encrypted": key_box[0] is not None, "fingerprint": key_fingerprint(key_box[0]), "credential": credential_kind(env_file), "out_dir": str(out_dir), "keep": keep})
                return
            if parts.path == "/api/logs":
                if not self._check_token():
                    return
                self._json(200, {"lines": tail_lines(log_file)})
                return
            if parts.path == "/api/download":
                if not self._check_token():
                    return
                target = self._history_target(query)
                if target is None:
                    self._json(404, {"error": "file not found"})
                    return
                body = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(target.name))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(404)

        def _history_target(self, query: dict[str, list[str]]) -> Path | None:
            """Look the file up by (dir, id) in the history; the request never supplies a path."""
            direction = (query.get("dir") or [""])[0]
            tid = (query.get("id") or [""])[0]
            for e in reversed(load_history(out_dir)):
                if e["dir"] == direction and e["id"] == tid:
                    return history_file_path(out_dir, e)
            return None

        def do_POST(self) -> None:
            if not self._check_origin():
                return
            post_path = urllib.parse.urlsplit(self.path).path
            if post_path in ("/api/pull", "/api/push", "/api/reveal", "/api/passphrase") and not self._check_token():
                return
            if post_path == "/api/pull":
                try:
                    res = poll_once()
                    self._json(200, {"pulled": [str(p) for _, p in res["pulled"]], "errors": res["errors"]})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if post_path == "/api/passphrase":
                try:
                    length = int(self.headers.get("Content-Length", "-1"))
                except ValueError:
                    length = -1
                if not 0 < length <= 4096:
                    self._json(400, {"error": "请求大小不对"})
                    return
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    phrase = body.get("passphrase") if isinstance(body, dict) else None
                    normalize_passphrase(phrase)
                except ValueError as exc:  # message never contains the value
                    self._json(400, {"error": str(exc) if "密码" in str(exc) else "请求格式不对"})
                    return
                try:
                    new_key = save_passphrase(env_file, phrase)
                except OSError as exc:
                    self._json(500, {"error": f"写入 bridge.env 失败: {type(exc).__name__}"})
                    return
                with lock:
                    key_box[0] = new_key
                    svc["decrypt"] = {"status": "none", "time": None}
                print("Passphrase saved from web UI; key reloaded", flush=True)
                fp = key_fingerprint(new_key)
                try:
                    res = poll_once()
                    self._json(200, {"ok": True, "fingerprint": fp, "pulled": len(res["pulled"]), "errors": len(res["errors"])})
                except Exception as exc:
                    self._json(200, {"ok": True, "fingerprint": fp, "pulled": 0, "errors": 1, "note": f"密码已保存，但拉取失败: {type(exc).__name__}"})
                return
            if post_path == "/api/reveal":
                target = self._history_target(urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query))
                if target is None:
                    self._json(404, {"error": "file not found"})
                    return
                try:
                    _reveal_in_finder(target)
                    self._json(200, {"ok": True})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if post_path == "/api/push":
                raw_len = self.headers.get("Content-Length")
                if raw_len is None:
                    self._json(411, {"error": "Content-Length required"})
                    return
                try:
                    length = int(raw_len)
                except ValueError:
                    length = -1
                if length < 0:
                    self._json(400, {"error": "Bad Content-Length"})
                    return
                if length > MAX_UPLOAD_BYTES:
                    self._json(413, {"error": f"Upload too large (max {MAX_UPLOAD_BYTES // (1024 * 1024)} MB)"})
                    return
                try:
                    raw_name = urllib.parse.unquote(self.headers.get("X-Filename", "upload.bin"))
                    fname = Path(raw_name).name or "upload.bin"
                    data = self.rfile.read(length)
                    with lock, tempfile.TemporaryDirectory() as tmp:
                        if key_box[0] is None:
                            self._json(400, {"error": "请先在页面顶部设置密码后再打包"})
                            return
                        src = Path(tmp) / fname
                        src.write_bytes(data)
                        chunks = encode_path(src, mode="fernet-gzip", chunk_size=10**9, origin=side, key=key_box[0])
                        tid = chunks[0]["id"]
                        record_outgoing(out_dir, tid, fname, data)
                        md_name = f"{fname}.{tid}.md"
                        md_bytes = (chunks[0]["message"] + "\n").encode("utf-8")
                    quoted_name = urllib.parse.quote(md_name)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/markdown; charset=utf-8")
                    self.send_header("Content-Length", str(len(md_bytes)))
                    self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quoted_name)
                    self.send_header("X-Bridge-Id", tid)
                    self.send_header("X-Bridge-Filename", quoted_name)
                    self.end_headers()
                    self.wfile.write(md_bytes)
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            self.send_error(404)

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.bridge_token = session_token  # type: ignore[attr-defined]
    httpd.poll_once = poll_once  # type: ignore[attr-defined]
    httpd.bridge_state = svc  # type: ignore[attr-defined]
    return httpd


def serve_local_ui(
    client: Any,
    out_dir: Path,
    side: str,
    key: bytes | None,
    port: int = 8777,
    open_browser: bool = True,
    allow_plaintext: bool = True,
    watch_interval: float = 0.0,
    keep: bool = False,
    allow_hosts: tuple[str, ...] = (),
    log_file: Path | None = None,
    calendar_importer: Any = None,
    env_path: Path | None = None,
) -> None:
    """Serve a loopback-only web UI for encrypted push/pull; with watch_interval > 0 it also auto-pulls."""
    httpd = make_server(client, out_dir, side, key, port=port, allow_plaintext=allow_plaintext,
                        keep=keep, allow_hosts=allow_hosts, log_file=log_file,
                        calendar_importer=calendar_importer, env_path=env_path)
    token = httpd.bridge_token  # type: ignore[attr-defined]
    url = f"http://127.0.0.1:{httpd.server_address[1]}/#t={token}"
    print(f"Miro Bridge UI listening on {url} (side={side}, encrypted={key is not None}, "
          f"auto-pull={'every %gs' % watch_interval if watch_interval > 0 else 'off'}, keep={keep})", flush=True)
    if watch_interval > 0:
        httpd.bridge_state.update(watching=True, interval=watch_interval)  # type: ignore[attr-defined]
        threading.Thread(
            target=watch_loop,
            args=(httpd.poll_once, watch_interval),  # type: ignore[attr-defined]
            daemon=True,
            name="miro-bridge-autopull",
        ).start()
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        httpd.server_close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Encrypted file bridge via Miro board + offline single-file HTML webapp.")
    parser.add_argument("--board", default=None, help="Miro board ID (default from MIRO_BOARD_ID)")
    parser.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_PATH, help="Path to Miro token file")
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_PATH, help="Path to bridge.env file")
    parser.add_argument("--side", choices=VALID_SIDES, default=None, help="Which side is running (mac or client)")
    parser.add_argument("--allow-plaintext", action="store_true", help="Allow unencrypted push, and accept plaintext transfers even when BRIDGE_KEY is set")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_kg = sub.add_parser("keygen", help="Generate a shared Fernet BRIDGE_KEY into bridge.env (0600)")
    p_kg.add_argument("--force", action="store_true", help="Overwrite an existing BRIDGE_KEY")
    p_kg.add_argument("--show", action="store_true", help="Print the generated key to stdout for out-of-band copy")

    p_enc = sub.add_parser("encode", help="Encode a local file/dir into .md chunk file(s)")
    p_enc.add_argument("path", type=Path)
    p_enc.add_argument("--out", type=Path, required=True, help="Output directory for .md chunk file(s)")
    p_enc.add_argument("--mode", choices=["auto", "fernet", "fernet-gzip", "fernet-zip", "text", "zip-base64"], default="auto")
    p_enc.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE)

    p_dec = sub.add_parser("decode", help="Decode local .md chunk file(s) back to original file(s)")
    p_dec.add_argument("inputs", nargs="+", type=Path)
    p_dec.add_argument("--out", type=Path, required=True)

    sub.add_parser("list", help="List MIRO-BRIDGE-V1 transfers on the Miro board")

    p_pull = sub.add_parser("pull", help="Pull and decode incoming transfer(s) from the Miro board")
    p_pull.add_argument("--out", type=Path, required=True)
    p_pull.add_argument("--id", dest="transfer_id", help="Specific 8-char transfer ID to pull")
    p_pull.add_argument("--keep", action="store_true", help="Do not delete pulled items from the board")

    p_push = sub.add_parser("push", help="Encrypt (when BRIDGE_KEY is set), encode, and push to the Miro board")
    p_push.add_argument("path", type=Path)
    p_push.add_argument("--mode", choices=["auto", "fernet", "fernet-gzip", "fernet-zip", "text", "zip-base64"], default="auto")
    p_push.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE)

    p_watch = sub.add_parser("watch", help="Poll the Miro board and auto-pull/decrypt incoming transfers")
    p_watch.add_argument("--out", type=Path, required=True)
    p_watch.add_argument("--interval", type=float, default=15.0, help="Poll interval in seconds")
    p_watch.add_argument("--incomplete-timeout", type=float, default=300.0, help="Seconds before reporting incomplete transfer")
    p_watch.add_argument("--keep", action="store_true", help="Do not delete pulled items from the board")
    p_watch.add_argument("--once", action="store_true", help="Run a single poll cycle and exit")

    p_srv = sub.add_parser("serve", help="Start a loopback-only local web UI for encrypted push/pull")
    p_srv.add_argument("--out", type=Path, required=True)
    p_srv.add_argument("--port", type=int, default=8777)
    p_srv.add_argument("--no-browser", action="store_true")
    p_srv.add_argument("--watch-interval", type=float, default=0.0, help="Also auto-pull every N seconds (0 = off)")
    p_srv.add_argument("--keep", action="store_true", help="Do not delete pulled items from the board")
    p_srv.add_argument("--allow-host", action="append", default=[], help="Extra Host header (tailscale serve name:port) trusted via Tailscale-User-Login")
    p_srv.add_argument("--calendar", default=None, metavar="NAME", help="Import calendar_export_YYYYMMDD.json files into this Apple Calendar (needs --calendar-helper)")
    p_srv.add_argument("--calendar-helper", type=Path, default=None, help="Path of the compiled cal_sync helper")
    p_srv.add_argument("--log-file", type=Path, default=None, help="Log file whose tail the UI shows")

    p_prune = sub.add_parser("prune", help="Delete this side's sent items older than --hours from the board")
    p_prune.add_argument("--hours", type=float, default=MAC_OUTBOX_MAX_AGE_HOURS)

    p_del = sub.add_parser("delete", help="Delete item(s) from the Miro board by item ID")
    p_del.add_argument("item_ids", nargs="+")

    args = parser.parse_args()
    env_path = args.env_file

    if args.cmd == "keygen":
        new_key = generate_bridge_key(env_path, force=args.force)
        print(f"Wrote BRIDGE_KEY to {env_path} (chmod 600).")
        if args.show:
            print(f"BRIDGE_KEY={new_key.decode('ascii')}")
        return 0

    key = load_bridge_key(env_path)
    _require_crypto_if_key(key)
    side = load_side(args.side, env_path)
    allow_plain = True

    if args.cmd == "encode":
        _require_key_or_plaintext(key, allow_plain)
        chosen = "fernet" if (args.mode == "auto" and key is not None) else args.mode
        chunks = encode_path(args.path, mode=chosen, chunk_size=args.chunk_size, origin=side, key=key)
        args.out.mkdir(parents=True, exist_ok=True)
        for c in chunks:
            fname = f"{c['filename']}.{c['id']}.part{c['chunk_idx']}of{c['chunk_total']}.md"
            dest = args.out / fname
            dest.write_text(c["message"] + "\n", encoding="utf-8")
            print(dest)
        return 0

    if args.cmd == "decode":
        parsed_list: list[dict[str, Any]] = []
        for inp in args.inputs:
            parsed = parse_bridge_message(inp.read_text(encoding="utf-8"))
            if parsed is None:
                raise SystemExit(f"Not a valid MIRO-BRIDGE-V1 file: {inp}")
            parsed_list.append(parsed)
        by_id: dict[str, list[dict[str, Any]]] = {}
        for p in parsed_list:
            by_id.setdefault(p["id"], []).append(p)
        for tid, group in by_id.items():
            out_path = decode_chunks(group, args.out, key=key, require_encrypted=key is not None and not allow_plain)
            print(f"Decoded {tid} -> {out_path}")
        return 0

    board_id = load_board_id(args.board, env_path)
    client = MiroClient(board_id, load_token(args.token_file, env_path))

    if args.cmd == "prune":
        removed = prune_mac_outbox(client, args.hours, side=side)
        print(f"Pruned {len(removed)} item(s)")
        return 0

    if args.cmd == "list":
        transfers = scan_board_transfers(client)
        if not transfers:
            print("No MIRO-BRIDGE-V1 transfers found on board.")
            return 0
        for tid, chunks in transfers.items():
            first = chunks[0]
            origin = transfer_origin(first)
            direction = f"{origin}→{'client' if origin == 'mac' else 'mac'}"
            item_ids = [c["miro_item_id"] for c in sorted(chunks, key=lambda x: x["chunk_idx"])]
            print(
                f"[{direction}] id={tid} file={first['filename']} mode={first['mode']} "
                f"chunks={len(chunks)}/{first['chunk_total']} sha256={first['sha256'][:12]}... items={item_ids}"
            )
        return 0

    if args.cmd == "pull":
        all_found = scan_board_transfers(client)
        transfers = {t: c for t, c in all_found.items() if transfer_origin(c[0]) != side}
        if args.transfer_id:
            if args.transfer_id not in transfers:
                raise SystemExit(f"Transfer ID not found on board: {args.transfer_id}")
            targets = {args.transfer_id: transfers[args.transfer_id]}
        else:
            targets = transfers
        if not targets:
            print("Nothing to pull.")
            return 0
        seen = load_seen(args.out)
        for tid, out_path in pull_transfers(client, targets, args.out, keep=args.keep, all_transfers=all_found, key=key, seen=seen, allow_plaintext=allow_plain):
            print(f"Pulled {tid} ({targets[tid][0]['filename']}) -> {out_path}" + ("" if args.keep else " [removed from board]"))
        save_seen(args.out, seen)
        return 0

    if args.cmd == "push":
        try:
            info = _push_to_board(client, args.path, args.mode, args.chunk_size, side, key, allow_plain)
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from None
        print(f"Pushed id={info['id']} mode={info['mode']} chunks={info['chunks']} items={info['items']}")
        return 0

    if args.cmd == "watch":
        seen = load_seen(args.out)
        first_seen: dict[str, float] = {}

        def cycle() -> dict[str, Any]:
            return watch_cycle(
                client, args.out, side, key, args.keep, args.incomplete_timeout, seen, first_seen, allow_plain
            )

        return watch_loop(cycle, args.interval, once=args.once)

    if args.cmd == "serve":
        importer = None
        if args.calendar:
            if not args.calendar_helper or not args.calendar_helper.is_file():
                raise SystemExit("--calendar needs --calendar-helper pointing at the compiled cal_sync")
            import calendar_import as ci
            importer = ci.CalendarImporter(args.out, args.calendar, ci.run_helper(args.calendar_helper),
                                           _state_dir(args.out) / "calendar_imports.json",
                                           log=lambda m: print(m, flush=True))
        serve_local_ui(client, args.out, side=side, key=key, port=args.port, open_browser=not args.no_browser,
                       calendar_importer=importer, env_path=env_path,
                       allow_plaintext=allow_plain, watch_interval=args.watch_interval, keep=args.keep,
                       allow_hosts=tuple(args.allow_host), log_file=args.log_file)
        return 0

    if args.cmd == "delete":
        for iid in args.item_ids:
            client.delete_item(iid)
            print(f"Deleted {iid}")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
