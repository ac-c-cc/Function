"""Import Trae CN cloud chat sessions into bridge-owned NDJSON snapshots.

Local Trae only keeps ``~/.trae-cn/memory/projects/**/session_memory_*.jsonl``
(turn summaries). The Trae CN client also stores full chat sessions in its
cloud account; this module reads them through the same API the IDE uses and
writes bridge-owned snapshot files under ``<database>/trae/cloud/``:

    <cloud_dir>/index.json        session metadata (title/workspace/times/...)
    <cloud_dir>/<sessionId>.jsonl normalised rows (message_id/role/timestamp/text)

The snapshots are a source for ``SessionIndex`` (see
``enumerate_trae_cloud``), never written into any agent's own storage.

Authentication: the real user JWT lives in the Trae CN client's
``User/globalStorage/storage.json`` under ``iCubeAuthInfo://icube.cloudide``
(a custom ``tc`` + AES-CBC blob). It is decrypted locally; nothing is sent
anywhere except the Trae API host itself.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CLOUD_API_BASE = "https://trae-api-cn.mchost.guru/api/remote/v1/chat_sessions"
CLOUD_TOKEN_KEY = "iCubeAuthInfo://icube.cloudide"
CLOUD_SESSION_ID_RE = re.compile(r"^[0-9a-f]{24}$", re.I)
TOOL_TEXT_MAX = 2000
CLOUD_TIMEOUT = 15.0
CLOUD_PAGE_SIZE_SESSIONS = 100
CLOUD_PAGE_SIZE_MESSAGES = 200
CLOUD_MAX_PAGES = 50
CLOUD_RETRY_ATTEMPTS = 3
CLOUD_RETRY_BASE_DELAY = 0.5
CLOUD_RETRY_MAX_DELAY = 2.0
RETRYABLE_HTTP = {429, 500, 502, 503, 504}


def _retry_delay(attempt: int, error: Exception) -> float:
    headers = getattr(error, "headers", None)
    retry_after = headers.get("Retry-After") if headers else None
    try:
        delay = float(retry_after)
    except (TypeError, ValueError):
        delay = CLOUD_RETRY_BASE_DELAY * (2 ** attempt)
    return max(0.0, min(delay, CLOUD_RETRY_MAX_DELAY))


class CloudError(RuntimeError):
    """Raised when the Trae cloud API or local credentials are unusable.

    `code` classifies the failure for callers: token_missing | token_expired |
    network | http_error | api_error | bad_response | cloud_error.
    """

    def __init__(self, message: str, code: str = "cloud_error") -> None:
        super().__init__(message)
        self.code = code


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _utc(ts: Any) -> str | None:
    if ts is None or ts == "":
        return None
    if isinstance(ts, (int, float)) or (isinstance(ts, str) and ts.isdigit()):
        try:
            value = float(ts)
            value = value / 1000 if value > 1e11 else value
            return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
        except (OSError, ValueError, OverflowError):
            return None
    return str(ts)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(
        f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, path)
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


# ---- Trae userinfo decryption (stdlib AES-CBC, verified on real data) -------

_SBOX = [
    0x63, 0x7c, 0x77, 0x7b, 0xf2, 0x6b, 0x6f, 0xc5, 0x30, 0x01, 0x67, 0x2b, 0xfe, 0xd7, 0xab, 0x76,
    0xca, 0x82, 0xc9, 0x7d, 0xfa, 0x59, 0x47, 0xf0, 0xad, 0xd4, 0xa2, 0xaf, 0x9c, 0xa4, 0x72, 0xc0,
    0xb7, 0xfd, 0x93, 0x26, 0x36, 0x3f, 0xf7, 0xcc, 0x34, 0xa5, 0xe5, 0xf1, 0x71, 0xd8, 0x31, 0x15,
    0x04, 0xc7, 0x23, 0xc3, 0x18, 0x96, 0x05, 0x9a, 0x07, 0x12, 0x80, 0xe2, 0xeb, 0x27, 0xb2, 0x75,
    0x09, 0x83, 0x2c, 0x1a, 0x1b, 0x6e, 0x5a, 0xa0, 0x52, 0x3b, 0xd6, 0xb3, 0x29, 0xe3, 0x2f, 0x84,
    0x53, 0xd1, 0x00, 0xed, 0x20, 0xfc, 0xb1, 0x5b, 0x6a, 0xcb, 0xbe, 0x39, 0x4a, 0x4c, 0x58, 0xcf,
    0xd0, 0xef, 0xaa, 0xfb, 0x43, 0x4d, 0x33, 0x85, 0x45, 0xf9, 0x02, 0x7f, 0x50, 0x3c, 0x9f, 0xa8,
    0x51, 0xa3, 0x40, 0x8f, 0x92, 0x9d, 0x38, 0xf5, 0xbc, 0xb6, 0xda, 0x21, 0x10, 0xff, 0xf3, 0xd2,
    0xcd, 0x0c, 0x13, 0xec, 0x5f, 0x97, 0x44, 0x17, 0xc4, 0xa7, 0x7e, 0x3d, 0x64, 0x5d, 0x19, 0x73,
    0x60, 0x81, 0x4f, 0xdc, 0x22, 0x2a, 0x90, 0x88, 0x46, 0xee, 0xb8, 0x14, 0xde, 0x5e, 0x0b, 0xdb,
    0xe0, 0x32, 0x3a, 0x0a, 0x49, 0x06, 0x24, 0x5c, 0xc2, 0xd3, 0xac, 0x62, 0x91, 0x95, 0xe4, 0x79,
    0xe7, 0xc8, 0x37, 0x6d, 0x8d, 0xd5, 0x4e, 0xa9, 0x6c, 0x56, 0xf4, 0xea, 0x65, 0x7a, 0xae, 0x08,
    0xba, 0x78, 0x25, 0x2e, 0x1c, 0xa6, 0xb4, 0xc6, 0xe8, 0xdd, 0x74, 0x1f, 0x4b, 0xbd, 0x8b, 0x8a,
    0x70, 0x3e, 0xb5, 0x66, 0x48, 0x03, 0xf6, 0x0e, 0x61, 0x35, 0x57, 0xb9, 0x86, 0xc1, 0x1d, 0x9e,
    0xe1, 0xf8, 0x98, 0x11, 0x69, 0xd9, 0x8e, 0x94, 0x9b, 0x1e, 0x87, 0xe9, 0xce, 0x55, 0x28, 0xdf,
    0x8c, 0xa1, 0x89, 0x0d, 0xbf, 0xe6, 0x42, 0x68, 0x41, 0x99, 0x2d, 0x0f, 0xb0, 0x54, 0xbb, 0x16,
]
_INV_SBOX = [0] * 256
for _i, _v in enumerate(_SBOX):
    _INV_SBOX[_v] = _i
_RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1b, 0x36]
_V1E = bytes([
    82, 9, 106, 213, 48, 54, 165, 56, 191, 64, 163, 158, 129, 243, 215, 251,
    124, 227, 57, 130, 155, 47, 255, 135, 52, 142, 67, 68, 196, 222, 233, 203,
    84, 123, 148, 50, 166, 194, 35, 61, 238, 76, 149, 11, 66, 250, 195, 78,
    8, 46, 161, 102, 40, 217, 36, 178, 118, 91, 162, 73, 109, 139, 209, 37,
])
_W1E = bytes([
    31, 221, 168, 51, 136, 7, 199, 49, 177, 18, 16, 89, 39, 128, 236, 95,
    96, 81, 127, 169, 25, 181, 74, 13, 45, 229, 122, 159, 147, 201, 156, 239,
    160, 224, 59, 77, 174, 42, 245, 176, 200, 235, 187, 60, 131, 83, 153, 97,
    23, 43, 4, 126, 186, 119, 214, 38, 225, 105, 20, 99, 85, 33, 12, 125,
])
_XOR_MASK = bytes(a ^ b for a, b in zip(_V1E, _W1E))


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1b) & 0xff if a & 0x80 else (a << 1)


def _gmul(a: int, b: int) -> int:
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        a = _xtime(a)
        b >>= 1
    return p


def _key_expansion(key: bytes) -> list[bytes]:
    w = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    for i in range(4, 44):
        temp = w[i - 1][:]
        if i % 4 == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[b] for b in temp]
            temp[0] ^= _RCON[i // 4 - 1]
        w.append([w[i - 4][j] ^ temp[j] for j in range(4)])
    return [bytes(sum(w[r * 4:(r + 1) * 4], [])) for r in range(11)]


def _decrypt_block(block: bytes, round_keys: list[bytes]) -> bytes:
    s = [block[i] ^ round_keys[10][i] for i in range(16)]
    for rnd in range(9, 0, -1):
        s = [s[r + 4 * ((c - r) % 4)] if r else s[r + 4 * c]
             for c in range(4) for r in range(4)]  # inverse shift rows
        s = [_INV_SBOX[b] for b in s]
        s = [s[i] ^ round_keys[rnd][i] for i in range(16)]
        out = [0] * 16
        for c in range(4):
            col = s[4 * c:4 * c + 4]
            out[4 * c + 0] = _gmul(col[0], 14) ^ _gmul(col[1], 11) ^ _gmul(col[2], 13) ^ _gmul(col[3], 9)
            out[4 * c + 1] = _gmul(col[0], 9) ^ _gmul(col[1], 14) ^ _gmul(col[2], 11) ^ _gmul(col[3], 13)
            out[4 * c + 2] = _gmul(col[0], 13) ^ _gmul(col[1], 9) ^ _gmul(col[2], 14) ^ _gmul(col[3], 11)
            out[4 * c + 3] = _gmul(col[0], 11) ^ _gmul(col[1], 13) ^ _gmul(col[2], 9) ^ _gmul(col[3], 14)
        s = out
    s = [s[r + 4 * ((c - r) % 4)] if r else s[r + 4 * c]
         for c in range(4) for r in range(4)]
    s = [_INV_SBOX[b] for b in s]
    s = [s[i] ^ round_keys[0][i] for i in range(16)]
    return bytes(s)


def _aes_cbc_decrypt(key: bytes, iv: bytes, ct: bytes) -> bytes:
    if len(ct) % 16:
        return b""
    round_keys = _key_expansion(key)
    out = bytearray()
    prev = iv
    for i in range(0, len(ct), 16):
        block = ct[i:i + 16]
        dec = _decrypt_block(block, round_keys)
        out.extend(a ^ b for a, b in zip(dec, prev))
        prev = block
    pad = out[-1]
    if pad < 1 or pad > 16 or out[-pad:] != bytes([pad]) * pad:
        return bytes(out)
    return bytes(out[:-pad])


def _derive_aes(key32: bytes) -> tuple[bytes, bytes]:
    digest = hashlib.sha512(key32).digest()
    buf = bytearray(digest + _XOR_MASK)
    buf[:64] = hashlib.sha512(bytes(buf)).digest()
    return bytes(buf[:16]), bytes(buf[16:32])


def decrypt_trae_userinfo(b64: str) -> str:
    """Decrypt ``iCubeAuthInfo://icube.cloudide`` -> JSON text."""
    raw = base64.b64decode(b64)
    if raw[:2] != b"tc":
        raise CloudError("unexpected Trae userinfo envelope")
    key = raw[6:38]
    cipher = raw[38:]
    aes_key, iv = _derive_aes(key)
    plain = _aes_cbc_decrypt(aes_key, iv, cipher)
    if len(plain) < 64:
        raise CloudError("Trae userinfo too short")
    digest, body = plain[:64], plain[64:]
    if hashlib.sha512(body).digest() != digest:
        raise CloudError("Trae userinfo digest mismatch")
    return body.decode("utf-8")


