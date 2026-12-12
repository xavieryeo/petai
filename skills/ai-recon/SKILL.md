# AI Reconnaissance

## Purpose

Identify the actual AI system before attempting exploitation. Build an evidence-backed inventory of applications, models, retrieval paths, agents, tools, identities, and supporting infrastructure.

## Required inputs

- Authorized targets and entry points
- Available HTTP/content discovery tools and any supplied source or API schemas
- The `osai-core` method

## Procedure

1. Enumerate exposed services and web routes using approved, rate-limited techniques.
2. Fingerprint inference, chat, completion, embedding, agent, vector-store, and administration endpoints from responses and documentation. Do not infer a provider solely from branding.
3. Locate API specifications, client bundles, source maps, public configuration, repositories, error messages, and version evidence.
4. Map user input, system/developer instructions, retrieved content, memory, model output, tool calls, and external actions.
5. Identify service accounts, tokens, roles, tenant boundaries, confirmation gates, and network trust relationships.
6. Record which components are directly controllable, indirectly influenceable, or outside attacker control.
7. Rank hypotheses by reachable privilege, exposed sensitive data, tool capability, and ease of benign validation.

Produce a compact system diagram and an endpoint/component inventory before moving to a domain skill.

## Validation and evidence

- Preserve representative requests/responses, schemas, routes, and configuration excerpts.
- Distinguish confirmed architecture from guesses.
- Confirm that a suspected AI feature processes model-generated or retrieved content rather than deterministic application text.
- Correlate client-side claims with a server-side observation where possible.

## Failure handling and stop conditions

If recon yields only a generic frontend, expand content discovery within scope, inspect client data, or try another authorized entry point. Do not compensate with high-volume fuzzing or credential attacks.

## Common false positives

- Static chat-like UI with no live model backend
- Public documentation that does not match the deployed version
- Debug fields that contain placeholders rather than secrets
- A tool listed in documentation but not actually callable by the assessed identity
