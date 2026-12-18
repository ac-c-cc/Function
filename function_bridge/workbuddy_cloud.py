"""Archive WorkBuddy cloud conversations into bridge-owned NDJSON snapshots.

Local WorkBuddy sessions live in ``~/.workbuddy/projects/*/*.jsonl``. Cloud
conversations (``type=cloud``) only exist in the WorkBuddy account; this module
reads them with the desktop app's own login and writes snapshots under
``<database>/workbuddy/cloud/``:

    <cloud_dir>/index.json        conversation metadata
    <cloud_dir>/<conversationId>.jsonl  normalised rows (message_id/role/text)

Access path (same as the desktop app):

1. Decrypt ``auth/workbuddy-desktop.info``. The real user JWT is an at-rest
   encrypted field; the key comes from the WorkBuddy Electron build's native
   ``workbuddyStorage.loggerGet()`` binding, which is only reachable through
   ``WorkBuddy-app.exe`` itself. We run a small Node script via
   ``ELECTRON_RUN_AS_NODE=1`` so the token never touches disk.
2. ``GET /v2/as/conversations/?page=&size=`` lists cloud conversations.
3. ``GET /console/as/conversations/{id}/session`` returns a sandbox ACP token
   and link; ``POST <link>/bootstrap`` with ``session/load`` streams the full
   history as SSE ``session/update`` notifications.

Snapshots are plain NDJSON parts enumerated by ``enumerate_workbuddy_cloud`` in
``session_index.py``; nothing is written into WorkBuddy's own storage.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CLOUD_API_BASE = "https://www.workbuddy.cn"
CLOUD_LIST_PATH = "/v2/as/conversations/"
CLOUD_SESSION_PATH = "/console/as/conversations/{cid}/session"
CLOUD_SESSION_ID_RE = re.compile(r"^[0-9]{10,24}$")
CLOUD_TIMEOUT = 20.0
ACP_TIMEOUT = 45.0
CLOUD_PAGE_SIZE = 100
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
TOOL_TEXT_MAX = 2000
TOOL_INPUT_MAX = 1000
_USER_AGENT = "Mozilla/5.0 WorkBuddy/5.13.1"


class CloudError(RuntimeError):
    """Raised when WorkBuddy auth, API or ACP history is unusable."""

    def __init__(self, message: str, code: str = "cloud_error") -> None:
        super().__init__(message)
        self.code = code


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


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


def _compact_json(value: Any, limit: int) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        text = str(value)
    return text[:limit] + "…" if len(text) > limit else text


# ---- auth: decrypt the at-rest auth file via the WorkBuddy native binding --

# Reads keyblob + auth/workbuddy-desktop.info and prints one JSON line. Only the
# decrypted token leaves the process; no temporary files are written.
_AUTH_SCRIPT = r"""
const fs = require('fs'), path = require('path'), crypto = require('crypto');
try {
  const home = process.env.WORKBUDDY_HOME || path.join(process.env.USERPROFILE, '.workbuddy');
  const storage = JSON.parse(fs.readFileSync(path.join(home, 'keyblob'), 'utf8'));
  const raw = process._linkedBinding('electron_browser_workbuddy_storage').loggerGet();
  const payload = JSON.parse(raw);
  const protectorKey = crypto.createHash('sha256').update(payload.atRestSecretKey, 'utf8').digest();
  const keyIdOf = k => crypto.createHash('sha256').update(k).digest('hex').slice(0, 16);
  const lp = s => { const b = Buffer.from(s, 'utf8'); const n = Buffer.alloc(4); n.writeUInt32BE(b.length); return Buffer.concat([n, b]); };
  const u32 = v => { const b = Buffer.alloc(4); b.writeUInt32BE(v); return b; };
  const aad = (keyId, suite, framing) => {
    const names = { file: 'WBEF1', field: 'WBEV1' };
    const codes = { file: 1, field: 2 };
    return Buffer.concat([
      Buffer.from('WB-AAD\0', 'ascii'), Buffer.from([1]),
      lp(names[framing]), lp('sym-v1'), u32(suite), lp(keyId),
      Buffer.from([codes[framing]]), Buffer.from([0]), Buffer.from([0]),
    ]);
  };
  const open = (key, envStr, framing) => {
    const env = JSON.parse(Buffer.from(envStr, 'base64').toString('utf8'));
    const d = crypto.createDecipheriv('aes-256-gcm', key, Buffer.from(env.nonce, 'base64'), { authTagLength: 16 });
    d.setAAD(aad(env.keyId, env.suite, framing));
    d.setAuthTag(Buffer.from(env.authTag, 'base64'));
    return Buffer.concat([d.update(Buffer.from(env.ciphertext, 'base64')), d.final()]);
  };
  const slot = storage.slots && storage.slots[0];
  if (!slot) throw new Error('keyblob slot missing');
  const master = open(protectorKey, slot.wrapped, 'file');
  const auth = JSON.parse(fs.readFileSync(path.join(home, 'auth', 'workbuddy-desktop.info'), 'utf8'));
  const decryptField = v => {
    if (v && v.$wbEncrypted === 1 && typeof v.envelope === 'string') {
      const env = JSON.parse(Buffer.from(v.envelope, 'base64').toString('utf8'));
      const key = env.keyId === keyIdOf(protectorKey) ? protectorKey : master;
      return open(key, v.envelope, 'field').toString('utf8');
    }
    return v;
  };
  const token = decryptField(auth.auth && auth.auth.accessToken);
  if (!token) throw new Error('access token missing');
  process.stdout.write(JSON.stringify({
    token, domain: (auth.auth && auth.auth.domain) || 'www.workbuddy.cn',
    uid: (auth.account && auth.account.uid) || '', expiresAt: auth.auth && auth.auth.expiresAt,
  }) + '\n');
} catch (e) {
  process.stdout.write(JSON.stringify({ error: String((e && e.message) || e) }) + '\n');
  process.exit(1);
}
"""


def default_workbuddy_home() -> Path:
    override = os.environ.get("FUNCTION_BRIDGE_WORKBUDDY_HOME")
    if override:
        return Path(override)
    return Path.home() / ".workbuddy"


def _running_workbuddy_exe() -> Path | None:
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
        if not snap or snap == ctypes.c_void_p(-1).value:
            return None
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        found: Path | None = None
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok and found is None:
            name = entry.szExeFile.lower()
            if "workbuddy" in name:
                handle = k32.OpenProcess(0x1000, False, entry.th32ProcessID)
                if handle:
                    try:
                        buf = ctypes.create_unicode_buffer(1024)
                        size = wintypes.DWORD(1024)
                        if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                            candidate = Path(buf.value)
                            if candidate.name.lower() == "workbuddy-app.exe" and candidate.is_file():
                                found = candidate
                    finally:
                        k32.CloseHandle(handle)
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
        k32.CloseHandle(snap)
        return found
    except Exception:
        return None


def _registry_workbuddy_exe() -> Path | None:
    try:
        import winreg
    except ImportError:
        return None
    roots: list[Path] = []
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, 0):
            try:
                base = winreg.OpenKey(
                    hive, r"Software\Microsoft\Windows\CurrentVersion\Uninstall",
                    0, winreg.KEY_READ | view)
            except OSError:
                continue
            try:
                index = 0
                while True:
                    try:
                        sub = winreg.EnumKey(base, index)
                    except OSError:
                        break
                    index += 1
                    try:
                        key = winreg.OpenKey(base, sub, 0, winreg.KEY_READ | view)
                        try:
                            display, _ = winreg.QueryValueEx(key, "DisplayName")
                        except OSError:
                            display = ""
                        if "workbuddy" not in str(display).lower():
                            continue
                        for value_name in ("InstallLocation", "DisplayIcon"):
                            try:
                                value, _ = winreg.QueryValueEx(key, value_name)
                            except OSError:
                                continue
                            raw = str(value).strip().strip('"')
                            if raw.lower().endswith(",0"):
                                raw = raw[:-2]
                            if raw:
                                candidate = Path(raw)
                                roots.append(candidate if candidate.is_dir() else candidate.parent)
                    except OSError:
                        continue
            finally:
                try:
                    winreg.CloseKey(base)
                except OSError:
                    pass
    for root in roots:
        direct = root / "WorkBuddy-app.exe"
        if direct.is_file():
            return direct
        versions = root / "versions"
        if versions.is_dir():
            found = sorted(versions.glob("*/WorkBuddy-app.exe"),
                           key=lambda p: p.stat().st_mtime, reverse=True)
            if found:
                return found[0]
    return None


def find_workbuddy_exe() -> Path | None:
    """Locate WorkBuddy-app.exe (env override -> running app -> registry)."""
    override = os.environ.get("FUNCTION_BRIDGE_WORKBUDDY_EXE")
    if override and Path(override).is_file():
        return Path(override)
    running = _running_workbuddy_exe()
    if running is not None:
        return running
    from_registry = _registry_workbuddy_exe()
    if from_registry is not None:
        return from_registry
    local = os.environ.get("LOCALAPPDATA")
    if local:
        programs = Path(local) / "Programs" / "WorkBuddy"
        for candidate in (programs / "WorkBuddy-app.exe",):
            if candidate.is_file():
                return candidate
        if (programs / "versions").is_dir():
            found = sorted((programs / "versions").glob("*/WorkBuddy-app.exe"),
                           key=lambda p: p.stat().st_mtime, reverse=True)
            if found:
                return found[0]
    return None


def load_workbuddy_auth(home: Path | None = None, exe: Path | None = None,
                        timeout: float = 30.0) -> dict[str, Any]:
    """Return ``{token, uid, domain}`` decrypted from WorkBuddy's auth file."""
    home = Path(home) if home else default_workbuddy_home()
    exe = Path(exe) if exe else find_workbuddy_exe()
    if exe is None or not exe.is_file():
        raise CloudError("WorkBuddy-app.exe not found (set FUNCTION_BRIDGE_WORKBUDDY_EXE)",
                         "exe_missing")
    env = dict(os.environ, ELECTRON_RUN_AS_NODE="1", WORKBUDDY_HOME=str(home))
    creationflags = 0x08000000 if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            [str(exe), "-"], input=_AUTH_SCRIPT, capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            env=env, timeout=timeout, creationflags=creationflags)
    except (OSError, subprocess.SubprocessError) as error:
        raise CloudError(f"WorkBuddy auth helper failed: {error}", "auth_failed") from error
    payload = None
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                payload = json.loads(line)
            except ValueError:
                continue
    if not isinstance(payload, dict) or payload.get("error") or not payload.get("token"):
        detail = payload.get("error") if isinstance(payload, dict) else None
        detail = detail or (proc.stderr or "").strip()[:200] or f"exit {proc.returncode}"
        raise CloudError(f"WorkBuddy auth decryption failed: {detail}", "auth_failed")
    return {
        "token": str(payload["token"]),
        "uid": str(payload.get("uid") or ""),
        "domain": str(payload.get("domain") or "www.workbuddy.cn"),
    }


