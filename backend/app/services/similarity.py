"""How alike two short texts are, from -1 to 1, by the sentence model all-MiniLM-L6-v2. Runs on onnxruntime, without PyTorch."""

import os
import threading
from pathlib import Path

import httpx
import numpy as np

from app.core.config import settings

SOURCE = (
    "https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/resolve/c9745ed1d9f207416be6d2e6f8de32d1f16199bf/"
)
MAX_TOKENS = 256  # the length the model's authors set; the rest of a text is ignored

_loading = threading.Lock()
_model = None


def _file(name: str) -> str:
    """The model file in SIMILARITY_MODEL_DIR. Downloads it the first time (90 MB)."""
    path = Path(settings.SIMILARITY_MODEL_DIR) / name
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        new = path.with_name(path.name + ".new")
        with httpx.stream("GET", SOURCE + name, follow_redirects=True, timeout=60) as answer, open(new, "wb") as f:
            answer.raise_for_status()
            for part in answer.iter_bytes():
                f.write(part)
        os.replace(new, path)
    return str(path)


def load():
    """One tokenizer and one model for all jobs."""
    global _model
    with _loading:
        if _model is None:
            import onnxruntime
            from tokenizers import Tokenizer

            tokenizer = Tokenizer.from_file(_file("tokenizer.json"))
            tokenizer.enable_truncation(MAX_TOKENS)
            tokenizer.enable_padding()
            _model = tokenizer, onnxruntime.InferenceSession(
                _file("onnx/model.onnx"), providers=["CPUExecutionProvider"]
            )
        return _model


def similarity(first: str, second: str) -> float:
    tokenizer, session = load()
    texts = tokenizer.encode_batch([str(first).strip(), str(second).strip()])
    mask = np.array([t.attention_mask for t in texts], dtype=np.int64)
    words = session.run(
        None,
        {
            "input_ids": np.array([t.ids for t in texts], dtype=np.int64),
            "attention_mask": mask,
            "token_type_ids": np.array([t.type_ids for t in texts], dtype=np.int64),
        },
    )[0]
    # The mean of the words of each text, without the padding, then the cosine of the angle between the two
    a, b = (words * mask[..., None]).sum(axis=1) / mask.sum(axis=1, keepdims=True)
    return float(a @ b / (np.linalg.norm(a) * np.linalg.norm(b)))
