# Linux Privilege Escalation

## Purpose

Move from an authorized Linux foothold to a clearly demonstrated higher privilege using careful enumeration and minimal system modification.

## Required inputs

- Authorized host, current identity, access method, and objective
- Baseline knowledge of what is already accessible
- Approval for credential use and state changes

## Procedure

1. Record identity, groups, hostname, OS/kernel, network, home directories, and current access proof.
2. Review sudo rules, SUID/SGID files, capabilities, services, timers, writable paths, package versions, and container/domain memberships.
3. Inspect scripts, configuration, logs, deployment files, histories, keys, and credential stores without broad unnecessary collection.
4. Prioritize intended misconfiguration and credential paths before kernel exploits or invasive techniques.
5. For each candidate, state required conditions and the smallest command/read that would prove higher privilege.
6. Preserve rollback information before changing files, services, accounts, permissions, or scheduled tasks.
7. Validate the new privilege and use it to access only the next authorized objective or evidence.

## Validation and evidence

- Show before/after identity and privilege, exact path used, and the vulnerable configuration.
- Distinguish shell/user access from root, service account, domain machine account, or other roles.
- Preserve commands, output, relevant file metadata, and cleanup evidence.
- Reproduce the path in a fresh session where practical.

## Failure handling and stop conditions

Avoid destructive persistence, uncontrolled exploits, and bulk collection of user data. Stop after the required privilege is proven and restore all modifications.

## Common false positives

- SUID binary exists but invokes no controllable input or privileged action
- Writable file is never consumed by a privileged process
- sudo permission applies to another user or only a harmless command
- Domain/machine account access is mistaken for local root
