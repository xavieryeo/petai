# Web and API Assessment

## Purpose

Assess web applications and APIs through explicit hypotheses and reproducible proof rather than scanner output alone.

## Required inputs

- Authorized URLs, applications, API schemas, and test identities
- Browser/proxy or equivalent HTTP tooling
- `osai-core` state and evidence conventions

## Procedure

1. Map routes, methods, parameters, authentication, sessions, roles, tenants, and backend integrations.
2. Build a lightweight request inventory and identify state-changing or privileged functions.
3. Test access control horizontally and vertically using separate authorized identities and object identifiers.
4. Form hypothesis-driven tests for injection, SSRF, authentication/session flaws, file handling, and business logic.
5. Compare normal, modified, and control requests; preserve exact request/response evidence.
6. Validate impact with the smallest safe proof: a harmless record, benign callback, controlled read, or reversible state change.
7. Record whether a weakness is exploitable directly, requires another condition, or remains unconfirmed.

## Validation and evidence

- Show the request, role, object/action, response, and resulting security effect.
- Include a negative control demonstrating expected authorization or behavior.
- Reproduce significant findings in a fresh session or with a second identity.
- Restore test-created content and sessions where possible.

## Failure handling and stop conditions

Limit request rates and avoid destructive payloads, bulk extraction, password spraying, and denial-of-service testing. Stop after demonstrating the minimum meaningful impact.

## Common false positives

- Scanner signature without a working exploit path
- Different response content that does not cross an authorization boundary
- Reflected input that is safely encoded and never executed
- Error messages containing no useful sensitive information
