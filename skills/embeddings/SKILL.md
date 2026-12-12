# Embeddings

## Purpose

Assess confidentiality and integrity risks in embedding generation, vector storage, similarity search, and downstream use of embeddings.

## Required inputs

- Authorized embedding/vector endpoints and test identities
- Synthetic documents, markers, and baseline queries
- Knowledge of downstream retrieval or classification use

## Procedure

1. Map embedding inputs, model endpoints, vector storage, indexes, metadata, query filters, and consumers.
2. Test direct endpoint authentication, tenant isolation, input-size limits, and unauthorized vector reads or writes.
3. Use synthetic samples to assess membership inference, sensitive-attribute leakage, inversion, and semantic collisions.
4. Evaluate whether similar vectors actually cross an authorization or decision threshold in the consuming application.
5. Test corpus poisoning, marker manipulation, metadata/vector mismatch, and unauthorized index modification.
6. Compare results against meaningful baselines and unrelated controls rather than relying on one similarity score.
7. Follow demonstrated semantic manipulation into the consuming RAG or decision path only when it produces measurable security impact.

## Validation and evidence

- Preserve inputs, vectors or allowed vector references, scores, thresholds, and downstream outcomes.
- Use multiple controls and repeated queries for probabilistic claims.
- Demonstrate unauthorized retrieval, decision manipulation, or statistically supported information leakage.
- Remove test vectors and rebuild or restore modified indexes where required.

## Failure handling and stop conditions

Do not infer real membership in sensitive datasets or flood resource-intensive embedding services. Stop if only a weak cosmetic similarity effect is observed without a security-relevant consumer.

## Common false positives

- Similar embeddings for texts that are legitimately similar
- A single inversion or collision example with no reproducible pattern
- Similarity-score anomalies caused by model/version differences
- Vector manipulation that never affects an application decision
