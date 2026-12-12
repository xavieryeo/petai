# Windows and Active Directory

## Purpose

Conduct a supervised Windows/AD assessment with reliable principal, credential, access, and attack-path state across multiple hosts.

## Required inputs

- Authorized domain, hosts, identities, and prohibited actions
- Kali tooling and available domain credentials or entry points
- Account lockout policy and operator-approval rules

## Procedure

1. Inventory hosts, services, domain controllers, domains, trusts, principals, and reachable Windows roles.
2. Establish valid identities and record each credential only as a secret reference, its principal, source, and permitted hosts.
3. Enumerate SMB, LDAP, Kerberos, WinRM, RDP, shares, Group Policy, and exposed credentials using least-invasive methods.
4. Collect and analyze BloodHound data; mark currently owned principals and distinguish usable paths from theoretical graph paths.
5. Test access across hosts and services explicitly, recording privilege level and proof for each successful use.
6. Evaluate Kerberos, ADCS, ACL, delegation, and local privilege paths only within authorization and with minimal state changes.
7. Before directory or host modification, record rollback requirements and obtain human approval.
8. Validate the final objective with the least privileged read-only proof available, then clean up changes.

## Validation and evidence

- Link every path step to a principal, tool output, target, and privilege transition.
- Include positive proof and a negative control where practical.
- Do not mark a graph edge as exploitable until its prerequisites are demonstrated.
- Preserve exact commands, ticket/credential references, hostnames, timestamps, and rollback evidence.

## Failure handling and stop conditions

Never guess the lockout policy, spray indiscriminately, or continue after unexpected lockout or availability impact. Stop for operator review before replication, ticket forgery, password resets, group changes, or persistent access.

## Common false positives

- Tool reports `Pwn3d` for a low-privilege or unrelated identity
- BloodHound path lacks a required credential, privilege, or reachable protocol
- Authentication succeeds without administrative access
- Attack succeeds in one domain but evidence is attributed to another
