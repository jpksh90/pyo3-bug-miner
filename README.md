# pyo3-bug-miner

Mines GitHub for bugs at the Python–Rust boundary in [PyO3](https://pyo3.rs) projects, classifies them with an LLM, and prepares a sample for human validation.

## Prerequisites

* [uv](https://docs.astral.sh/uv/) (Python 3.11 is installed by uv)
* `GITHUB_TOKEN` – GitHub token with public read access
* `OPENAI_API_KEY` – key for the classifier (any OpenAI-compatible server works)

```bash
export GITHUB_TOKEN=...
export OPENAI_API_KEY=...
```

## Install

```bash
uv sync
```

`./miner <command>` is shorthand for `uv run pyo3-bug-miner <command>` (uv syncs the environment automatically), so you never type `uv run` yourself. The examples below use it.

Stage 2 clones each included repository (bare, under `data/raw/clones`) and reads commit history, diffs, pull-request heads and Rust sources from it, so those cost no GitHub API quota; issues and pull requests come from GraphQL. Clones can be deleted at any time (`git.delete_after_mining: true` does it automatically) and are re-created on demand.

## Configure

All settings live in `config.yaml` (every key is validated on load; errors list what is missing or invalid). Run `doctor` after editing.

| Section | Main settings |
|---|---|
| `researcher`, `paths` | name; `raw_dir`, `interim_dir`, `final_dir`, `categories_file` |
| `restart` | `stage_files` (outputs cleared per stage), `always_files`, `archive_dir`, `timestamp_format`, `archive_by_default` |
| `cache` | `enabled`, `path`, `ttl_days` (`null` = never expire): persistent repository cache |
| `github` | `token_env`, endpoints, timeouts/retries, token-bucket pacing after a rate-limit response (`rate_limit.mode`) |
| `git` | `clone_dir` (bare clones used by stage 2), `clone_url_template`, `delete_after_mining`, `diff` |
| `parallel` | `workers.stage1`, `workers.stage2`, `workers.stage4`: threads per stage (1 = sequential); `github.rate_limit.max_concurrency` caps in-flight GitHub requests |
| `aliases` | alias-aware matching: `enabled`, `engine` (`tree_sitter` or `regex`), `fallback_to_regex`, `name_fallback`, `tree_sitter` (grammar, node kinds, field names, path keywords), `ref`, `max_depth`, `definitions` (regex-engine patterns for `type X = ..;`, `use .. as X;`, newtypes), `canonical` (PyO3 names → keywords/markers, `builtin` equivalences such as `PyObject`), `text_ignore_names`, `ignore_names`, `apply_to` |
| `stage1` | `min_stars`, `last_commit_after`, `discovery.*` (crates.io, code search, repo search, `extra_repos` file with one `owner/name` per line; each source has `enabled`) |
| `stage2` | `keywords` for issues/PRs/commits, closing-keyword regex, PyO3 file markers |
| `stage3` | binding markers, boundary keywords, dedupe priority, exclusion reason texts |
| `stage4` | `model`, `base_url`, `api_key_env`, `batch_size`, `confidence_levels`, `other_label`, prompt files |
| `stage5` | `sample_fraction`, `min_sample_size`, `seed`, `labellers` |

**Categories.** `categories.yaml` is a placeholder. Put the real scheme in a separate file (e.g. `categories.private.yaml`, gitignored) and set `paths.categories_file` to it.

**Prompts.** The classifier prompts are templates in `prompts/classify_system.md` and `prompts/classify_user.md`, referenced by `stage4.system_prompt_file` / `stage4.user_prompt_file`.

**LLM backend.** Set `stage4.model`, `stage4.base_url` and `stage4.api_key_env` (defaults: `gpt-4o`, `https://api.openai.com/v1`, `OPENAI_API_KEY`).

Alias-aware matching: stage 2 scans each repo's Rust sources (at `aliases.ref`) for definitions such as `type Handle = Py<PyDict>;`, resolves them to the configured canonical names (chains up to `max_depth`, cycles ignored), caches the map per commit SHA in the repo cache, and then also matches alias names in text/diffs. Candidates record `matched_keywords_direct` and `matched_via_alias` (`{keyword: [aliases]}`). Set `aliases.enabled: false` for literal-only matching.

With `aliases.engine: tree_sitter` (default) files are parsed with tree-sitter-rust: nested `use` groups, renames, globs, `pub use` re-exports, `type` aliases, tuple newtypes and impl associated types are resolved per lexical scope (module/fn/impl) and through `crate::`/`self::`/`super::` paths. Unparsable files, or a missing grammar, fall back to the regex engine with a logged warning (`fallback_to_regex`). The engine used is stored per repo in `repo_aliases.jsonl` and in `provenance.json`. Stage 3 also reads `#[pyclass]`-style attributes from changed lines via the AST (`stage3.ast_binding`, evidence `binding_markers_via_ast`). `doctor` checks that the grammar loads and that every configured node kind exists.

## Run

Run from the repository root; every subcommand accepts `--config` (default `config.yaml`).

```bash
./miner doctor [--offline]      # check setup; exits non-zero on any FAIL
./miner run                     # all stages
./miner run --stages 3-5        # selected stages (e.g. 1,2 or 3-5)
./miner run --resume            # continue after an interruption
```

Repository cache: repositories already evaluated (stage 1, included or excluded) or mined (stage 2) are stored in `cache.path` and reused on later runs, across discovery sources and queries, without any API calls. Entries are invalidated when the config that affects them changes (hash stored per entry) or after `cache.ttl_days`. Stages 1/2 and `run` accept:

```bash
./miner run --refresh                       # ignore the cache for all repositories
./miner repos --refresh-repo owner/name     # ignore it for one repository (repeatable)
```

`provenance.json` records cache hits vs fresh fetches per stage.

Restart from scratch (clears checkpoints and outputs of a stage and everything downstream, then re-runs them):

```bash
./miner restart --dry-run                  # list what would be deleted
./miner restart --from-stage 3 --yes       # clear stages 3-5 and re-run them
./miner restart --archive                  # move old outputs to restart.archive_dir instead of deleting
./miner restart --purge-cache              # also delete the raw API cache (data/raw)
./miner restart --purge-repo-cache         # also delete the repository cache
```

It asks for confirmation unless `--yes` is given. The raw cache (`data/raw`: ETag HTTP cache and the bare git clones) and the repository cache are kept by default (so a restart of stage 1/2 still reuses them; add `--refresh` or the purge flags to refetch). The files cleared per stage, the archive directory and the timestamp format are set in `config.yaml` under `restart`. Config, prompts and categories are never touched.

Individual stages (each reads the previous stage's output and accepts `--resume`):

```bash
./miner repos       # 1: find and filter repositories
./miner mine        # 2: collect issues, PRs, commits
./miner filter      # 3: dedupe and keep boundary bugs
./miner classify    # 4: LLM classification
./miner validate    # 5: validation sample
./miner provenance  # write provenance.json
./miner agreement   # Cohen's kappa after humans label the sample
```

`python run.py --config config.yaml` is an alias for `run`. Tests: `uv run pytest`.

Progress is checkpointed (per repository in stages 1–2, per batch in stage 4) and raw API responses are cached in `data/raw/`, so `--resume` restarts cheaply.

## Outputs

| Location | Contents |
|---|---|
| `data/interim/repo_aliases.jsonl` | per-repo alias map (alias → PyO3 keywords/markers, depth, defining file); `bugs.csv` has `matched_via_alias` |
| `data/raw/` | cached API responses |
| `data/interim/` | stage hand-over files and checkpoints |
| `data/final/bugs.csv` | classified bugs |
| `data/final/exclusions.csv` | every exclusion with its reason |
| `data/final/validation_sample.csv` | sample for the human labellers (agent label hidden; key in `data/interim/validation_key.csv`) |
| `data/final/proposed_categories.csv` | categories proposed by the model |
| `data/final/provenance.json` | commit, config, repo SHAs, model, seed, counts |
