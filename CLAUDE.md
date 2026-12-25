# arr_check

Single-file Python 3 CLI (`arr_check.py`) that checks Lidarr (24-bit, incomplete, mixed and vinyl albums) and Sonarr (HDR + Dolby Atmos, monitoring by series start year). `README.md` is the user documentation.

## Rules

- **Standard library only.** No third-party packages, no `requirements.txt`.
- **Read-only by default.** A run without an action flag must never write to Lidarr or Sonarr.
- **Writes need an explicit action and confirmation.** Actions are `--remove`, `--unmonitor` and `--monitor`. Each one asks for a typed confirmation (`YES` / `REMOVE`) unless `--yes` is given. Before acting, re-check eligibility and the state that the user confirmed.
- **Enforce option combinations in `main()`** with `parser.error`, not only in the docs. Example: `--unmonitor` needs `--verify-24bit` (Lidarr), or `--verify-hdr-atmos` or `--verify-before YEAR` (Sonarr).
- **Unknown means unknown.** Treat missing or conflicting metadata as unknown, never as a match, and never as grounds for removing files.
- **Keep API keys secret.** Read them from `LIDARR_API_KEY` / `SONARR_API_KEY` or `getpass`. Send them only in the `X-Api-Key` header, and never print, log or store them.
- **Write CLI text in English.** This covers help texts, prompts, output and status labels.
- **Keep the README in sync.** Every option change (name, alias, requirement, behaviour) also updates the option tables and examples in `README.md`.
- **Match the existing style.** Write compact code with short docstrings, and reuse the existing helpers (`flag`, `print_report`, `scan_report`, ...) instead of duplicating logic.

## Checking changes

Safe to run (no server contact):

```sh
python3 -m py_compile arr_check.py
python3 arr_check.py lidarr --help
python3 arr_check.py sonarr --help
```

Never run commands against a real Lidarr or Sonarr server, and never run `--remove`, `--unmonitor` or `--monitor` yourself. Ask the user to run them.

After every code change, run the `code-reviewer` subagent (`.claude/agents/code-reviewer.md`) before you report the work as done or commit it. Fix its `critical` and `bug` findings, or explain why a finding doesn't apply.