# ---- cloud API --------------------------------------------------------------

def _api_headers(auth: dict[str, Any]) -> dict[str, str]:
    return {
        "Accept": "application/json",
        "Authorization": f"Bearer {auth['token']}",
        "X-User-Id": str(auth.get("uid") or ""),
        "X-Domain": str(auth.get("domain") or "www.workbuddy.cn"),
        "User-Agent": _USER_AGENT,
    }


def _get_json(url: str, auth: dict[str, Any], timeout: float) -> dict[str, Any]:
    doc: Any = None
    for attempt in range(CLOUD_RETRY_ATTEMPTS):
        request = urllib.request.Request(url, headers=_api_headers(auth), method="GET")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                doc = json.loads(response.read().decode("utf-8", errors="replace"))
            break
        except urllib.error.HTTPError as error:
            body = error.read().decode("utf-8", errors="replace")[:200]
            if error.code in RETRYABLE_HTTP and attempt + 1 < CLOUD_RETRY_ATTEMPTS:
                time.sleep(_retry_delay(attempt, error))
                continue
            raise CloudError(f"cloud API HTTP {error.code}: {body}", "http_error") from error
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise CloudError(f"cloud API request failed: {error}", "network") from error
    if not isinstance(doc, dict):
        raise CloudError("cloud API returned a non-object", "bad_response")
    if doc.get("code") not in (None, 0):
        raise CloudError(f"cloud API error {doc.get('code')}: {doc.get('msg')}", "api_error")
    return doc


