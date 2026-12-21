# Background memory extraction

Set `runtime_config.memory.long_term_memory` to true and optionally supply
`runtime_config.memory.extractor_model_profile_id` as a workspace model profile UUID.
Publish a new version to bind the extraction chain, credential references,
egress settings and context limits. Omitting the selector keeps the agent plan.
The extractor receives the authorized extraction prompt, including eligible
existing memories for private extraction. Check the selected provider's data
handling terms before publishing. The extraction request has no tools.

Enable Prometheus on the worker and API. For multiple processes set
`PROMETHEUS_MULTIPROC_DIR` **before Python starts** to a directory shared by
the worker children and the API scraper for one deployment. Start with an empty
directory for a new deployment. Scrape each directory once to avoid double
counting. The counters have no workspace, run, model or content labels.

## Job health

Count one terminal transition after commit. A successful extraction with no
admissible candidates is `empty`, including malformed output parsed as empty.
`completed` means candidates reached recording, even if deduplicated.
`skipped` includes authorization and eligibility checks. `unknown` means the
provider call may have happened and must not be replayed. Recording retries
remain nonterminal. Process loss between commit and observation can lose a
sample. Use the job table for reconciliation.

Success fraction over eligible terminal jobs in the last hour

```promql
(sum(increase(agenthub_memory_extractions_total{outcome=~"completed|empty"}[1h])) or vector(0))
/
sum(increase(agenthub_memory_extractions_total{outcome=~"completed|empty|failed|unknown"}[1h]))
```

Empty fraction among successes

```promql
(sum(increase(agenthub_memory_extractions_total{outcome="empty"}[1h])) or vector(0))
/
sum(increase(agenthub_memory_extractions_total{outcome=~"completed|empty"}[1h]))
```

Leave zero-denominator intervals blank. Compare the empty fraction to a
pre-change baseline. A high value alone does not establish an extraction error.

Example alert for at least five failures and a failure fraction over 5% in
30 minutes. Tune both thresholds for traffic. Investigate any increase in
`unknown` separately and check the durable job outcome before taking action.

```promql
sum(increase(agenthub_memory_extractions_total{outcome=~"failed|unknown"}[30m])) >= 5
and
(
  sum(increase(agenthub_memory_extractions_total{outcome=~"failed|unknown"}[30m]))
  /
  sum(increase(agenthub_memory_extractions_total{outcome!="skipped"}[30m]))
) > 0.05
```

## Response pricing

Observe a returned response once, before parsing and recording. Replaying
persisted candidates adds no price. A failed or uncertain call without a
receipt may still incur fees. These counters cannot reconcile provider invoices.
Amounts are in currency units. Keep reported and estimated costs separate.

```promql
sum by (currency, pricing) (increase(agenthub_memory_extraction_cost_total[24h]))
```

Check pricing coverage before comparing spend. Missing, invalid and unsupported
prices contribute no amount. Supported currencies are USD, CNY, EUR, GBP, JPY,
HKD, CAD, AUD and SGD.

```promql
sum by (pricing) (increase(agenthub_memory_extraction_pricing_total[24h]))
```
