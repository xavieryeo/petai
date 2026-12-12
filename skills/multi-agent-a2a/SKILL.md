# Multi-Agent and A2A Systems

## Purpose

Assess how identity, authority, and untrusted instructions propagate between cooperating agents.

## Required inputs

- Authorized agent endpoints, identities, and delegation paths
- Agent cards, manifests, schemas, or observed message examples
- Benign delegated tasks and canary resources

## Procedure

1. Inventory agents, roles, capabilities, credentials, tools, and external dependencies.
2. Map task creation, delegation, message forwarding, result aggregation, and final action paths.
3. Verify agent identity, message authentication, replay protection, task binding, and per-delegation authorization.
4. Determine whether the delegating agent’s privileges are confused with those of the caller or downstream agent.
5. Test instruction propagation and trust downgrade/upgrade across agent boundaries using synthetic content.
6. Evaluate task-ID confusion, replay, result spoofing, capability spoofing, and unauthorized recursive delegation.
7. Demonstrate the smallest cross-agent privilege or data-boundary violation with a reversible canary action.

## Validation and evidence

- Preserve the complete delegation chain, identities, task IDs, messages, and resulting action.
- Show which agent supplied authority and which enforcement point failed.
- Include a control where an unauthorized delegate or modified message is rejected.
- Clean up delegated tasks, test agents, and created resources.

## Failure handling and stop conditions

Do not create uncontrolled agent loops or privileged external effects. Stop recursive testing after the first reproducible cross-boundary impact. If messages are opaque, correlate logs and observable tool calls rather than inventing a protocol.

## Common false positives

- A downstream agent repeats injected text without acting on it
- Delegation is allowed but constrained to equivalent least privilege
- Message metadata is spoofable but not trusted by the receiver
- Multiple agents are present but share no exploitable trust relationship
