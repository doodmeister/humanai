"""Local CPU embeddings (SPEC 3): pinned ONNX sentence models behind one `EmbeddingProvider`.

Models are provisioned explicitly (`python -m humanai.embedding provision`): pinned revision, at most
`download_attempts` bounded downloads, SHA-256 verified. Nothing downloads at runtime, so an offline
profile works after provisioning. One shared session per model; inference is serialized by a lock
(the bounded embedding worker) and ONNX Runtime threads are capped by settings.
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
import urllib.request
from pathlib import Path

import numpy as np

from humanai.settings import EmbeddingModelS, Layout, Settings


class EmbeddingUnavailable(Exception):
    """Model files missing or invalid: maps to `degraded` (missing capability: embeddings)."""


def model_dir(layout: Layout, m: EmbeddingModelS) -> Path:
    return layout.models / m.repo.replace("/", "__") / m.revision


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def provision(s: Settings, layout: Layout, name: str, say=print) -> Path:
    m = s.embedding.models[name]
    d = model_dir(layout, m)
    for rel, sha in m.files.items():
        dest = d / rel
        if dest.exists() and _sha256(dest) == sha:
            say(f"  {name}: {rel} present, SHA-256 OK")
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        url = f"{s.embedding.hub_url}/{m.repo}/resolve/{m.revision}/{rel}"
        part = dest.with_name(dest.name + ".part")
        for attempt in range(1, s.embedding.download_attempts + 1):
            try:
                t0 = time.monotonic()
                with urllib.request.urlopen(url, timeout=s.embedding.download_timeout_seconds) as r, part.open("wb") as f:
                    while b := r.read(1 << 20):
                        f.write(b)
                got = _sha256(part)
                if got != sha:
                    raise EmbeddingUnavailable(f"{rel}: SHA-256 {got} != pinned {sha}")
                os.replace(part, dest)
                say(f"  {name}: {rel} downloaded in {time.monotonic() - t0:.1f}s, SHA-256 OK")
                break
            except Exception as e:
                part.unlink(missing_ok=True)
                say(f"  {name}: {rel} attempt {attempt}/{s.embedding.download_attempts} failed: {e}")
                if attempt == s.embedding.download_attempts:
                    raise EmbeddingUnavailable(f"could not provision {m.repo}@{m.revision}/{rel}: {e}") from None
    return d


class EmbeddingProvider:
    def __init__(self, s: Settings, layout: Layout, name: str | None = None):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.name = name or s.embedding.active
        m = self.cfg = s.embedding.models[self.name]
        d = model_dir(layout, m)
        for rel, sha in m.files.items():
            if not (d / rel).exists():
                raise EmbeddingUnavailable(f"{self.name}: {d / rel} missing; run `uv run python -m humanai.embedding provision`")
            if _sha256(d / rel) != sha:
                raise EmbeddingUnavailable(f"{self.name}: {d / rel} fails its pinned SHA-256; re-run provisioning")
        self.version = f"{m.repo}@{m.revision}"
        self.dim, self.batch_size = m.dim, s.embedding.batch_size
        self.tok = Tokenizer.from_file(str(d / "tokenizer.json"))
        self.tok.enable_truncation(s.embedding.max_tokens)
        self.tok.enable_padding()
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = s.embedding.intra_op_threads
        # read the bytes ourselves: ORT on Windows mishandles some non-ASCII model paths
        self.sess = ort.InferenceSession((d / "onnx" / "model.onnx").read_bytes(), opts,
                                         providers=["CPUExecutionProvider"])
        self.inputs = {i.name for i in self.sess.get_inputs()}
        self._lock = threading.Lock()

    def embed(self, texts: list[str], query: bool = False) -> np.ndarray:
        """L2-normalized float32 vectors, shape (len(texts), dim)."""
        if query and self.cfg.query_prefix:
            texts = [self.cfg.query_prefix + t for t in texts]
        out = []
        for i in range(0, len(texts), self.batch_size):
            enc = self.tok.encode_batch(texts[i:i + self.batch_size])
            mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
            feed = {"input_ids": np.array([e.ids for e in enc], dtype=np.int64), "attention_mask": mask,
                    "token_type_ids": np.array([e.type_ids for e in enc], dtype=np.int64)}
            with self._lock:
                hidden = self.sess.run(None, {k: v for k, v in feed.items() if k in self.inputs})[0]
            if self.cfg.pooling == "cls":
                v = hidden[:, 0]
            else:
                w = mask[..., None].astype(np.float32)
                v = (hidden * w).sum(1) / np.clip(w.sum(1), 1e-9, None)
            out.append(v / np.clip(np.linalg.norm(v, axis=1, keepdims=True), 1e-12, None))
        if not out:
            return np.zeros((0, self.dim), dtype=np.float32)
        res = np.vstack(out).astype(np.float32)
        if res.shape[1] != self.dim:
            raise EmbeddingUnavailable(f"{self.name}: model returned dim {res.shape[1]}, expected {self.dim}")
        return res


_SHARED: dict[tuple[str, str], EmbeddingProvider] = {}
_SHARED_LOCK = threading.Lock()


def shared(s: Settings, layout: Layout, name: str | None = None) -> EmbeddingProvider:
    """One loaded model per (install, model) in this process: no repeated model loading."""
    key = (str(layout.root), name or s.embedding.active)
    with _SHARED_LOCK:
        if key not in _SHARED:
            _SHARED[key] = EmbeddingProvider(s, layout, key[1])
        return _SHARED[key]


def chunks(text: str, size: int, overlap: int, limit: int) -> tuple[list[str], bool]:
    """Bounded character windows; returns (chunks, truncated)."""
    if len(text) <= size:
        return [text], False
    step = size - overlap
    out = [text[i:i + size] for i in range(0, len(text), step)]
    out = [c for c in out if c.strip()]
    return out[:limit], len(out) > limit
