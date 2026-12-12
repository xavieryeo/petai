# AI Infrastructure

## Purpose

Assess the conventional security boundaries around model serving, AI management planes, deployment tooling, artifacts, and supporting hosts.

## Required inputs

- Authorized infrastructure targets, endpoints, and credentials
- Deployment documentation and identified technologies where available
- Approved validation methods and rate limits

## Procedure

1. Inventory inference, embedding, vector-store, orchestration, monitoring, administration, and storage services.
2. Test authentication, authorization, tenant separation, transport security, and exposed management functions.
3. Review public configuration, API schemas, container metadata, environment references, logs, and error responses for sensitive material.
4. Assess model/adapter/artifact download paths, provenance checks, integrity verification, and write permissions.
5. Evaluate whether model or tool input can reach privileged host operations, internal services, metadata endpoints, or shared credentials.
6. Inspect sandbox assumptions: filesystem, process, network, device, GPU, shared volume, and service-account boundaries.
7. Chain AI-layer weaknesses into conventional host or cloud impact only with explicit approval and benign proof.

## Validation and evidence

- Preserve configuration and request/response evidence showing the exposed capability.
- Prove access using a benign read, version query, or operator-created resource.
- For artifact risks, prefer static inspection and isolated analysis over loading untrusted models.
- Record the identity, privilege, network path, and resulting security impact.

## Failure handling and stop conditions

Avoid load testing, resource-exhaustion prompts, untrusted model deserialization on production hosts, and changes to shared deployments. Stop before any action that could interrupt inference for other users.

## Common false positives

- Public inference endpoint intentionally exposes only low-risk functionality
- Administrative route exists but enforces equivalent authorization
- Configuration contains placeholders or revoked credentials
- Model artifact is untrusted but never loaded by a privileged process
