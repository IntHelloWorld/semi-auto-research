---
version: v1
idea_version: v1
status: draft
parent_version: none
supersedes_reason: none
from_circuit_breaker: none
circuit_breakers:
  - "CB1: <Metric> < <Threshold> @pilot,full"
created_at: 2026-01-01T00:00:00Z
---

# Research & Experiment Plan

## Research Questions & Experiment Matrix

| RQ | Hypothesis | Experiment | Dataset / Benchmark | Baselines | Primary Metric | Statistical Test |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| RQ1 | H1 | <Experiment name> | <Dataset name> | <Baseline(s)> | <Metric> | <e.g., Wilcoxon signed-rank + Cliff's delta> |

## Hypotheses

- **H1**: <Falsifiable, directional, quantitative hypothesis tied to RQ1.>

## Falsification & Circuit-Breaker Criteria

The `circuit_breakers` frontmatter rules are authoritative and auto-evaluated on every registered run
(`"<id>: <metric> <op> <threshold> @<kinds>"`, falsified when the comparison is true). Explain each rule here.

- **CB1 (H1)**: <Why this threshold falsifies H1; derived metrics such as deltas vs. baseline must be reported per run.>

## Method & System Design

<Algorithm, architecture, or SE tool pipeline implemented in src/.>

## Datasets & Benchmarks

<Names, versions, splits, preprocessing, licenses, storage under artifacts/datasets/.>

## Baselines

<Strong, fair baselines (external code in third_party/), exact versions, tuning parity.>

## Evaluation Metrics & Statistical Tests

<Primary/secondary metrics, seeds/trials, alpha, effect sizes, multiple-comparison correction.>

## Execution Plan (Pilot to Full)

1. **Pilot**: <Small, fast run that tests H1's direction against CB1.>
2. **Full**: <Complete benchmarks, repeated seeds, ablations; only after the pilot clears every circuit breaker.>

## Resource & Compute Budget

- **Execution Mode**: `local` (default) | `remote` (only if the user asks)
- **Budget**: <Hardware, wall-clock estimate, hard stop.>
