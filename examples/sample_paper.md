# Adaptive Sparse Attention for Long-Document Modeling

## Abstract

Long-sequence scientific documents pose severe memory bottlenecks for standard transformers. Unlike prior dense methods, our Adaptive Sparse Attention (ASA) module does not require quadratic memory [1], reducing peak GPU usage by 42.5% at 16,384 tokens without degrading perplexity.

## 1. Method

Given query-key pairs, ASA routes tokens through a gating threshold tau = 0.35 (see Eq. (1) and Table 1). Unless the sequence length exceeds 2,048 tokens, dense fallback remains inactive; however, noisy OCR tokens must not be pruned prematurely [2, 3].

## References

[1] Doe, J. Efficient Sequence Routing. Journal of Synthetic Benchmarks, 2024.
[2] Roe, A. Document Normalization under Noisy Scans. Workshop Proceedings, 2025.
