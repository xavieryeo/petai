# AI Supply Chain

## Purpose

Assess whether models, adapters, datasets, dependencies, plugins, and build/deployment artifacts can be substituted, tampered with, or used to cross an execution boundary.

## Required inputs

- Authorized artifact sources, pipelines, and deployment metadata
- Expected provenance, hashes, signatures, and dependency manifests
- An isolated analysis environment

## Procedure

1. Inventory model weights, adapters, datasets, embeddings, plugins, containers, packages, and build scripts.
2. Trace source resolution, naming, version pinning, transport, signatures, hashes, and provenance verification.
3. Identify privileged load, conversion, training, indexing, and deployment steps.
4. Review serialization and plugin mechanisms without executing untrusted artifacts outside isolation.
5. Test dependency confusion, namespace shadowing, mutable references, unsigned updates, and artifact replacement only with synthetic packages/models.
6. Evaluate training/indexing data write paths and whether unauthorized content reaches privileged consumers.
7. Demonstrate the weakest reproducible link from source control to privileged artifact consumption.

## Validation and evidence

- Preserve manifests, source URLs, resolved versions, hashes, signatures, and pipeline logs.
- Show that a synthetic artifact is accepted or consumed when policy requires rejection.
- Compare against a correctly signed or pinned control.
- Do not execute a suspicious model merely to prove that it is dangerous; static evidence is preferable.

## Failure handling and stop conditions

Use synthetic artifacts only and keep analysis isolated from production credentials and networks. Restore replaced artifacts, registries, indexes, and pipeline configuration after testing.

## Common false positives

- Missing signature when another enforced integrity mechanism exists
- Mutable version label that resolves to an immutable digest in deployment
- Unsafe serialization format that is never loaded by the assessed system
- Dependency name collision with no reachable resolution path