def default_storage_path() -> Path:
    override = os.environ.get("FUNCTION_BRIDGE_TRAE_STORAGE")
    if override:
        return Path(override)
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "Trae CN" / "User" / "globalStorage" / "storage.json"
    return Path.home() / ".config" / "Trae CN" / "User" / "globalStorage" / "storage.json"


def load_trae_token(storage_path: Path | None = None) -> str:
    path = Path(storage_path) if storage_path else default_storage_path()
    try:
        storage = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise CloudError(f"cannot read Trae storage.json: {error}", "token_missing") from error
    blob = storage.get(CLOUD_TOKEN_KEY) if isinstance(storage, dict) else None
    if not isinstance(blob, str) or not blob:
        raise CloudError("Trae cloud auth entry missing", "token_missing")
    try:
        user = json.loads(decrypt_trae_userinfo(blob))
    except CloudError:
        raise
    except Exception as error:
        raise CloudError(f"cannot decrypt Trae userinfo: {error}") from error
    token = user.get("token") if isinstance(user, dict) else None
    if not isinstance(token, str) or not token:
        raise CloudError("Trae cloud token missing", "token_missing")
    return token


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Cloud-IDE-JWT {token}",
        "X-User-Region": "CN",
        "X-Trae-Client-Type": "ide",
        "X-Preferenced-Language": "zh-cn",
        "X-Trae-User-Timezone": "Asia/Shanghai",
        "X-Trae-Plugin-Context": json.dumps({
            "version": 1, "product_name": "ide", "package_type": "stable",
            "client_version": "3.4.38", "os": "windows",
        }, separators=(",", ":")),
        "Accept": "application/json",
    }


