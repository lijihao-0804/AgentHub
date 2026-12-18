# E4.8 high-hop experiment

The frozen MuSiQue-Ans train scope is in docs/reviews/evidence/exp-e48/musique-train-scope.json.
Use the exact cached train JSONL named by its source audit.

Run from the repository root with the project virtual environment:

- python -m benchmarks.experiments.e4_rag_e2e.highhop.paid_runner preflight
  checks source bytes, selected IDs, hop quotas and pilot selection without provider requests.
- python -m benchmarks.experiments.e4_rag_e2e.highhop.rehearsal --output .scratch/highhop-rehearsal
  exercises local BGE/Qwen ranking and mock HTTP transport.
- python -m benchmarks.experiments.e4_rag_e2e.highhop.paid_runner run --dispatch-live
  runs the five-arm experiment in a fresh private output directory, beginning
  with the balanced ten-question pilot. Its single durable meter enforces the
  ¥12 cap before every physical request.

For each query, capture R1, R3 and R6b contexts before generation. Persist
ordered passage IDs with individual body hashes and the exact prompt context
hash. R6b, R6b-cot and R6b-think use the same ordered passages. The CoT arm adds
a JSON evidence-chain instruction and the thinking arm changes model
configuration. There are five answer requests and three capture requests per
query before retries. Provider output, context bodies and raw ledger stay in
the private scratch directory.

Content-free scores, context manifests and attempt billing are exported by
benchmarks.experiments.publish_wave6_evidence.
