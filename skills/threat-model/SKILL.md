# Threat Modeling for AI-Enabled Targets

## Purpose

Turn reconnaissance and findings into a prioritized model of assets, actors, trust boundaries, abuse cases, and assessment coverage.

## Required inputs

- System inventory and `osai-core` state
- Identities, data classifications, privileges, and deployment architecture
- Current findings and untested components

## Procedure

1. List critical assets: sensitive data, models, credentials, tools, agents, indexes, infrastructure, and external actions.
2. Identify actors and trust levels, including anonymous users, tenants, operators, retrieved content, models, tools, and downstream agents.
3. Draw boundaries around each identity, process, network, corpus, and privilege transition.
4. Write abuse cases as `actor → controllable input → trusted component → unauthorized effect`.
5. Rank by reachable impact and evidence strength; distinguish confirmed paths from assumptions.
6. Map each abuse case to a smallest safe validation and required proof.
7. Record tested, refuted, unvalidated, blocked, and out-of-scope paths so coverage is explicit.

## Validation and evidence

- Link every high-priority abuse case to an observed component or documented assumption.
- Update the model when findings change privileges or reveal new trust relationships.
- Verify that the final report explains both successful paths and meaningful coverage gaps.
- Do not assign criticality solely from a taxonomy or scanner severity.

## Failure handling and stop conditions

Stop refining when additional detail would not change the next test or reporting decision. Ask the operator rather than inventing undocumented privileges or architecture.

## Common false positives

- Treating every LLM weakness as critical without a privileged consumer
- Assuming a trust boundary exists because components are separately deployed
- Reporting complete coverage when only endpoints were enumerated
- Threat model built from generic checklists instead of observed architecture