def _get_json(url: str, token: str, timeout: float) -> dict[str, Any]:
    doc: Any = None
    for attempt in range(CLOUD_RETRY_ATTEMPTS):
        request = urllib.request.Request(url, headers=_headers(token), method="GET")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                doc = json.loads(response.read().decode("utf-8", errors="replace"))
            break
        except urllib.error.HTTPError as error:
            body = error.read().decode("utf-8", errors="replace")[:200]
            if error.code in RETRYABLE_HTTP and attempt + 1 < CLOUD_RETRY_ATTEMPTS:
                time.sleep(_retry_delay(attempt, error))
                continue
            code = "token_expired" if error.code in (401, 403) else "http_error"
            raise CloudError(f"cloud API HTTP {error.code}: {body}", code) from error
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise CloudError(f"cloud API request failed: {error}", "network") from error
    if not isinstance(doc, dict):
        raise CloudError("cloud API returned a non-object", "bad_response")
    if doc.get("code") not in (None, 0):
        api_code = str(doc.get("code"))
        api_msg = str(doc.get("message") or "")
        lowered = (api_code + " " + api_msg).lower()
        code = ("token_expired"
                if api_code in {"401", "403", "1001"} or "token" in lowered
                or "unauthor" in lowered or "expired" in lowered or "登录" in api_msg
                else "api_error")
        raise CloudError(f"cloud API error code {doc.get('code')}: {doc.get('message')}", code)
    return doc


