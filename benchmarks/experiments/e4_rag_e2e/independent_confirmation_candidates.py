"""Build BGE-M3-only R0 rankings for E4's historical and independent cohorts.

The archived ``plain_small`` arm was reranked and is not a BGE-only baseline.
This runner recomputes its candidate ranking with cached BGE-M3 embeddings and
keeps the historical ``heading_fill`` record byte-for-byte at the JSON value
level for the 200-question cohort.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import sys
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
DEFAULT_DATA = ROOT / "data/external/rag-public-20261021/musique/extracted/data"
DEFAULT_SCOPE = ROOT / "docs/reviews/evidence/exp-e4/independent-confirmation-scope-1214.json"
DEFAULT_HISTORICAL = (
    ROOT / "benchmarks/public_rag/results/consumer-rag-20261023/confirmation-candidates-1/run.jsonl"
)
DEFAULT_HISTORICAL_META = DEFAULT_HISTORICAL.with_name("meta.json")
DEFAULT_OUTPUT = (
    ROOT / "benchmarks/experiments/e4_rag_e2e/results/independent-confirmation-candidates-20261217"
)
SOURCE_SHA256 = "15fa63794d18a94ce12411aca6e2327e65b6e83b0b1490efab3f1962e48abf3b"
RANKING_SIZE = 20
CHUNK_CHARS = 900
CHUNK_OVERLAP = 150
BATCH_SIZE = 8
QWEN_MODEL_ID = "Qwen/Qwen3-Reranker-0.6B"
QWEN_REVISION = "52857768aa4d06ae51b9fae1572a90ef18082be5"
QWEN_MODEL_SHA256 = "27cd75a405b9c1b46b59abfd88aaa209e6fed2a1972cde9b70e7659537c5e65b"
QWEN_RERANK_BATCH_SIZE = 4
QWEN_MAX_LENGTH = 8192


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, start=1):
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid JSON in {path} line {line_number}") from exc
            if not isinstance(value, dict):
                raise ValueError(f"non-object row in {path} line {line_number}")
            rows.append(value)
    return rows


def load_unlabelled_cases(data_dir: Path) -> tuple[dict[str, dict], dict[str, list[dict]]]:
    """Read only question text and candidate paragraph text from MuSiQue dev."""
    path = data_dir / "musique_ans_v1.0_dev.jsonl"
    queries: dict[str, dict] = {}
    units_by_case: dict[str, list[dict]] = defaultdict(list)
    occurrences: dict[str, int] = defaultdict(int)
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, start=1):
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid dataset JSON at line {line_number}") from exc
            query_id = row.get("id")
            question = row.get("question")
            paragraphs = row.get("paragraphs")
            if not isinstance(query_id, str) or not query_id:
                raise ValueError(f"dataset line {line_number} has no query id")
            if not isinstance(question, str) or not question.strip():
                raise ValueError(f"dataset line {line_number} has no question text")
            if not isinstance(paragraphs, list):
                raise ValueError(f"dataset line {line_number} has no candidate paragraphs")
            occurrence = occurrences[query_id]
            occurrences[query_id] += 1
            case_id = query_id if occurrence == 0 else f"{query_id}::{occurrence + 1}"
            if case_id in queries:
                raise ValueError(f"duplicate MuSiQue case id {case_id}")
            queries[case_id] = {"query_id": query_id, "case_id": case_id, "query": question}
            for paragraph in paragraphs:
                if not isinstance(paragraph, dict):
                    raise ValueError(f"dataset line {line_number} has an invalid paragraph")
                ordinal = paragraph.get("idx")
                title = paragraph.get("title")
                text = paragraph.get("paragraph_text")
                if (
                    type(ordinal) is not int
                    or not isinstance(title, str)
                    or not isinstance(text, str)
                ):
                    raise ValueError(f"dataset line {line_number} has an invalid paragraph field")
                units_by_case[case_id].append(
                    {
                        "document_id": f"{case_id}::paragraph::{ordinal}",
                        "ordinal": ordinal,
                        "title": title,
                        "text": text,
                    }
                )
    return queries, units_by_case


def make_chunks(units: list[dict]) -> list[dict]:
    from benchmarks.public_rag.scenario_runner import chunks

    return chunks(units, heading=False, size=CHUNK_CHARS, overlap=CHUNK_OVERLAP)


def bge_snapshot(cache: Path) -> tuple[Path, str]:
    refs = cache / "models--BAAI--bge-m3" / "refs" / "main"
    if not refs.is_file():
        raise FileNotFoundError(f"BGE-M3 cached revision ref missing: {refs}")
    revision = refs.read_text(encoding="utf-8").strip()
    snapshot = cache / "models--BAAI--bge-m3" / "snapshots" / revision
    if not revision or not (snapshot / "modules.json").is_file():
        raise FileNotFoundError(f"BGE-M3 snapshot is incomplete: {snapshot}")
    return snapshot, revision


def build_bge_rankings(embedder, queries: dict[str, dict], units_by_case: dict[str, list[dict]]):
    rankings: dict[str, list[dict]] = {}
    elapsed_seconds = 0.0
    for index, (case_id, query) in enumerate(queries.items(), start=1):
        units = units_by_case.get(case_id, [])
        candidate_chunks = make_chunks(units)
        if not candidate_chunks:
            raise ValueError(f"no candidate chunks for {case_id}")
        started = time.perf_counter()
        query_vector = np.asarray(embedder.embed_query(query["query"]), dtype=np.float32)
        chunk_vectors = np.asarray(
            embedder.embed_documents([chunk["text"] for chunk in candidate_chunks]),
            dtype=np.float32,
        )
        if query_vector.shape != (1024,) or chunk_vectors.shape != (len(candidate_chunks), 1024):
            raise ValueError(f"BGE-M3 returned an unexpected vector shape for {case_id}")
        if not np.isfinite(query_vector).all() or not np.isfinite(chunk_vectors).all():
            raise ValueError(f"BGE-M3 returned non-finite vectors for {case_id}")
        scores = chunk_vectors @ query_vector
        if not np.isfinite(scores).all():
            raise ValueError(f"BGE-M3 returned non-finite scores for {case_id}")
        order = sorted(range(len(candidate_chunks)), key=lambda i: (-float(scores[i]), i))
        rankings[case_id] = [
            {
                "chunk_id": candidate_chunks[i]["chunk_id"],
                "document_id": candidate_chunks[i]["document_id"],
                # Consumer replay reads the numeric field named rerank_score.
                # The accompanying provenance identifies these as dense scores.
                "rerank_score": float(scores[i]),
            }
            for i in order[:RANKING_SIZE]
        ]
        elapsed_seconds += time.perf_counter() - started
        if index % 20 == 0 or index == len(queries):
            print(f"BGE-M3 dense rankings {index}/{len(queries)}", flush=True)
    return rankings, elapsed_seconds


def output_rows(
    case_ids: list[str],
    queries: dict[str, dict],
    rankings: dict[str, list[dict]],
    historical_rows: dict[str, dict] | None = None,
) -> list[dict]:
    rows = []
    for case_id in case_ids:
        query = queries[case_id]
        row = {
            "query_id": query["query_id"],
            "case_id": case_id,
            "arms": {"plain_small": {"rerank_ranking": rankings[case_id]}},
        }
        if historical_rows is not None:
            old = historical_rows[case_id]
            row["group_id"] = old["group_id"]
            row["hops"] = old.get("hops")
            # Preserve the cached comparison arm exactly as recorded.
            row["arms"]["heading_fill"] = old["arms"]["heading_fill"]
        rows.append(row)
    return rows


def write_jsonl(path: Path, rows: list[dict]) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


def load_r0_cohorts(output: Path) -> tuple[list[dict], list[dict]]:
    historical = read_jsonl(output / "historical-200.jsonl")
    independent = read_jsonl(output / "independent-120.jsonl")
    if len(historical) != 200 or len(independent) != 120:
        raise ValueError("existing BGE-only candidate files must contain 200 and 120 rows")
    for rows in (historical, independent):
        if len({row.get("query_id") for row in rows}) != len(rows):
            raise ValueError("duplicate query IDs in BGE-only candidate files")
        for row in rows:
            ranking = row.get("arms", {}).get("plain_small", {}).get("rerank_ranking")
            if not isinstance(ranking, list) or not ranking:
                raise ValueError(f"BGE-only R0 ranking missing for {row.get('query_id')}")
    return historical, independent


def load_qwen_reranker(model_path: Path):
    if not model_path.is_dir():
        raise FileNotFoundError(f"local Qwen3 model directory is missing: {model_path}")
    weights = model_path / "model.safetensors"
    if not weights.is_file():
        raise FileNotFoundError(f"Qwen3 safetensors are not installed yet: {weights}")
    actual_sha = sha256_file(weights)
    if actual_sha != QWEN_MODEL_SHA256:
        raise ValueError("local Qwen3 model.safetensors does not match the pinned HF SHA256")
    required = ("config.json", "tokenizer.json", "tokenizer_config.json")
    if any(not (model_path / name).is_file() for name in required):
        raise FileNotFoundError("local Qwen3 tokenizer/config files are incomplete")

    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is required for the pinned local Qwen3 reranker run")
    torch.cuda.empty_cache()
    tokenizer = AutoTokenizer.from_pretrained(
        model_path, local_files_only=True, padding_side="left"
    )
    model = (
        AutoModelForCausalLM.from_pretrained(
            model_path,
            local_files_only=True,
            torch_dtype=torch.float16,
            low_cpu_mem_usage=True,
        )
        .to("cuda")
        .eval()
    )
    token_no = tokenizer.convert_tokens_to_ids("no")
    token_yes = tokenizer.convert_tokens_to_ids("yes")
    if token_no == token_yes or token_no is None or token_yes is None:
        raise ValueError("Qwen3 tokenizer does not expose the expected yes/no tokens")
    return torch, tokenizer, model, token_no, token_yes, actual_sha


def qwen3_scores(
    torch, tokenizer, model, token_no: int, token_yes: int, query: str, passages: list[str]
) -> list[float]:
    instruction = "Given a web search query, retrieve relevant passages that answer the query"
    system_prefix = (
        "<|im_start|>system\nJudge whether the Document meets the requirements based on the "
        'Query and the Instruct provided. Note that the answer can only be "yes" or "no".'
        "<|im_end|>\n<|im_start|>user\n"
    )
    assistant_suffix = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
    prefix_tokens = tokenizer.encode(system_prefix, add_special_tokens=False)
    suffix_tokens = tokenizer.encode(assistant_suffix, add_special_tokens=False)
    prefix = f"<Instruct>: {instruction}\n<Query>: {query}\n<Document>: "
    available_length = QWEN_MAX_LENGTH - len(prefix_tokens) - len(suffix_tokens)
    encoded_rows = tokenizer(
        [prefix + passage for passage in passages],
        padding=False,
        truncation="longest_first",
        max_length=available_length,
        return_attention_mask=False,
    )
    features = [
        {"input_ids": prefix_tokens + ids + suffix_tokens} for ids in encoded_rows["input_ids"]
    ]
    batch = tokenizer.pad(features, padding=True, return_tensors="pt")
    batch = {key: value.to("cuda") for key, value in batch.items()}
    with torch.inference_mode():
        output = model(**batch, logits_to_keep=1)
    final_logits = output.logits[:, -1, :]
    scores = (final_logits[:, token_yes] - final_logits[:, token_no]).float().cpu().tolist()
    if len(scores) != len(passages) or not all(math.isfinite(score) for score in scores):
        raise ValueError("Qwen3 returned missing or non-finite reranker logits")
    return scores


def qwen_rank_cohort(
    torch,
    tokenizer,
    model,
    token_no,
    token_yes,
    rows: list[dict],
    chunks_by_case: dict[str, dict[str, dict]],
) -> tuple[list[dict], float]:
    started = time.perf_counter()
    ranked_rows = []
    for index, row in enumerate(rows, start=1):
        case_id = row["case_id"]
        r0 = row["arms"]["plain_small"]["rerank_ranking"]
        chunks = chunks_by_case[case_id]
        selected_chunks = []
        for item in r0:
            chunk = chunks.get(item["chunk_id"])
            if chunk is None or chunk["document_id"] != item["document_id"]:
                raise ValueError(f"R0 candidate text/source mismatch for {case_id}")
            selected_chunks.append(chunk)
        scores = []
        for offset in range(0, len(selected_chunks), QWEN_RERANK_BATCH_SIZE):
            batch_chunks = selected_chunks[offset : offset + QWEN_RERANK_BATCH_SIZE]
            scores.extend(
                qwen3_scores(
                    torch,
                    tokenizer,
                    model,
                    token_no,
                    token_yes,
                    row["query"],
                    [chunk["text"] for chunk in batch_chunks],
                )
            )
        order = sorted(range(len(r0)), key=lambda i: (-scores[i], i))
        output = {
            "query_id": row["query_id"],
            "case_id": case_id,
            "group_id": row.get("group_id"),
            "arms": {
                "plain_small": {"rerank_ranking": r0},
                "qwen3_rerank": {
                    "rerank_ranking": [
                        {
                            "chunk_id": r0[i]["chunk_id"],
                            "document_id": r0[i]["document_id"],
                            "rerank_score": scores[i],
                        }
                        for i in order
                    ]
                },
            },
        }
        ranked_rows.append(output)
        if index % 20 == 0 or index == len(rows):
            print(f"Qwen3 reranked {index}/{len(rows)} cases", flush=True)
    return ranked_rows, time.perf_counter() - started


def independent_group_ids(args, independent_rows: list[dict]) -> dict[str, str]:
    """Derive groups globally, then project them onto the frozen sample."""
    from benchmarks.public_rag.musique_data import load_musique
    from benchmarks.public_rag.scenario_runner import support_overlap_groups

    loaded = load_musique(args.data, "dev", variant="ans")
    wanted_ids = {row["query_id"] for row in independent_rows}
    groups = support_overlap_groups(loaded["queries"], loaded["documents"])
    groups = {query_id: groups[query_id] for query_id in wanted_ids if query_id in groups}
    if set(groups) != wanted_ids:
        raise ValueError(
            "could not derive a support-overlap bootstrap group for each selected case"
        )
    return groups


def canonical_candidate_sha256(candidates: list[dict]) -> str:
    payload = json.dumps(candidates, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def write_cohort_json(path: Path, value: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".partial")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def run_qwen(args: argparse.Namespace) -> dict:
    if not args.output.is_dir():
        raise FileNotFoundError("BGE-only candidates must be generated before the Qwen3 stage")
    historical, independent = load_r0_cohorts(args.output)
    cohorts = {
        "frozen-200": historical,
        "independent-120": independent,
    }
    selected = list(cohorts) if args.scope == "both" else [args.scope]
    selected_rows = [row for name in selected for row in cohorts[name]]

    historical_source = {row["query_id"]: row for row in read_jsonl(args.historical)}
    for row in selected_rows:
        query_id = row["query_id"]
        if query_id not in historical_source and row not in independent:
            raise ValueError(f"unexpected candidate row {query_id}")
        row["query"] = None
    all_queries, units_by_case = load_unlabelled_cases(args.data)
    query_by_id = {query["query_id"]: query for query in all_queries.values()}
    for row in selected_rows:
        query = query_by_id.get(row["query_id"])
        if query is None:
            raise ValueError(f"MuSiQue question missing for {row['query_id']}")
        row["query"] = query["query"]
    chunks_by_case = {
        row["case_id"]: {
            chunk["chunk_id"]: chunk for chunk in make_chunks(units_by_case[row["case_id"]])
        }
        for row in selected_rows
    }

    torch, tokenizer, model, token_no, token_yes, qwen_sha = load_qwen_reranker(args.qwen)
    generated = {}
    for name in selected:
        generated[name], elapsed = qwen_rank_cohort(
            torch, tokenizer, model, token_no, token_yes, cohorts[name], chunks_by_case
        )
        for row in generated[name]:
            row.pop("query", None)
        generated[name + "_seconds"] = elapsed
    del model
    torch.cuda.empty_cache()

    historical_meta = json.loads(args.historical_meta.read_text(encoding="utf-8"))
    outputs = {}
    for name in selected:
        candidates = generated[name]
        if name == "independent-120":
            groups = independent_group_ids(args, candidates)
            for row in candidates:
                row["group_id"] = groups[row["query_id"]]
        candidate_hash = canonical_candidate_sha256(candidates)
        payload = {
            "scope": name,
            "r0_selection": "bge_dense_only",
            "r1_selection": "qwen3_rerank",
            "candidate_sha256": candidate_hash,
            "candidate_sha256_basis": (
                "canonical UTF-8 JSON of candidates array, sorted object keys "
                "and compact separators"
            ),
            "source_sha256": SOURCE_SHA256,
            "source": "musique_ans_v1.0_dev.jsonl",
            "models": {
                "r0": {
                    "model": "BAAI/bge-m3",
                    "revision": json.loads(
                        (args.output / "provenance.json").read_text(encoding="utf-8")
                    )["r0"]["cached_revision"],
                    "score_semantics": "normalized BGE-M3 dense dot product",
                },
                "r1": {
                    "model": QWEN_MODEL_ID,
                    "revision": QWEN_REVISION,
                    "local_model_path": str(args.qwen),
                    "weights_sha256": qwen_sha,
                    "device": "cuda",
                    "score_semantics": "yes-minus-no final-token raw logit difference",
                    "instruction": (
                        "Given a web search query, retrieve relevant passages "
                        "that answer the query"
                    ),
                    "max_length": QWEN_MAX_LENGTH,
                    "batch_size": QWEN_RERANK_BATCH_SIZE,
                    "dtype": "float16",
                    "logits_to_keep": 1,
                },
            },
            "candidate_count": len(candidates),
            "candidates": candidates,
        }
        path = args.output / f"{name}.json"
        write_cohort_json(path, payload)
        outputs[name] = {
            "path": str(path),
            "candidate_sha256": candidate_hash,
            "candidate_count": len(candidates),
            "qwen_rerank_seconds": round(generated[name + "_seconds"], 3),
        }
    return {
        "status": "QWEN3_R1_CANDIDATES_GENERATED",
        "scopes": outputs,
        "qwen_model": QWEN_MODEL_ID,
        "qwen_revision": QWEN_REVISION,
        "qwen_weights_sha256": qwen_sha,
        "historical_heading_fill_model_in_archive": historical_meta.get("model", {}).get(
            "reranker"
        ),
        "historical_heading_fill_preserved_in_original_r0_artifact": True,
    }


def refresh_independent_groups(args: argparse.Namespace) -> dict:
    path = args.output / "independent-120.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("scope") != "independent-120":
        raise ValueError("independent cohort output has an unexpected scope")
    groups = independent_group_ids(args, payload["candidates"])
    for row in payload["candidates"]:
        row["group_id"] = groups[row["query_id"]]
    receipt = json.loads(args.scope_file.read_text(encoding="utf-8"))
    group_count = len({row["group_id"] for row in payload["candidates"]})
    if group_count != receipt.get("selected_groups"):
        raise ValueError("global support-overlap groups differ from the frozen sample receipt")
    payload["candidate_sha256"] = canonical_candidate_sha256(payload["candidates"])
    payload["grouping"] = {
        "method": (
            "support-text overlap connected components over full MuSiQue dev, "
            "projected to frozen sample"
        ),
        "selected_group_count": group_count,
    }
    write_cohort_json(path, payload)
    return {
        "status": "INDEPENDENT_GROUPS_REFRESHED",
        "path": str(path),
        "selected_groups": group_count,
        "candidate_sha256": payload["candidate_sha256"],
    }


def run(args: argparse.Namespace) -> dict:
    scope = json.loads(args.scope_file.read_text(encoding="utf-8"))
    if scope.get("status") != "SAMPLE_FROZEN_NO_EXECUTION":
        raise ValueError("independent confirmation sample is not frozen")
    if scope.get("source", {}).get("sha256") != SOURCE_SHA256:
        raise ValueError("scope source digest differs from the registered MuSiQue dev source")
    actual_source_hash = sha256_file(args.data / "musique_ans_v1.0_dev.jsonl")
    if actual_source_hash != SOURCE_SHA256:
        raise ValueError("local MuSiQue dev data digest does not match the frozen source")

    historical_rows_list = read_jsonl(args.historical)
    if (
        len(historical_rows_list) != 200
        or len({row.get("query_id") for row in historical_rows_list}) != 200
    ):
        raise ValueError("expected the complete archived 200-question cohort")
    historical_rows = {row["query_id"]: row for row in historical_rows_list}
    historical_meta = json.loads(args.historical_meta.read_text(encoding="utf-8"))
    if historical_meta.get("queries") != 200 or historical_meta.get("split") != "dev":
        raise ValueError(
            "archived candidate metadata does not describe the 200-question dev cohort"
        )
    if any("heading_fill" not in row.get("arms", {}) for row in historical_rows_list):
        raise ValueError("historical cohort is missing its heading_fill comparison arm")

    frozen_ids = scope.get("selected_query_ids")
    if not isinstance(frozen_ids, list) or len(frozen_ids) != 120 or len(set(frozen_ids)) != 120:
        raise ValueError("frozen independent cohort must contain exactly 120 unique IDs")
    if set(frozen_ids) & set(historical_rows):
        raise ValueError("independent confirmation IDs overlap the historical 200-question cohort")

    all_queries, units_by_case = load_unlabelled_cases(args.data)
    by_query_id = {query["query_id"]: case_id for case_id, query in all_queries.items()}
    if len(by_query_id) != len(all_queries):
        raise ValueError("selected cohort contains ambiguous duplicate MuSiQue query IDs")
    missing = (set(historical_rows) | set(frozen_ids)) - set(by_query_id)
    if missing:
        raise ValueError(f"MuSiQue source is missing {len(missing)} registered query IDs")

    historical_case_ids = [by_query_id[query_id] for query_id in historical_rows]
    independent_case_ids = [by_query_id[query_id] for query_id in frozen_ids]
    selected_queries = {
        case_id: all_queries[case_id] for case_id in [*historical_case_ids, *independent_case_ids]
    }
    selected_units = {case_id: units_by_case[case_id] for case_id in selected_queries}

    cache = Path(os.environ.get("HF_HUB_CACHE", ROOT.parent / "hf_cache"))
    snapshot, revision = bge_snapshot(cache)
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["TOKENIZERS_PARALLELISM"] = "false"
    from packages.knowledge.adapters.embeddings import BgeM3DenseEmbedder

    embedder = BgeM3DenseEmbedder(
        model_name=str(snapshot), device="cuda", batch_size=BATCH_SIZE, expected_dimension=1024
    )
    embedder.warm()
    rankings, inference_seconds = build_bge_rankings(embedder, selected_queries, selected_units)

    if args.output.exists():
        raise FileExistsError(f"refusing to overwrite candidate output: {args.output}")
    args.output.mkdir(parents=True)
    historical_case_by_query = {query_id: by_query_id[query_id] for query_id in historical_rows}
    historical_output_rows = output_rows(
        list(historical_case_by_query.values()),
        all_queries,
        rankings,
        historical_rows={
            historical_case_by_query[qid]: row for qid, row in historical_rows.items()
        },
    )
    independent_output_rows = output_rows(independent_case_ids, all_queries, rankings)
    write_jsonl(args.output / "historical-200.jsonl", historical_output_rows)
    write_jsonl(args.output / "independent-120.jsonl", independent_output_rows)

    historical_meta_reranker = historical_meta.get("model", {}).get("reranker")
    provenance = {
        "status": "BGE_ONLY_R0_CANDIDATES_GENERATED",
        "created_at_utc": datetime.now(UTC).isoformat(),
        "source": {
            "file": "musique_ans_v1.0_dev.jsonl",
            "sha256": actual_source_hash,
            "case_count": scope["source"]["case_count"],
            "retrieval_input_projection": (
                "question text and question-local paragraph title/text only"
            ),
            "answer_support_decomposition_and_labels_read_for_retrieval": False,
        },
        "sample": {
            "selection_seed": scope["selection_seed"],
            "historical_200_count": len(historical_output_rows),
            "independent_120_count": len(independent_output_rows),
            "independent_query_ids_sha256": hashlib.sha256(
                "\n".join(frozen_ids).encode("utf-8")
            ).hexdigest(),
        },
        "r0": {
            "embedding_model": "BAAI/bge-m3",
            "cached_revision": revision,
            "snapshot_path": str(snapshot),
            "snapshot_modules_sha256": sha256_file(snapshot / "modules.json"),
            "device": str(embedder._device),
            "precision": "fp16 on CUDA as selected by BgeM3DenseEmbedder",
            "normalized_embeddings": True,
            "similarity": "dot product of normalized BGE-M3 query and chunk vectors",
            "chunk_chars": CHUNK_CHARS,
            "chunk_overlap_chars": CHUNK_OVERLAP,
            "heading_prefix": False,
            "top_k_chunks": RANKING_SIZE,
            "batch_size": BATCH_SIZE,
            "consumer_score_field": "arms.plain_small.rerank_ranking[].rerank_score",
            "consumer_score_field_semantics": (
                "actual BGE-M3 dense cosine similarity, not reranker output"
            ),
            "inference_seconds": round(inference_seconds, 3),
        },
        "historical_heading_fill": {
            "source_file": str(args.historical),
            "source_file_sha256": sha256_file(args.historical),
            "source_meta_file_sha256": sha256_file(args.historical_meta),
            "preserved_verbatim": True,
            "source_meta_reranker_model": historical_meta_reranker,
            "model_identity_matches_user_reported_qwen3": (
                isinstance(historical_meta_reranker, str)
                and "qwen3" in historical_meta_reranker.lower()
            ),
            "note": (
                "Cached heading_fill arm is preserved without modification. "
                "Its archived metadata is retained as the provenance authority."
            ),
        },
        "runtime": {
            "python": platform.python_version(),
            "numpy": np.__version__,
        },
    }
    (args.output / "provenance.json").write_text(
        json.dumps(provenance, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    completion = {
        "historical_200": len(historical_output_rows),
        "independent_120": len(independent_output_rows),
        "expected_r0_rankings": 320,
        "completed_r0_rankings": len(rankings),
    }
    if completion["completed_r0_rankings"] != completion["expected_r0_rankings"]:
        raise ValueError("BGE-M3 candidate generation did not cover both cohorts")
    (args.output / "completed.json").write_text(
        json.dumps(completion, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {"output": str(args.output), "completion": completion, "provenance": provenance}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--scope-file", type=Path, default=DEFAULT_SCOPE)
    parser.add_argument("--historical", type=Path, default=DEFAULT_HISTORICAL)
    parser.add_argument("--historical-meta", type=Path, default=DEFAULT_HISTORICAL_META)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--qwen", type=Path, help="complete local Qwen3-Reranker-0.6B directory")
    parser.add_argument(
        "--scope",
        choices=("frozen-200", "independent-120", "both"),
        default="both",
        help="cohort to rerank when --qwen is supplied",
    )
    parser.add_argument(
        "--refresh-groups",
        action="store_true",
        help="recompute independent cohort bootstrap groups and candidate hash without reranking",
    )
    args = parser.parse_args()
    if args.refresh_groups:
        result = refresh_independent_groups(args)
    elif args.qwen:
        result = run_qwen(args)
    else:
        result = run(args)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
