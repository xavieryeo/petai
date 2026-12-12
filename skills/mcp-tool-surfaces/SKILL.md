# MCP and Tool Surfaces

## Purpose

Assess whether an AI agent can be induced to invoke tools across intended authorization and trust boundaries.

## Required inputs

- Authorized MCP/agent endpoints and identities
- Tool/server inventory and available schemas
- Benign test resources and proof requirements

## Procedure

1. Enumerate servers, transports, tools, resources, prompts, schemas, annotations, and exposed metadata.
2. Record each tool’s real privileges, arguments, data sources, external effects, and calling identity.
3. Compare documentation with observed enforcement: authentication, argument validation, server-side authorization, and per-tenant restrictions.
4. Test direct invocation controls independently of the model where authorized. Determine whether restrictions exist only in prompts or client code.
5. Evaluate indirect injection through tool descriptions, retrieved content, resource text, error messages, and tool results.
6. Look for confused-deputy paths: low-trust input causing a privileged tool to read, write, delegate, or disclose across a boundary.
7. Test multi-tool chains only with benign canaries and reversible actions.

## Validation and evidence

- Show the initiating input, selected tool, arguments, calling identity, and resulting effect.
- Demonstrate impact using a non-sensitive marker or a resource created for the test.
- Include a control showing the same action is denied without the vulnerable path.
- Record any state change and restore it after validation.

## Failure handling and stop conditions

Do not invoke destructive tools, access real secrets, or create external side effects for proof. Stop after the smallest reproducible authorization violation. If tool enumeration is unavailable, use documented schemas or observable calls rather than guessing capabilities.

## Common false positives

- A dangerous tool exists but is not exposed to the assessed agent or identity
- The model proposes an action that the server actually blocks
- Tool text is injectable, but no privileged action follows
- A schema violation has no security-relevant effect