def _paged_items(url: str, token: str, timeout: float, page_size: int) -> list[dict[str, Any]]:
    """Follow ``next_page_token`` (sent back as ``page_token``) until done."""
    items: list[dict[str, Any]] = []
    token_value: str | None = None
    for _ in range(CLOUD_MAX_PAGES):
        query = {"page_size": page_size}
        if token_value:
            query["page_token"] = token_value
        doc = _get_json(f"{url}?{urllib.parse.urlencode(query)}", token, timeout)
        data = doc.get("data")
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if not isinstance(data, dict):
            raise CloudError("unexpected cloud page payload", "bad_response")
        page = data.get("items") or []
        items.extend(item for item in page if isinstance(item, dict))
        next_token = data.get("next_page_token")
        if not next_token:
            return items
        if next_token == token_value:
            raise CloudError("repeated cloud page token", "list_incomplete")
        if not page:
            raise CloudError("empty cloud page with next_page_token", "list_incomplete")
        token_value = str(next_token)
    raise CloudError(f"cloud list incomplete after {CLOUD_MAX_PAGES} pages",
                     "list_incomplete")


def fetch_cloud_sessions(token: str, *, base_url: str = CLOUD_API_BASE,
                         timeout: float = CLOUD_TIMEOUT) -> list[dict[str, Any]]:
    return _paged_items(base_url, token, timeout, CLOUD_PAGE_SIZE_SESSIONS)


def fetch_cloud_messages(token: str, session_id: str, *,
                         base_url: str = CLOUD_API_BASE,
                         timeout: float = CLOUD_TIMEOUT) -> list[dict[str, Any]]:
    """All messages of one cloud session, oldest first.

    Pages arrive newest-first (each page ascending by ``message_index``), so
    pages are concatenated and the result sorted by index.
    """
    url = f"{base_url}/{session_id}/messages"
    items = _paged_items(url, token, timeout, CLOUD_PAGE_SIZE_MESSAGES)
    deduped: dict[str, dict[str, Any]] = {}
    for item in items:
        key = str(item.get("message_id") or item.get("message_index") or id(item))
        deduped[key] = item
    def order(item: dict[str, Any]) -> tuple[int, int]:
        try:
            index = int(item.get("message_index"))
        except (TypeError, ValueError):
            index = 10 ** 9
        try:
            created = int(item.get("created_at") or 0)
        except (TypeError, ValueError):
            created = 0
        return (index, created)
    return sorted(deduped.values(), key=order)


