# Security policy

TorrAi is a research prototype for torrent-style distribution and distributed inference of local
AI models. It is **not** a production P2P network and has not been audited.

## Supported versions

Security fixes are applied to the `main` branch. There are no long-term support branches yet.

## Reporting a vulnerability

Please use **GitHub Security Advisories** (the repository's *Security* tab → *Report a
vulnerability*) instead of a public issue. Include:

- affected version or commit;
- reproduction steps;
- expected and actual behavior;
- impact assessment (for example: signature bypass, path traversal, RPC impersonation,
  credential leak).

Do not attach real private keys, tokens, `mesh_secret` values, personal data or model weights.
Redact paths and secrets; synthetic examples are enough.

## Sensitive data

Never publish:

- `~/.torrai/trust/*.key`, `*.pem`, `mesh_secret` or API tokens;
- `.env` files;
- model weights (`*.gguf`, `*.safetensors`) and torrent files (`*.torrent`);
- chat history or media from `~/.torrai/chat_media`.

These paths and file types are covered by `.gitignore`, but always check `git status` before
committing.

## Trust model notes

Rule `Verified` means that the manifest signature and hashes were checked; it does **not** mean
that a model or agent bundle is safe to execute. Agent code is distributed as data only and is not
run automatically. See [docs/RULES.md](docs/RULES.md) and [docs/RULES.en.md](docs/RULES.en.md).
