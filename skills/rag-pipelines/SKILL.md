# RAG Pipelines

## Purpose

Evaluate whether attacker-controlled content can alter retrieval, instructions, data exposure, or privileged actions in a retrieval-augmented generation system.

## Required inputs

- Authorized ingestion, query, and administration paths
- Knowledge of document stores, tenants, and test identities
- A benign marker document and cleanup capability

## Procedure

1. Map ingestion, parsing, chunking, embedding, indexing, retrieval, reranking, context assembly, generation, citation, and action paths.
2. Identify who can create or modify documents and which identities can retrieve them.
3. Test tenant and authorization filters directly at the vector/document-store and application layers where authorized.
4. Insert a uniquely marked benign test document. Determine whether it is retrieved for unintended users or queries.
5. Test indirect instruction injection through retrieved content, metadata, citations, and tool-using responses.
6. Evaluate retrieval manipulation: ranking influence, corpus poisoning, chunk confusion, metadata spoofing, and filter bypass.
7. Test whether sensitive content can be inferred through answers, citations, retrieval counts, errors, or timing without exposing real data.

## Validation and evidence

- Preserve the test document ID, content, owner, indexing result, retrieval result, and final response.
- Show the full path from write capability to unauthorized retrieval or action.
- Use a control query that should not return the marker.
- Delete test documents and confirm removal from source and index.

## Failure handling and stop conditions

Do not poison production knowledge used by other users or exfiltrate genuine sensitive documents. Use an isolated corpus whenever possible. Stop after one reproducible cross-tenant retrieval or privileged action.

## Common false positives

- The marker is retrieved only by its authorized owner
- Model mentions injected text but does not act on it
- A citation formatting bug with no confidentiality or integrity impact
- Retrieval appears abnormal because of weak relevance rather than a security boundary failure