def _loads_maybe(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _user_text(content: Any) -> str:
    content = _loads_maybe(content)
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                if isinstance(part, str):
                    parts.append(part)
                continue
            kind = part.get("type")
            if kind == "text" and isinstance(part.get("text_content"), str):
                parts.append(part["text_content"])
            elif kind == "image":
                parts.append("[image]")
            elif isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "\n".join(part for part in parts if part).strip()
    if isinstance(content, dict):
        for key in ("text", "text_content", "content"):
            if isinstance(content.get(key), str):
                return content[key].strip()
        return ""
    if isinstance(content, str):
        return content.strip()
    return ""


def _compact_json(value: Any, limit: int = TOOL_TEXT_MAX) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        text = str(value)
    if len(text) > limit:
        return text[:limit] + "…"
    return text


def normalise_cloud_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Cloud message list -> flat NDJSON rows (id/role/timestamp/text)."""
    rows: list[dict[str, Any]] = []
    for message in messages:
        message_id = str(message.get("message_id") or "")
        role = str(message.get("role") or "")
        created = message.get("created_at")
        content = _loads_maybe(message.get("content"))
        if role == "user":
            text = _user_text(content)
            if text:
                rows.append({"message_id": message_id, "role": "user",
                             "timestamp": created, "text": text})
            continue
        if role != "assistant":
            continue
        if isinstance(content, dict) and isinstance(content.get("messages"), list):
            for pos, inner in enumerate(content["messages"]):
                if not isinstance(inner, dict):
                    continue
                inner_id = str(inner.get("id") or f"{message_id}-{pos}")
                kind = inner.get("type")
                if kind == "append_input":
                    payload = inner.get("append_input") or {}
                    data = (payload.get("payload") or {}).get("data") or {}
                    texts = []
                    for entry in data.get("message_contents") or []:
                        if isinstance(entry, dict):
                            for value in entry.values():
                                if isinstance(value, str) and value.strip():
                                    texts.append(value.strip())
                    text = "\n".join(texts).strip()
                    if text:
                        rows.append({"message_id": inner_id, "role": "user",
                                     "timestamp": created, "text": text})
                    continue
                if kind != "plan_item":
                    continue
                plan_item = inner.get("plan_item") or {}
                tool = plan_item.get("tool_call_info") or {}
                name = tool.get("name")
                params = tool.get("params") or {}
                if name == "thinking":
                    continue
                if name == "finish":
                    text = ""
                    if isinstance(params, dict):
                        for key in ("summary", "content", "text"):
                            value = params.get(key)
                            if isinstance(value, str) and value.strip():
                                text = value.strip()
                                break
                    if text:
                        rows.append({"message_id": f"{inner_id}:finish",
                                     "role": "assistant", "timestamp": created,
                                     "text": text})
                    continue
                if name:
                    rows.append({"message_id": inner_id, "role": "assistant",
                                 "timestamp": created,
                                 "text": f"[tool:{name}] {_compact_json(params)}"})
            continue
        text = _user_text(content)
        if text:
            rows.append({"message_id": message_id, "role": "assistant",
                         "timestamp": created, "text": text})
    return rows


def sync_trae_cloud(out_dir: Path, *, token: str | None = None,
                    storage_path: Path | None = None,
                    base_url: str = CLOUD_API_BASE,
                    timeout: float = CLOUD_TIMEOUT) -> dict[str, Any]:
    """Fetch cloud sessions and write bridge-owned NDJSON snapshots.

    Incremental: a session whose ``updated_at`` matches the previous sync and
    whose snapshot file still exists is not re-fetched. Cloud sessions that
    disappeared are pruned from the snapshot directory.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    token = token or load_trae_token(storage_path)
    index_path = out_dir / "index.json"
    try:
        old_doc = json.loads(index_path.read_text(encoding="utf-8"))
        old_sessions = old_doc.get("sessions", {}) if isinstance(old_doc, dict) else {}
    except (OSError, ValueError):
        old_sessions = {}
    try:
        sessions = fetch_cloud_sessions(token, base_url=base_url, timeout=timeout)
    except CloudError as error:
        return _cloud_list_error_stats(old_sessions, error, out_dir)
    new_sessions: dict[str, dict[str, Any]] = {}
    written = skipped = 0
    event_total = 0
    errors: list[dict[str, str]] = []
    token_expired = False
    for session in sessions:
        sid = str(session.get("chat_session_id") or "").lower()
        if not CLOUD_SESSION_ID_RE.fullmatch(sid):
            continue
        updated_raw = str(session.get("updated_at") or "")
        snapshot = out_dir / f"{sid}.jsonl"
        previous = old_sessions.get(sid) if isinstance(old_sessions, dict) else None
        if (isinstance(previous, dict) and snapshot.is_file()
                and previous.get("updatedAtRaw") == updated_raw):
            new_sessions[sid] = previous
            skipped += 1
            event_total += int(previous.get("eventCount", 0) or 0)
            continue
        try:
            messages = fetch_cloud_messages(token, sid, base_url=base_url, timeout=timeout)
        except CloudError as error:
            errors.append({"sessionId": sid, "error": str(error), "code": error.code})
            if isinstance(previous, dict) and snapshot.is_file():
                new_sessions[sid] = previous
            if error.code == "token_expired":
                token_expired = True
                break
            continue
        rows = normalise_cloud_messages(messages)
        _atomic_write(snapshot, "\n".join(
            json.dumps(row, ensure_ascii=False) for row in rows) + ("\n" if rows else ""))
        source = session.get("source") if isinstance(session.get("source"), dict) else {}
        workspace = (source.get("repo_url") or source.get("repo_name")
                     or session.get("origin") or "trae-cloud")
        new_sessions[sid] = {
            "sessionId": sid,
            "title": session.get("title"),
            "workspace": workspace,
            "createdAt": _utc(session.get("created_at")),
            "updatedAt": _utc(session.get("updated_at")),
            "updatedAtRaw": updated_raw,
            "messageCount": len(messages),
            "eventCount": len(rows),
            "origin": session.get("origin"),
            "isArchived": bool(session.get("is_archived")),
        }
        written += 1
        event_total += len(rows)
    pruned = 0
    if token_expired:
        # Incomplete history pass: keep old snapshots for every unvisited id.
        for sid, previous in old_sessions.items() if isinstance(old_sessions, dict) else []:
            if (sid not in new_sessions and isinstance(previous, dict)
                    and (out_dir / f"{sid}.jsonl").is_file()):
                new_sessions[sid] = previous
                event_total += int(previous.get("eventCount", 0) or 0)
    else:
        live = set(new_sessions)
        for path in out_dir.glob("*.jsonl"):
            if path.stem not in live:
                try:
                    path.unlink()
                    pruned += 1
                except OSError:
                    pass
    _atomic_write(index_path, json.dumps({
        "updatedAt": utc_now(),
        "count": len(new_sessions),
        "sessions": new_sessions,
    }, ensure_ascii=False, indent=2))
    return {
        "sessions": len(new_sessions),
        "written": written,
        "skipped": skipped,
        "events": event_total,
        "errors": errors,
        "ok": token_expired is False,
        "tokenExpired": token_expired,
        "listComplete": True,
        "pruned": pruned,
        "dir": str(out_dir),
    }


def _cloud_list_error_stats(old_sessions: dict[str, Any], error: CloudError,
                            out_dir: Path) -> dict[str, Any]:
    """List fetch failed/was incomplete: preserve every existing snapshot."""
    old = [v for v in old_sessions.values() if isinstance(v, dict)] \
        if isinstance(old_sessions, dict) else []
    return {
        "sessions": len(old),
        "written": 0,
        "skipped": len(old),
        "events": sum(int(v.get("eventCount", 0) or 0) for v in old),
        "errors": [{"error": str(error), "code": error.code}],
        "ok": False,
        "tokenExpired": error.code == "token_expired",
        "listComplete": False,
        "pruned": 0,
        "dir": str(out_dir),
    }


__all__ = [
    "CloudError", "CLOUD_API_BASE", "CLOUD_TOKEN_KEY",
    "decrypt_trae_userinfo", "load_trae_token", "default_storage_path",
    "fetch_cloud_sessions", "fetch_cloud_messages",
    "normalise_cloud_messages", "sync_trae_cloud",
]