def fetch_cloud_conversations(auth: dict[str, Any], *,
                              base_url: str = CLOUD_API_BASE,
                              timeout: float = CLOUD_TIMEOUT) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = 1
    while page <= CLOUD_MAX_PAGES:
        url = f"{base_url}{CLOUD_LIST_PATH}?page={page}&size={CLOUD_PAGE_SIZE}"
        doc = _get_json(url, auth, timeout)
        data = doc.get("data") if isinstance(doc.get("data"), dict) else {}
        page_items = data.get("conversations") or data.get("items") or []
        if isinstance(page_items, list):
            items.extend(item for item in page_items if isinstance(item, dict))
        pagination = data.get("pagination") if isinstance(data.get("pagination"), dict) else {}
        if not pagination.get("hasNext"):
            return items
        next_page = pagination.get("page")
        candidate = int(next_page) + 1 if isinstance(next_page, int) else page + 1
        if candidate <= page:
            raise CloudError("non-advancing cloud conversation page", "list_incomplete")
        page = candidate
    raise CloudError(f"cloud conversation list incomplete after {CLOUD_MAX_PAGES} pages",
                     "list_incomplete")


def fetch_cloud_history(auth: dict[str, Any], conversation: dict[str, Any], *,
                        base_url: str = CLOUD_API_BASE,
                        timeout: float = ACP_TIMEOUT,
                        api_timeout: float = CLOUD_TIMEOUT) -> dict[str, Any]:
    """Stream one cloud conversation's full history through ACP session/load."""
    cid = str(conversation.get("id") or "")
    if not CLOUD_SESSION_ID_RE.fullmatch(cid):
        raise CloudError("invalid cloud conversation id", "bad_response")
    session_doc = _get_json(
        f"{base_url}{CLOUD_SESSION_PATH.format(cid=cid)}", auth, api_timeout)
    sess = session_doc.get("data") if isinstance(session_doc.get("data"), dict) else {}
    link = str(sess.get("link") or "")
    sandbox_token = str(sess.get("token") or "")
    if not link or not sandbox_token:
        raise CloudError("cloud session bootstrap missing", "bad_response")
    bootstrap_url = (re.sub(r"/acp/?$", "/acp/bootstrap", link)
                     if re.search(r"/acp/?$", link)
                     else link.rstrip("/") + "/bootstrap")
    body = {
        "initialize": {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": 1,
                       "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}}},
        },
        "sessionLoad": {
            "jsonrpc": "2.0", "id": 2, "method": "session/load",
            "params": {"sessionId": sess.get("sessionId") or cid,
                       "cwd": sess.get("cwd") or "/workspace", "mcpServers": []},
        },
    }
    headers = {
        "Authorization": f"Bearer {sandbox_token}",
        "Accept": "text/event-stream",
        "Content-Type": "application/json",
        "User-Agent": _USER_AGENT,
    }
    request = urllib.request.Request(
        bootstrap_url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    updates: list[dict[str, Any]] = []
    result: dict[str, Any] | None = None
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            content_type = (response.headers.get("Content-Type") or "").lower()
            if "text/event-stream" not in content_type:
                raise CloudError(
                    f"unexpected ACP content-type: {content_type or 'unknown'}", "bad_response")
            started = time.time()
            while time.time() - started < timeout:
                raw = response.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    message = json.loads(payload)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if message.get("id") == 2 and ("result" in message or "error" in message):
                    result = message
                    break
                if message.get("method") == "session/update":
                    update = (message.get("params") or {}).get("update")
                    if isinstance(update, dict):
                        updates.append(update)
    except urllib.error.HTTPError as error:
        body_text = error.read().decode("utf-8", errors="replace")[:200]
        raise CloudError(f"ACP bootstrap HTTP {error.code}: {body_text}", "http_error") from error
    except CloudError:
        raise
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise CloudError(f"ACP history stream failed: {error}", "network") from error
    if result is not None and result.get("error"):
        raise CloudError(f"ACP session/load error: {result.get('error')}", "api_error")
    return {
        "updates": updates,
        "cwd": sess.get("cwd"),
        "sessionId": sess.get("sessionId") or cid,
    }


# ---- normalisation ----------------------------------------------------------

def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            return content["text"]
        if content.get("type") == "image":
            return "[image]"
        return ""
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                inner = item.get("content")
                if isinstance(inner, dict) and isinstance(inner.get("text"), str):
                    parts.append(inner["text"])
                elif isinstance(item.get("text"), str):
                    parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return ""


def normalise_acp_updates(updates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """ACP session/update list -> flat NDJSON rows (message_id/role/text).

    Chunks with the same messageId are merged; thoughts, plans, usage and tool
    results are skipped; each tool call becomes one bounded ``[tool:kind]`` row.
    """
    rows: list[dict[str, Any]] = []
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for pos, update in enumerate(updates):
        if not isinstance(update, dict):
            continue
        kind = update.get("sessionUpdate")
        if kind in {"user_message_chunk", "agent_message_chunk"}:
            role = "user" if kind == "user_message_chunk" else "assistant"
            text = _content_text(update.get("content"))
            if not text:
                continue
            mid = str(update.get("messageId") or update.get("uuid") or f"m{pos}")
            key = (role, mid)
            row = by_key.get(key)
            if row is None:
                row = {"message_id": mid, "role": role, "text": text}
                by_key[key] = row
                rows.append(row)
            else:
                row["text"] += text
            continue
        if kind == "agent_thought_chunk":
            continue
        if kind == "tool_call":
            tid = str(update.get("toolCallId") or update.get("uuid") or f"tool{pos}")
            tool_kind = str(update.get("kind") or "tool")
            title = str(update.get("title") or "").strip() or _content_text(update.get("content"))
            raw_input = update.get("rawInput")
            extra = ""
            if raw_input not in (None, {}, [], ""):
                extra = _compact_json(raw_input, TOOL_INPUT_MAX)
            text = f"[tool:{tool_kind}] {title}".strip()
            if extra:
                text = f"{text} {extra}"
            if len(text) > TOOL_TEXT_MAX:
                text = text[:TOOL_TEXT_MAX] + "…"
            rows.append({"message_id": tid, "role": "assistant", "text": text})
            continue
        # tool_call_update / plan / usage_update / session_info_update: skipped
    return [row for row in rows if row["text"].strip()]


def _count_messages(rows: list[dict[str, Any]]) -> int:
    return sum(1 for row in rows if not str(row.get("text", "")).startswith("[tool:"))


def sync_workbuddy_cloud(out_dir: Path, *, auth: dict[str, Any] | None = None,
                         home: Path | None = None, exe: Path | None = None,
                         base_url: str = CLOUD_API_BASE,
                         timeout: float = CLOUD_TIMEOUT,
                         acp_timeout: float = ACP_TIMEOUT,
                         force: bool = False) -> dict[str, Any]:
    """Fetch WorkBuddy cloud conversations and write NDJSON snapshots.

    Incremental: a conversation whose ``updatedAt`` matches the previous sync
    and whose snapshot file exists is not re-streamed. Conversations that
    disappeared from the cloud list are pruned from the snapshot directory.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    auth = auth or load_workbuddy_auth(home=home, exe=exe)
    index_path = out_dir / "index.json"
    try:
        old_doc = json.loads(index_path.read_text(encoding="utf-8"))
        old_sessions = old_doc.get("sessions", {}) if isinstance(old_doc, dict) else {}
    except (OSError, ValueError):
        old_sessions = {}
    try:
        conversations = fetch_cloud_conversations(auth, base_url=base_url, timeout=timeout)
    except CloudError as error:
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
    new_sessions: dict[str, dict[str, Any]] = {}
    written = skipped = 0
    event_total = 0
    errors: list[dict[str, str]] = []
    for conversation in conversations:
        cid = str(conversation.get("id") or conversation.get("sessionId") or "").strip()
        if not CLOUD_SESSION_ID_RE.fullmatch(cid):
            continue
        updated_raw = str(conversation.get("updatedAt") or conversation.get("lastActivityAt") or "")
        snapshot = out_dir / f"{cid}.jsonl"
        previous = old_sessions.get(cid) if isinstance(old_sessions, dict) else None
        if (not force and isinstance(previous, dict) and snapshot.is_file()
                and previous.get("updatedAtRaw") == updated_raw):
            new_sessions[cid] = previous
            skipped += 1
            event_total += int(previous.get("eventCount", 0) or 0)
            continue
        try:
            history = fetch_cloud_history(
                auth, conversation, base_url=base_url,
                timeout=acp_timeout, api_timeout=timeout)
        except CloudError as error:
            errors.append({"sessionId": cid, "error": str(error), "code": error.code})
            if isinstance(previous, dict) and snapshot.is_file():
                new_sessions[cid] = previous
                event_total += int(previous.get("eventCount", 0) or 0)
            continue
        rows = normalise_acp_updates(history.get("updates") or [])
        _atomic_write(snapshot, "\n".join(
            json.dumps(row, ensure_ascii=False) for row in rows) + ("\n" if rows else ""))
        new_sessions[cid] = {
            "sessionId": cid,
            "title": conversation.get("name"),
            "workspace": history.get("cwd") or "workbuddy-cloud",
            "createdAt": conversation.get("createdAt"),
            "updatedAt": conversation.get("updatedAt") or conversation.get("lastActivityAt"),
            "updatedAtRaw": updated_raw,
            "messageCount": _count_messages(rows),
            "eventCount": len(rows),
            "status": conversation.get("status"),
            "origin": conversation.get("conversationOrigin"),
            "mode": conversation.get("mode"),
            "cloudSessionId": conversation.get("sessionId") or cid,
        }
        written += 1
        event_total += len(rows)
    live = set(new_sessions)
    pruned = 0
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
        "ok": True,
        "tokenExpired": False,
        "listComplete": True,
        "pruned": pruned,
        "dir": str(out_dir),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Archive WorkBuddy cloud conversations")
    parser.add_argument("--out", required=True, help="snapshot directory to write")
    parser.add_argument("--force", action="store_true", help="re-fetch unchanged conversations")
    args = parser.parse_args(argv)
    try:
        stats = sync_workbuddy_cloud(Path(args.out), force=args.force)
    except CloudError as error:
        print(json.dumps({"error": str(error), "code": error.code}, ensure_ascii=False))
        return 1
    print(json.dumps(stats, ensure_ascii=False))
    return 0


__all__ = [
    "CloudError", "CLOUD_API_BASE", "CLOUD_SESSION_ID_RE",
    "find_workbuddy_exe", "default_workbuddy_home", "load_workbuddy_auth",
    "fetch_cloud_conversations", "fetch_cloud_history",
    "normalise_acp_updates", "sync_workbuddy_cloud", "main",
]


if __name__ == "__main__":
    sys.exit(main())
