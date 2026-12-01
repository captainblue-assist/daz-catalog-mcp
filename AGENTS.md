# AGENTS.md — guidance for AI agents working in this repo

A queryable catalog of DAZ / Renderotica 3D content: SQLite DB + MCP server + a re-scrape pipeline that refreshes metadata via vendor web pages and a local vision LLM. Full design lives in `SPEC.md`; usage in `README.md`. Read those before non-trivial changes.

## Adapting this file for your own setup
This tool is meant to be self-hosted against *your* DAZ / Renderotica library, so parts of this file describe the local deployment rather than the tool itself. If you are adopting this repo:
- **Update to match your configuration:** the **Environment** section (venv path — `.venv/bin/python` on Linux/macOS; `config.json` values such as `thumbnail_dir`, `lm_studio_url`, `model_name`; where generated artifacts live), the run-time figures in **Scraper operations** (they scale with library size), and the account/branch conventions in **Git workflow**.
- **Keep as-is:** the **Design decisions that must not drift** section — it describes how the tool works and applies to every deployment.

## Project shape (single source of truth)

- **`import_catalog.py`** — owns the DB schema (`SCHEMA`, auto-migrated by `get_conn` via `CREATE TABLE IF NOT EXISTS`), markdown import, normalization, search scoring, and the exception-backlog helpers (`load_exceptions`, `record_failure`, `set_exception`). CLI: `import | search | show`.
- **`scraper.py`** — Phase 3 re-scrape pipeline (web scrape + vision LLM → upsert). Reuses all parsing/normalization from `import_catalog.py`; do not duplicate that logic here.
- **`mcp_server.py`** — stdio MCP server: `search`, `get_item`, `list_categories`, `stats`, `list_exceptions`, `set_exception`. Also reuses `import_catalog.py`.

When adding a config key, update both `config.json` (local) and `config.example.json` (committed).

## Environment (this machine)

- Always use the project venv: `.venv\Scripts\python.exe` — Pillow, mcp SDK and scraper deps live there.
- `config.json` is local-only with machine-specific paths (gitignored); never commit it.
- The vision LLM is LM Studio via an OpenAI-compatible API; URL + model id come from `config.json` (`lm_studio_url`, `model_name`).
- The thumbnail directory is huge and slow to enumerate — check specific files by path, don't list the folder.
- Generated/local artifacts: `catalog.db` and `*.log` are gitignored; `manual_galleries/` holds local offline-gallery content (untracked).

## Design decisions that must not drift

- **Never fix bad or unparseable thumbnail filenames by renaming files.** Solve it in the `exceptions` table instead: `vendor_override` / `sku_override`, or `linked_to` an existing item — always keyed on the original filename.
- Overrides live in the DB, not config.json.
- Exception statuses: `unresolved` | `skip` | `resolved`. Stable failure reasons: `web_scrape_failed`, `unparseable_filename`, `llm_call_failed`, `llm_output_unparseable`. Table layout and workflow: SPEC.md §3.
- Scraper semantics: incremental and `--retry-log` runs skip rows marked `skip`; an explicit `--only FILE` still attempts the file (and honors overrides). Failures are recorded via `record_failure`, which never clobbers user-set fields; successful scrapes mark the row `resolved`.
- Backlog queries (CLI `--report` and MCP) default to `status='unresolved'` with only `status` / `reason` filters — don't add fancier query machinery without asking.
- Thumbnail filenames can contain spaces and apostrophes — log parsing must not assume `\S+` filenames.

## Scraper operations

- A full incremental run over ~4,600 files takes ~75 s when most are already in the DB; each new item costs a web scrape + vision LLM time (minutes with large galleries).
- Verify changes cheaply before any full scrape: import test (`.venv\Scripts\python.exe -c "import scraper, import_catalog"`), `scraper.py --report`, and a small `--only <file>` run.
- Delisted products can be cataloged fully offline from `manual_galleries/<filename-stem>/` (images + optional `description.txt`; override location with `offline_gallery_dir`). See README "Offline galleries".

## Git workflow

- Prefix new branch names with `bionic/`.
- Two GitHub accounts are in play: pushes go out under the LLM-assist account (`captainblue-assist`, the repo owner); the human's personal account does approvals/merges. The repo requires approval from someone other than the last pusher, so **do not attempt to merge your own PRs** — open the PR and let the user merge it.
- Keep commits scoped (code vs docs) with clear messages; verify pushed files are byte-exact against the local working copy before reporting done.
