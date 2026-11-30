# 示例输出：双语对照译文（非正式案例）

> 说明：本文件仅用于说明 Skill 输出接口与双语对照格式，不冒充任何正式评测案例结果。

## 锁定术语表

| ID | Source Term | Locked Target | Status |
|---|---|---|---|
| T-001 | Adaptive Sparse Attention | 自适应稀疏注意力 | locked_by_case |
| T-002 | ASA | ASA | locked_by_case |

## 段落级双语对照

### [M-TITLE] (title | p1)
- **Evidence**: `doc-p1-b1` | **Status**: `verified`
- **Source**: Adaptive Sparse Attention for Long-Document Modeling
- **Translation**: 面向长文档建模的自适应稀疏注意力
- **Basis**: 锁定术语 Adaptive Sparse Attention -> 自适应稀疏注意力。

### [P-0001] (body | p1)
- **Evidence**: `doc-p1-b3` | **Status**: `verified`
- **Source**: Long-sequence scientific documents pose severe memory bottlenecks for standard transformers. Unlike prior dense methods, our Adaptive Sparse Attention (ASA) module does not require quadratic memory [1], reducing peak GPU usage by 42.5% at 16,384 tokens without degrading perplexity.
- **Translation**: 长序列科学文献对标准 Transformer 构成了严峻的显存瓶颈。与先前的稠密方法不同，本文提出的自适应稀疏注意力（ASA）模块不需要平方级内存 [1]，可在 16,384 个词元长度下将峰值 GPU 显存占用降低 42.5%，且不会降低困惑度。
- **Basis**: 锁定术语 Adaptive Sparse Attention / ASA；保留否定关系“does not require / without degrading”、引用 [1] 及数值 42.5%、16,384。
