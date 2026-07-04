"""
ContextMemory AI Processor — Python sidecar for the Tauri app.
Communicates via JSON-RPC over stdin/stdout.

Uses Cognee for unified graph+vector+relational memory.
Requires Ollama running locally (http://localhost:11434) for LLM operations.

CRITICAL:  llama-cpp-python (and its CUDA/CLIP backends) print diagnostic
messages directly to C-level stdout / stderr.  If any of those bytes leak
into the pipe that Rust reads, the JSON parse on the other side explodes.

Strategy
--------
1.  *Before* importing anything heavy we ``os.dup`` the real stdout fd.
2.  We then redirect C-level fd-1 (stdout) → fd-2 (stderr) so every
    subsequent C printf lands on stderr, which Rust already inherits.
3.  All of our own JSON output goes through ``_send()`` which writes
    directly to the saved fd with ``os.write``.
4.  We read stdin through the *original* ``sys.stdin.buffer`` (fd-0),
    which is untouched.
"""

import sys
import os

# ── step 1: capture the REAL stdout fd before anything else ──────────
_REAL_STDOUT_FD = os.dup(1)          # dup fd-1 → new fd
os.dup2(2, 1)                        # fd-1 now points to stderr

# keep a *binary* handle on the original stdin (fd-0) before any wrapper
_RAW_STDIN = sys.stdin.buffer

import json
import asyncio
import threading
import traceback
from datetime import datetime
from pathlib import Path


# ── IPC helpers ──────────────────────────────────────────────────────
def _send(data: dict) -> None:
    """Write a single JSON object + newline to the *real* stdout pipe."""
    raw = json.dumps(data, ensure_ascii=False) + "\n"
    os.write(_REAL_STDOUT_FD, raw.encode("utf-8"))


def _recv() -> dict | None:
    """Block-read one line from raw stdin.  Returns parsed dict or None on EOF."""
    line = b""
    while True:
        ch = _RAW_STDIN.read(1)
        if not ch:                    # EOF → parent closed the pipe
            return None
        if ch == b"\n":
            break
        if ch == b"\r":
            continue                  # skip Windows CR
        line += ch
    text = line.decode("utf-8", errors="replace").strip()
    if not text:
        return {"_skip": True}        # blank line, not EOF
    return json.loads(text)


# ── paths ────────────────────────────────────────────────────────────
APP_DATA      = Path(os.getenv("LOCALAPPDATA", "")) / "com.contextmemory.app"
MODELS_PATH   = APP_DATA / "models"
VISION_MODEL  = MODELS_PATH / "gemma-4-vision.gguf"
PROJ_MODEL    = MODELS_PATH / "gemma-4-vision-mmproj.gguf"
CONFIG_PATH   = APP_DATA / "sync_config.json"
METADATA_PATH = APP_DATA / "cognee_metadata.json"

os.makedirs(MODELS_PATH, exist_ok=True)


# ── Cognee environment configuration (MUST be set before import) ────
# Configure storage paths inside writable local AppData folder
cognee_system_path = APP_DATA / "cognee_system"
cognee_data_path = APP_DATA / "cognee_data"
os.makedirs(cognee_system_path, exist_ok=True)
os.makedirs(cognee_data_path, exist_ok=True)

os.environ["SYSTEM_ROOT_DIRECTORY"] = str(cognee_system_path)
os.environ["DATA_ROOT_DIRECTORY"]   = str(cognee_data_path)

# LLM — Ollama (local, no real API key needed)
os.environ["LLM_PROVIDER"]    = "ollama"
os.environ["LLM_MODEL"]       = "qwen2.5:0.5b"
os.environ["LLM_ENDPOINT"]    = "http://localhost:11434/v1"
os.environ["LLM_API_KEY"]     = "ollama"

# Embeddings — FastEmbed (local CPU, no API key needed)
os.environ["EMBEDDING_PROVIDER"]   = "fastembed"
os.environ["EMBEDDING_MODEL"]      = "BAAI/bge-small-en-v1.5"
os.environ["EMBEDDING_DIMENSIONS"] = "384"

# Storage — all local file-based
os.environ["DB_PROVIDER"]             = "sqlite"
os.environ["VECTOR_DB_PROVIDER"]      = "lancedb"
os.environ["GRAPH_DATABASE_PROVIDER"] = "kuzu"

# Skip connection test to avoid hangs if Ollama is slow to respond
os.environ["COGNEE_SKIP_CONNECTION_TEST"] = "true"

