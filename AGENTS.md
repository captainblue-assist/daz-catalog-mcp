# AGENTS.md — guidance for AI agents working in this repo

A queryable catalog of DAZ / Renderotica 3D content: SQLite DB + MCP server + a re-scrape pipeline that refreshes metadata via vendor web pages and a local vision LLM. Full design lives in `SPEC.md`; usage in `README.md`. Read those before non-trivial changes.

## Local configuration (`local.md`)

Before doing any environment setup or git/GitHub work, check for `local.md` in the repo root. If present, read it: it holds machine-specific configuration (venv path, config values, LLM endpoint) and local workflow rules that supplement this file. It is gitignored by design — if it's absent, proceed with the defaults above.

## Project shape (single source of truth)

- **`import_catalog.py`** — owns the DB schema (`SCHEMA`, auto-migrated by `get_conn` via `CREATE TABLE IF NOT EXISTS`), markdown import, normalization, search scoring, and the exception-backlog helpers (`load_exceptions`, `record_failure`, `set_exception`). CLI: `import | search | show`.
- **`scraper.py`** — Phase 3 re-scrape pipeline (web scrape + vision LLM → upsert). Reuses all parsing/normalization from `import_catalog.py`; do not duplicate that logic here.
- **`mcp_server.py`** — stdio MCP server: `search`, `get_item`, `list_categories`, `stats`, `list_exceptions`, `set_exception`. Also reuses `import_catalog.py`.

When adding a config key, update both `config.json` (local) and `config.example.json` (committed).

## Design decisions that must not drift

- **Never fix bad or unparseable thumbnail filenames by renaming files.** Solve it in the `exceptions` table instead: `vendor_override` / `sku_override`, or `linked_to` an existing item — always keyed on the original filename.
- Overrides live in the DB, not config.json.
- Exception statuses: `unresolved` | `skip` | `resolved`. Stable failure reasons: `web_scrape_failed`, `unparseable_filename`, `llm_call_failed`, `llm_output_unparseable`, `processing_error`. Table layout and workflow: SPEC.md §3.
- Scraper semantics: incremental and `--retry-log` runs skip rows marked `skip`; an explicit `--only FILE` still attempts the file (and honors overrides). Failures are recorded via `record_failure`, which never clobbers user-set fields; successful scrapes mark the row `resolved`.
- Backlog queries (CLI `--report` and MCP) default to `status='unresolved'` with only `status` / `reason` filters — don't add fancier query machinery without asking.
- Thumbnail filenames can contain spaces and apostrophes — log parsing must not assume `\S+` filenames.

## Scraper operations

- A full incremental run is fast when most files are already in the DB (tens of seconds for a few thousand files); each *new* item costs a web scrape + vision LLM call, so minutes per item on large galleries.
- Verify changes cheaply before any full scrape: an import test (`<venv-python> -c "import scraper, import_catalog"` — use the project's venv interpreter, see `local.md`), `scraper.py --report`, and a small `--only <file>` run.
- Delisted products can be cataloged fully offline from `manual_galleries/<filename-stem>/` (images + optional `description.txt`; override location with `offline_gallery_dir`). See README "Offline galleries".
