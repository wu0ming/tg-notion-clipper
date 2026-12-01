"""Optional, CPU-only retrieval of review candidates from timestamped local source text."""
import math
from pathlib import Path
import re
import unicodedata

from video_evidence import SPAN, _targets, clean_instruction, evidence_conflicts

PROMPT = "为这个句子生成表示以用于检索相关文章："
MIN_SIMILARITY = 0.60
MAX_ROWS = 2048
NON_ANCHORS = set("在的要和这个了让把着是动作做")


def _anchors(text: str) -> set[str]:
    text = unicodedata.normalize("NFKC", text).casefold()
    return set(re.findall(r"[\u3400-\u9fff]|[a-z0-9]+", text)) - NON_ANCHORS


def rank_for_review(query, rows, scores, *, limit=3):
    """A rank is never proof of a demonstration; retain the exact source line with its time."""
    found = []
    anchors = _anchors(query)
    for row, score in sorted(zip(rows, scores), key=lambda item: -item[1]):
        if not math.isfinite(score) or score < MIN_SIMILARITY:
            continue
        if evidence_conflicts(query, row["text"]) or len(anchors & _anchors(row["text"])) < 2:
            continue
        if found and score < found[0]["similarity"] - 0.06:
            break
        if any(abs(row["start_sec"] - hit["start_sec"]) < 8 or row["text"] == hit["quote"] for hit in found):
            continue
        found.append({"start_sec": row["start_sec"], "source": row["source"], "quote": row["text"],
                      "similarity": round(float(score), 4), "status": "待人工核对"})
        if len(found) >= limit:
            break
    return found


def _scores(directory: Path, query: str, rows):
    try:
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer
    except ImportError as exc:
        raise ValueError("语义检索需要安装 requirements-local-semantic.txt") from exc

    tokenizer_file = directory / "tokenizer.json"
    model_file = directory / "onnx" / "model_quantized.onnx"
    if not tokenizer_file.is_file() or not model_file.is_file():
        raise ValueError("语义模型目录缺少 tokenizer.json 或 onnx/model_quantized.onnx")
    tokenizer = Tokenizer.from_file(str(tokenizer_file))
    tokenizer.enable_padding()
    tokenizer.enable_truncation(max_length=64)
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(str(model_file), options, providers=["CPUExecutionProvider"])
    input_names = {item.name for item in session.get_inputs()}

    def encode(texts):
        tokens = tokenizer.encode_batch(texts)
        ids = np.asarray([item.ids for item in tokens], dtype="int64")
        mask = np.asarray([item.attention_mask for item in tokens], dtype="int64")
        features = {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)}
        # bge-small-zh-v1.5 uses L2-normalized CLS vectors, not mean-pooled hidden states.
        vectors = session.run(None, {key: features[key] for key in input_names})[0][:, 0, :]
        return vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12)

    vector = encode([PROMPT + query])[0]
    scores = []
    for offset in range(0, len(rows), 16):
        scores.extend((encode([r["text"][:300] for r in rows[offset:offset + 16]]) @ vector).tolist())
    return scores


def find_candidates(directory: Path, request: str, segments, chapters, caption_source: str, duration: float):
    """Only explicit targets with timed text are eligible; the model is never downloaded at runtime."""
    instruction = clean_instruction(request)
    if SPAN.search(instruction):
        return []
    terms = _targets(instruction)
    if not terms:
        return []
    query = " ".join(terms)[:160]
    rows = []
    for items, source in ((chapters, "章节"), (segments, caption_source)):
        for item in items:
            text = str(item.get("title") or item.get("text") or "").strip()
            try:
                start = float(item["start_sec"])
            except (KeyError, ValueError, TypeError, OverflowError):
                continue
            if text and 0 <= start < duration:
                rows.append({"start_sec": start, "source": source, "text": text})
    if not rows:
        return []
    if len(rows) > MAX_ROWS:
        rows.sort(key=lambda row: row["start_sec"])
        rows = [rows[round(i * (len(rows) - 1) / (MAX_ROWS - 1))] for i in range(MAX_ROWS)]
    return rank_for_review(query, rows, _scores(directory, query, rows))
