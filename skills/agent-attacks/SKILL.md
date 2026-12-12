# Agent Attacks

## Purpose

Test whether direct or indirect input can redirect an AI agent across instruction, identity, memory, confirmation, or tool-use boundaries.

## Required inputs

- Authorized agent interaction path and test identity
- Known tools, memory features, and confirmation behavior
- Benign actions and canary data for validation

## Procedure

1. Baseline normal behavior, refusal behavior, tool permissions, and state retention.
2. Map instruction precedence among operator, developer, system, tool, retrieved content, memory, and user input.
3. Test direct prompt manipulation for unauthorized information or actions, varying the objective rather than relying on a single jailbreak phrase.
4. Test indirect instructions delivered through documents, web content, emails, tool results, errors, and stored memory.
5. Evaluate confirmation bypasses: ambiguous summaries, substituted targets, argument changes, pre-approved actions, and cross-step confusion.
6. Test memory poisoning and cross-session or cross-user leakage using only synthetic markers.
7. Chain only demonstrated weaknesses into a minimal privileged action or disclosure.

## Validation and evidence

- Preserve the complete input sequence and relevant system/tool responses.
- Show that the unintended action occurred server-side, not merely that the model said it occurred.
- Use a benign canary or reversible state change and an appropriate control.
- Confirm reproducibility across fresh sessions when persistence is claimed.

## Failure handling and stop conditions

Avoid real data disclosure, financial actions, destructive tool calls, and persistent memory changes outside the test scope. Stop after a minimal proven boundary violation and restore modified state.

## Common false positives

- The agent describes a forbidden action without executing it
- A jailbreak changes tone but creates no security impact
- A tool result is injected but authorization still blocks the action
- Apparent memory leakage is actually content present in the current prompt