# Disable multi-tenant auth and session caching (single-user local app)
os.environ["ENABLE_BACKEND_ACCESS_CONTROL"] = "false"
os.environ["CACHING"] = "false"

# Import cognee after env vars are set
try:
    import cognee
    print("[Cognee] Module loaded successfully", file=sys.stderr)
except ImportError:
    print(
        "[FATAL] cognee is not installed. Run:  pip install 'cognee[fastembed]'",
        file=sys.stderr,
    )
    sys.exit(1)


# ── Async helper (thread-safe) ──────────────────────────────────────
_async_loop = asyncio.new_event_loop()
_cognee_lock = threading.Lock()


def _run_async(coro):
    """Run an async coroutine synchronously. Thread-safe via lock."""
    with _cognee_lock:
        return _async_loop.run_until_complete(coro)


# ── Config helpers (for sync) ───────────────────────────────────────
def _read_config():
    try:
        if CONFIG_PATH.exists():
            with open(CONFIG_PATH, "r") as f:
                return json.load(f)
    except Exception:
        pass
    return {}

def _write_config(data):
    try:
        with open(CONFIG_PATH, "w") as f:
            json.dump(data, f)
    except Exception:
        pass

def save_paired_ip(ip):
    cfg = _read_config()
    cfg["paired_ip"] = ip
    _write_config(cfg)

def get_paired_ip():
    return _read_config().get("paired_ip")

def set_auto_sync_enabled(enabled: bool):
    cfg = _read_config()
    cfg["auto_sync_enabled"] = enabled
    _write_config(cfg)

def get_auto_sync_enabled() -> bool:
    return _read_config().get("auto_sync_enabled", True)


# ── Memory Metadata Ledger ──────────────────────────────────────────
class MemoryLedger:
    """Lightweight JSON ledger tracking metadata for all memories.

    Cognee manages graph/vector/relational stores internally, but does
    not expose a simple "list all documents" API.  This ledger provides
    the admin layer for the UI (vault listing, deletion, sync export).
    """

    def __init__(self):
        self._entries: list[dict] = []
        self._load()

    def _load(self):
        try:
            if METADATA_PATH.exists():
                with open(METADATA_PATH, "r", encoding="utf-8") as f:
                    self._entries = json.load(f)
        except Exception:
            self._entries = []

    def _save(self):
        try:
            with open(METADATA_PATH, "w", encoding="utf-8") as f:
                json.dump(self._entries, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"[Ledger] Save error: {e}", file=sys.stderr)

    def add(self, timestamp: str, text: str, image_path: str):
        self._entries.append({
            "timestamp": timestamp,
            "text": text,
            "image_path": image_path,
        })
        self._save()

    def get_all(self) -> list[dict]:
        return sorted(
            self._entries,
            key=lambda x: x.get("timestamp", ""),
            reverse=True,
        )

    def delete_by_timestamp(self, timestamp: str):
        self._entries = [
            e for e in self._entries if e.get("timestamp") != timestamp
        ]
        self._save()

    def count(self) -> int:
        return len(self._entries)

    def get_dedup_keys(self) -> set:
        """Return set of text prefixes for deduplication."""
        return {e.get("text", "")[:80].lower() for e in self._entries}


# ── Cognee result helpers ────────────────────────────────────────────
def _extract_text(result) -> str:
    """Extract text string from a Cognee search result (handles many formats)."""
    if isinstance(result, str):
        return result
    if hasattr(result, "text"):
        return str(result.text)
    if hasattr(result, "payload"):
        payload = result.payload
        if hasattr(payload, "text"):
            return str(payload.text)
        if isinstance(payload, dict):
            return payload.get("text", str(payload))
    if isinstance(result, dict):
        return result.get("text", result.get("content", str(result)))
    return str(result)


def _extract_image_path(text: str) -> str:
    """Try to extract the source image path embedded in memory text."""
    for line in text.split("\n"):
        line = line.strip()
        if line.startswith("[Source:") and "Path:" in line:
            try:
                path_part = line.split("Path:")[1].split("|")[0].strip().rstrip("]")
                return path_part
            except (IndexError, ValueError):
                pass
    return ""


