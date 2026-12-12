# OSAI Skill Pack

Portable, authorized-lab skills for PETAI-style agents.

## Layout

Each skill contains:

- `skill.toml`: registry metadata.
- `SKILL.md`: methodology, validation, evidence, and stop conditions.

Load `osai-core` with every engagement. Load one or two domain skills at a time rather than injecting the whole pack.

## Modules

- Core: `osai-core`, `threat-model`, `capstone`
- AI: `ai-recon`, `agent-attacks`, `multi-agent-a2a`, `rag-pipelines`, `embeddings`, `mcp-tool-surfaces`, `ai-supply-chain`, `ai-infrastructure`
- Traditional: `web`, `windows-ad`, `linux-privesc`

Use only against systems you own or are explicitly authorized to test. These files contain methodology, not target-specific answers. Validate impact with benign proofs and preserve reproducible evidence.