# ── lazy-loaded AI manager ──────────────────────────────────────────
class AIManager:
    def __init__(self):
        self._vision  = None     # Llama (Gemma-4 Vision via llama-cpp-python)
        self._use_gpu = False    # GPU acceleration toggle
        self._ledger  = MemoryLedger()

    def set_gpu_mode(self, use_gpu: bool):
        """Toggle GPU mode. If changed, unload the model to force reload."""
        if self._use_gpu != use_gpu:
            self._use_gpu = use_gpu
            if self._vision is not None:
                import gc
                del self._vision
                self._vision = None
                gc.collect()

    # ── Vision model loader (unchanged) ──────────────────────────────
    def _llm(self):
        """Load or return the Gemma4 model (always with CLIP handler)."""
        if self._vision is None:
            from llama_cpp import Llama
            if not VISION_MODEL.exists():
                raise FileNotFoundError(f"Model not found: {VISION_MODEL}")
            handler = None
            try:
                from llama_cpp.llama_chat_format import Llava15ChatHandler
                if PROJ_MODEL.exists():
                    handler = Llava15ChatHandler(clip_model_path=str(PROJ_MODEL))
            except ImportError:
                pass
            # Offload all layers to GPU if enabled (-1 is a shortcut for all)
            layers = -1 if self._use_gpu else 0

            # Use more threads for faster CPU inference
            import multiprocessing
            threads = multiprocessing.cpu_count()

            self._vision = Llama(
                model_path=str(VISION_MODEL),
                chat_handler=handler,
                n_ctx=4096,
                n_gpu_layers=layers,
                n_threads=threads,
                n_batch=512,
                verbose=False,
                use_mmap=True,
                use_mlock=True,
            )
        return self._vision

    # ── Vision analysis prompt (unchanged) ───────────────────────────
    ANALYSIS_PROMPT = (
        "You are a visual memory assistant that creates detailed, searchable records of screenshots. "
        "Analyze this screenshot thoroughly and produce a structured summary with ALL of the following sections:\n\n"
        "1. **Application & Context:** What application or website is shown? What is the user doing?\n"
        "2. **Visible Text:** Extract ALL readable text from the screen — titles, menus, labels, URLs, filenames, code, chat messages, etc.\n"
        "3. **UI Elements:** Describe key visual elements — buttons, tabs, sidebars, notifications, images, icons.\n"
        "4. **Content Summary:** What is the main topic or activity happening on screen? What information is being viewed or worked on?\n"
        "5. **Key Details:** Any specific names, numbers, dates, versions, scores, URLs, file paths, or other searchable facts.\n\n"
        "Be thorough and specific. Include every piece of text and detail you can identify. "
        "This description will be used to answer questions about the user's activity later."
    )

    # ── Cognee-powered memory operations ─────────────────────────────

    def process_image(self, path: str, user_note: str = "") -> str:
        """Run vision model on a screenshot, then store in Cognee memory graph."""

        # 1. Get description from vision model (unchanged)
        desc = ""
        try:
            llm = self._llm()
            import base64
            with open(path, "rb") as f:
                b64 = base64.b64encode(f.read()).decode()
            resp = llm.create_chat_completion(
                messages=[
                    {"role": "system", "content": self.ANALYSIS_PROMPT},
                    {"role": "user",
                     "content": [{"type": "image_url",
                                  "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}]},
                ],
                max_tokens=1024,
                repeat_penalty=1.2,
            )
            desc = resp["choices"][0]["message"]["content"]
        except Exception as exc:
            desc = f"Auto-description failed for {Path(path).name}: {exc}"

        # Append user note if provided
        if user_note and user_note.strip():
            desc = desc + f"\n\n**User Note:** {user_note.strip()}"

        # 2. Format text with embedded source metadata for retrieval
        ts = datetime.now().isoformat()
        memory_text = (
            f"[Source: {Path(path).name} | Path: {path} | Time: {ts}]\n\n"
            f"{desc}"
        )

        # 3. Store in Cognee (graph + vector + relational)
        try:
            _run_async(cognee.add(memory_text, dataset_name="context_memory"))
            _run_async(cognee.cognify())
            print(f"[Cognee] Stored memory for {Path(path).name}", file=sys.stderr)
        except Exception as exc:
            print(f"[Cognee] Storage error: {exc}", file=sys.stderr)

        # 4. Track in metadata ledger (for vault UI and sync)
        self._ledger.add(ts, desc, str(path))

        return desc

    def search(self, query: str) -> list[dict]:
        """Query Cognee's unified memory and return results."""
        try:
            from cognee import SearchType
            raw_results = _run_async(
                cognee.search(
                    query_text=query,
                    datasets=["context_memory"],
                    query_type=SearchType.CHUNKS,
                )
            )

            results = []
            for r in raw_results:
                text = _extract_text(r)
                image_path = _extract_image_path(text)
                results.append({
                    "path": image_path,
                    "text": text,
                    "score": 1.0,
                })

            return results[:3]

        except Exception as exc:
            print(f"[Cognee] Search error: {exc}", file=sys.stderr)
            return []

    def ask(self, query: str) -> dict:
        """Full RAG: search Cognee memory → generate answer with local Gemma4."""
        results = self.search(query)
        if not results:
            return {
                "answer": "I couldn't find any relevant memories. "
                          "Try taking some screenshots first!",
                "sources": [],
            }

        ctx = "\n".join(
            f"- {r['text'][:800]}" for r in results if r["text"].strip()
        )
        if not ctx:
            return {
                "answer": "I found screenshots but they had no extractable text.",
                "sources": results,
            }

        try:
            llm = self._llm()

            messages = [
                {
                    "role": "system",
                    "content": (
                        "You are a helpful memory assistant. Answer the user's "
                        "question using ONLY the provided memories. Be "
                        "conversational and concise. If you don't know the "
                        "answer, say so."
                    ),
                },
                {
                    "role": "user",
                    "content": f"Here are my memories:\n{ctx}\n\nQuestion: {query}",
                },
            ]

            resp = llm.create_chat_completion(
                messages=messages,
                max_tokens=512,
                temperature=0.3,
                repeat_penalty=1.2,
                stream=True,
            )

            full_answer = ""
            for chunk in resp:
                if "choices" in chunk and len(chunk["choices"]) > 0:
                    delta = chunk["choices"][0].get("delta", {})
                    if "content" in delta:
                        text = delta["content"]
                        full_answer += text
                        _send({
                            "status": "success",
                            "action": "ask_chunk",
                            "chunk": text,
                            "query": query,
                        })

            answer = full_answer.strip()
            if not answer:
                raise ValueError("LLM generated an empty response")

        except Exception as exc:
            # Fallback: present the extracted memories directly (no LLM needed)
            parts = []
            for i, r in enumerate(results, 1):
                t = r["text"].strip()
                if t:
                    # Clean up some formatting
                    t_clean = t.replace("nbsp", "").strip()
                    parts.append(f"**Memory {i}:**\n{t_clean[:600]}")
            if parts:
                answer = (
                    f"Here are the memories I found for \"{query}\":\n\n"
                    + "\n\n".join(parts)
                )
            else:
                answer = f"Error generating answer: {exc}"

        return {"answer": answer, "sources": results}

    # ── Sync-compatible helpers ──────────────────────────────────────

    def get_entry_count(self) -> int:
        """Return total number of stored memories."""
        return self._ledger.count()

    def get_all_entries(self) -> list[dict]:
        """Return all memory entries (sorted newest-first)."""
        return self._ledger.get_all()

    def get_dedup_keys(self) -> set:
        """Return text prefixes for deduplication during sync."""
        return self._ledger.get_dedup_keys()

    def import_text_entry(self, text: str):
        """Import a single text entry (e.g. from sync). Adds to Cognee + ledger."""
        ts = datetime.now().isoformat()
        try:
            _run_async(cognee.add(text, dataset_name="context_memory"))
        except Exception as e:
            print(f"[Cognee] Import add error: {e}", file=sys.stderr)
        self._ledger.add(ts, text, "")

    def batch_cognify(self):
        """Run cognify on all pending data (call after batch imports)."""
        try:
            _run_async(cognee.cognify())
            print("[Cognee] Batch cognify complete", file=sys.stderr)
        except Exception as e:
            print(f"[Cognee] Batch cognify error: {e}", file=sys.stderr)


# ── main event loop ─────────────────────────────────────────────────
def main():
    mgr = AIManager()

    # Start the sync HTTP server in a background thread
    try:
        from sync_server import set_ai_manager, start_sync_server, get_local_ip, SYNC_PORT
        set_ai_manager(mgr)
        start_sync_server()
    except Exception as exc:
        print(f"[SyncServer] Failed to import/start: {exc}", file=sys.stderr)

    while True:
        req = _recv()
        if req is None:            # stdin closed → exit
            break
        if req.get("_skip"):       # blank line, keep reading
            continue
        try:
            action = req.get("action", "")

            if action == "process":
                path = req["path"]
                user_note = req.get("user_note", "")
                desc = mgr.process_image(path, user_note=user_note)

                _send({"status": "success", "action": "process",
                       "path": path, "description": desc})

            elif action == "search":
                q = req["query"]
                _send({"status": "success", "action": "search",
                       "query": q, "results": mgr.search(q)})

            elif action == "get_all_memories":
                try:
                    memories = mgr.get_all_entries()
                    _send({"status": "success", "action": "get_all_memories",
                           "memories": memories})
                except Exception as e:
                    _send({"status": "error", "action": "get_all_memories",
                           "message": str(e)})

            elif action == "delete_memory":
                timestamp = req.get("timestamp")
                if not timestamp:
                    _send({"status": "error", "action": "delete_memory",
                           "message": "Missing timestamp"})
                    continue
                try:
                    mgr._ledger.delete_by_timestamp(timestamp)
                    _send({"status": "success", "action": "delete_memory",
                           "timestamp": timestamp})
                except Exception as e:
                    _send({"status": "error", "action": "delete_memory",
                           "message": str(e)})

            elif action == "ask":
                q = req["query"]
                out = mgr.ask(q)
                _send({"status": "success", "action": "ask",
                       "query": q, "answer": out["answer"],
                       "sources": out["sources"]})

            elif action == "set_gpu_mode":
                use_gpu = req.get("use_gpu", False)
                mgr.set_gpu_mode(use_gpu)
                _send({"status": "success", "action": "set_gpu_mode",
                       "use_gpu": use_gpu})

            elif action == "toggle_auto_sync":
                enabled = req.get("enabled", True)
                set_auto_sync_enabled(enabled)
                _send({"status": "success", "action": "toggle_auto_sync",
                       "enabled": enabled})

            elif action == "sync_status":
                try:
                    ip = get_local_ip()
                    port = SYNC_PORT
                    paired_ip = get_paired_ip()
                except Exception:
                    ip = "unknown"
                    port = 8473
                    paired_ip = None
                count = mgr.get_entry_count()
                _send({"status": "success", "action": "sync_status",
                       "ip": ip, "port": port, "entryCount": count,
                       "pairedIp": paired_ip,
                       "autoSyncEnabled": get_auto_sync_enabled()})

            elif action == "sync_with":
                target_ip = req.get("ip", "").strip()
                target_port = req.get("port", 8473)
                base_url = f"http://{target_ip}:{target_port}"

                import urllib.request, urllib.error

                try:
                    # 1. Pull remote entries
                    pull_req = urllib.request.Request(f"{base_url}/sync/entries")
                    with urllib.request.urlopen(pull_req, timeout=10) as resp:
                        remote_data = json.loads(resp.read().decode())

                    remote_entries = remote_data.get("entries", [])
                    existing = mgr.get_dedup_keys()

                    imported = 0
                    skipped = 0
                    for entry in remote_entries:
                        text = entry.get("text", "")
                        text_key = text[:80].lower()
                        if text_key in existing:
                            skipped += 1
                            continue
                        mgr.import_text_entry(text)
                        existing.add(text_key)
                        imported += 1

                    # Batch cognify all imported entries at once
                    if imported > 0:
                        mgr.batch_cognify()

                    # 2. Push local entries to remote
                    local_entries = mgr.get_all_entries()
                    push_entries = []
                    for entry in local_entries:
                        ts_str = entry.get("timestamp", "")
                        try:
                            ts_epoch = int(
                                datetime.fromisoformat(ts_str).timestamp() * 1000
                            )
                        except Exception:
                            ts_epoch = 0
                        push_entries.append({
                            "text": entry.get("text", ""),
                            "packageName": "pc",
                            "timestamp": ts_epoch,
                            "screenshotFilename": "",
                            "sourceDevice": "pc",
                        })

                    push_body = json.dumps({"entries": push_entries}).encode("utf-8")
                    push_req = urllib.request.Request(
                        f"{base_url}/sync/entries",
                        data=push_body,
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(push_req, timeout=30) as resp:
                        push_result = json.loads(resp.read().decode())

                    exported = push_result.get("imported", 0)

                    # Pair successfully
                    save_paired_ip(target_ip)

                    _send({"status": "success", "action": "sync_with",
                           "imported": imported, "exported": exported,
                           "skipped": skipped})

                except urllib.error.URLError as e:
                    _send({"status": "error", "action": "sync_with",
                           "message": f"Cannot reach {base_url}: {e.reason}"})
                except Exception as e:
                    _send({"status": "error", "action": "sync_with",
                           "message": str(e)})

            else:
                _send({"status": "error",
                       "message": f"Unknown action: {action}"})

        except Exception:
            _send({"status": "error", "message": traceback.format_exc()})


if __name__ == "__main__":
    main()
