# pyo3-bug-miner

A reproducible pipeline for an empirical study of bugs at the Python–Rust boundary in projects that use [PyO3](https://pyo3.rs). It mines GitHub, filters and deduplicates boundary bugs, classifies them with an LLM against a (confidential) category scheme, and produces a stratified sample for human validation.

Researcher: **jpksh90**. Every study parameter (thresholds, keywords, model, seed, …) lives in `config.yaml`; nothing is hard-coded in the code.

## Layout

| Path | Purpose |
|---|---|
| `pipeline/cli.py` | The `pyo3-bug-miner` command and its subcommands |
| `run.py` | Compatibility wrapper: `python run.py --config config.yaml` = `pyo3-bug-miner run` |
| `config.yaml` | All parameters |
| `categories.yaml` | **Placeholder** category scheme. The real scheme is confidential: keep it in `categories.private.yaml` (gitignored) and set `paths.categories_file` |
| `pipeline/discovery.py` | Stage 1 discovery sources (crates.io, code search, repository search, user list) |
| `pipeline/stage1_repos.py` … `stage5_validate.py` | One script per stage, each reads the previous stage's output |
| `pipeline/provenance.py` | Writes `data/final/provenance.json` |
| `pipeline/common/` | Config loader, GitHub client (cache, rate-limit backoff), checkpoints, JSONL I/O, redacting logger |
| `agreement.py` | Cohen's kappa and confusion matrices for the validation sample |
| `data/raw`, `data/interim`, `data/final` | Raw API cache / stage hand-over files / deliverables (contents gitignored) |
| `tests/` | Unit tests and an offline end-to-end run with mocked GitHub and LLM |

## Setup

The project uses [uv](https://docs.astral.sh/uv/) with Python 3.11; dependencies are pinned in `pyproject.toml` and locked in `uv.lock`.

```bash
uv sync                        # creates .venv with Python 3.11 and the locked dependencies
export GITHUB_TOKEN=...        # read-only public access is sufficient; never logged or cached
export OPENAI_API_KEY=...      # or the env var named in stage4.api_key_env
```

## Check your setup (`doctor`)

```bash
uv run pyo3-bug-miner doctor --config config.yaml            # also: uv run python run.py doctor
uv run pyo3-bug-miner doctor --config config.yaml --offline  # skip the network checks
```

Prints a PASS/WARN/FAIL checklist and exits non-zero on any FAIL. It checks the Python version, dependencies, config validity (`min_stars`, date format, sample fraction, seed, URLs), the GitHub token and LLM key env vars (set/unset only; values are never printed), an optional authenticated `GET /rate_limit` and `GET <base_url>/models` ping, the categories file (a placeholder scheme is a warning), that `data/` directories are writable, that git can resolve the pipeline commit, and any pending checkpoints to resume.

## Run, resume, reproduce

```bash
uv run pyo3-bug-miner run --config config.yaml                 # all stages from scratch (same as: uv run python run.py --config config.yaml)
uv run pyo3-bug-miner run --config config.yaml --stages 3,4,5  # re-run selected stages (also: 3-5)
uv run pyo3-bug-miner run --config config.yaml --resume        # continue after an interruption
uv run pyo3-bug-miner classify --config config.yaml --resume   # a single stage on its own
uv run pytest                                                  # tests (offline)
```

`pyo3-bug-miner` is the only console command (installed by `uv sync`). Every subcommand takes `--config` (default `config.yaml`); stage subcommands and `run` also take `--resume`:

| Subcommand | Does |
|---|---|
| `doctor [--offline]` | Pre-flight checks |
| `repos` / `mine` / `filter` / `classify` / `validate` | Stages 1 / 2 / 3 / 4 / 5 |
| `provenance` | Write `data/final/provenance.json` |
| `agreement` | Kappa and confusion matrices (options: `--config --sample --key --level --out`; labeller names from config) |
| `run [--stages …]` | Selected stages in order (default all), then provenance |

Paths in the config (`data/`, `categories.yaml`) are relative to the working directory, so run it from the repository root.

* **Resumable.** Stage 1 and 2 checkpoint after every repository; stage 4 after every classification batch (`data/interim/stage*.checkpoint.json`). Re-run the same command with `--resume` (e.g. after a UCloud restart). Without `--resume`, a stage resets its own checkpoint and outputs.
* **Cached.** Every raw GitHub / crates.io response is stored under `data/raw/` keyed by URL + parameters, so reruns and restarts do not spend API quota. Delete `data/raw/` to refetch. Rate limits are handled (primary: pause until reset; secondary/`Retry-After`/5xx: exponential backoff).
* **Stages are independent.** Stage *n* reads only files written by stage *n−1* (`data/interim/…`), so any stage can be re-run alone, e.g. to change filter heuristics without refetching.
* **Reproduce.** `data/final/provenance.json` records the pipeline's git commit (and whether the tree was dirty), the full config, every repo's commit SHA at mining time, the classifier model (requested and served), the exact prompt and its hash, the sampling seed, and counts at every stage. Re-running with the same config, the same pipeline commit and the raw cache reproduces the data; the live GitHub state and LLM outputs may drift, which is why SHAs, raw cache and model names are recorded.
* **LLM backend.** Any OpenAI-compatible server: set `stage4.model`, `stage4.base_url` and `stage4.api_key_env` (defaults: `gpt-4o`, `https://api.openai.com/v1`, `OPENAI_API_KEY`). Temperature defaults to 0.

## Configuration reference

No domain pattern, list, endpoint, reason code or prompt text lives in code. Everything below is read from `config.yaml` and validated at load time (`ConfigError` lists every missing/mistyped key and every regex that does not compile); `pyo3-bug-miner doctor` re-checks all of it, including that the prompt files render. Regexes are compiled once and cached. Only structural constants (column order, record kinds, source labels, required reason codes) live in `pipeline/schema.py`.

| Section | What it controls |
|---|---|
| `matching` | `case_insensitive`, `word_char_class`: how every keyword/marker is matched (word-boundary semantics) |
| `github` | `accept_header`, `api_version`, `endpoints.*` (all REST paths), `search_result_cap`, `rate_limit_statuses`, `negative_cache_statuses`, `retry_after_header`, `secondary_limit_markers`, timeouts/retries |
| `crates_io` | `endpoints.*`, request interval |
| `stage1` | `repo_url_template`, `graphql_repo_fields`, `cargo.*` (manifest name, dependency sections, workspace/target tables), `exclusion_reasons.*`, `discovery.*` (URL/name regexes, search queries, qualifiers, sort, sharding) |
| `stage2` | `keywords`, `issue_query_params`, `skip_state_reasons`, `closing_keyword_regex` (one capture group = issue number), `timeline.*` event names, `pyo3_file_markers`, `max_commit_messages_per_item`, `skip_merge_commits` |
| `stage3` | `binding_rust_markers`, `boundary_keywords_in_text_or_diff`, `dedupe_priority`, `text_header_format`, `diff_changed_prefixes`, `diff_header_prefixes`, `exclusion_reasons.*` (the text written to `exclusions.csv`) |
| `stage4` | `system_prompt_file` / `user_prompt_file` (templates in `prompts/`, placeholders documented there), `other_label`, `confidence_levels`, `max_justification_sentences`, `json_fence_regex`, `sentence_split_regex`, retry messages, fallback record, proposal sources |
| `stage5` | `labellers`, `agent_prefix`, sample size/fraction/seed, `stratify_by` |

Changing the prompt files changes the recorded prompt hash in `provenance.json`.

## Outputs (`data/final/`)

* `bugs.csv` – one row per bug: links (issue/PR/commits), mined repo SHA, timestamps, category, sub-category, confidence, justification, model, prompt hash.
* `exclusions.csv` – every exclusion (repository, duplicate merge, filter) with its reason.
* `validation_sample.csv` – sample for human labelling; agent label hidden; empty `<labeller>_*` columns (names from `stage5.labellers`, default `labeller1`, `labeller2`). The agent labels are in `data/interim/validation_key.csv`.
* `proposed_categories.csv` – categories suggested by the model, kept separate from the scheme.
* `provenance.json`.

After both humans have filled `validation_sample.csv`:

```bash
uv run pyo3-bug-miner agreement --sample data/final/validation_sample.csv --key data/interim/validation_key.csv [--level sub_category]
```

reports Cohen's κ for labeller 1 vs 2 and each labeller vs the agent, with a confusion matrix and one-vs-rest per-category counts for each pair (`data/final/agreement.json`).

## Methodology (for the paper)

**Repository selection (Stage 1).** Not every PyO3 project is published on crates.io, so candidate repositories were collected from several complementary sources, each of which can be switched on or off in `config.yaml` (`stage1.discovery`): (a) the crates.io reverse-dependency list of the `pyo3` crate, mapped to each dependent crate's GitHub repository; (b) GitHub code search over `Cargo.toml` (queries covering plain, `[dependencies.pyo3]`-table, git, path and workspace declarations) and over `pyproject.toml`/`setup.py` for the `maturin` and `setuptools-rust` build backends, sharded by file size to get past the 1000-result cap; (c) GitHub repository search by topic (`pyo3`, `maturin`, `python-bindings`, …) and language, recursively sharded by star range and creation date so that every shard returns fewer than 1000 results; and (d) an optional researcher-supplied list of `owner/name` repositories. Candidates are merged and de-duplicated case-insensitively, and each repository records which source(s) found it. Discovery only produces leads: a repository was included only if (i) at least one `Cargo.toml` anywhere in its default-branch tree (all workspace members, any depth) declares `pyo3` as a dependency (regular, dev, build, target-specific or workspace dependency; registry, git or path form), (ii) it has at least 10 stars, (iii) its latest default-branch commit is after 2024-01-01, (iv) it is not a fork, (v) it is not archived, and (vi) it contains both Rust (`.rs`) and Python (`.py`/`.pyi`) source files. For each included repository we recorded its URL, star count, the PyO3 version requirement(s) found in its manifests, the commit SHA of the default branch at mining time, the mining date, the discovery source(s), and whether its crate(s) are published on crates.io (a crate counts as published if the registry has a crate of the same name whose `repository` field points at this repository). All thresholds are configuration values. Limitations: search-based discovery is not guaranteed to be exhaustive (GitHub search indexes are incomplete, and repositories lacking topics that also evade code search can be missed), and repositories with truncated git trees (very large repositories) may have deeply nested manifests unseen; the `extra_repos` list lets known projects be added manually.

**Candidate mining (Stage 2).** For each included repository we collected (a) closed issues, excluding those closed as "not planned", and merged pull requests whose title, body or labels match at least one of the boundary keywords (`PyRef`, `PyRefMut`, `borrow`, `BorrowMutError`, `GIL`, `Python<'py>`, `Py<T>`, `Bound`, `panic`, `segfault`, `use after free`, `unsafe`, `refcount`, `ownership`, `lifetime`, `__del__`, `pickle`, `send`, `sync`, `threading`; case-insensitive, whole-word); (b) the fix commits linked to them (commits of the pull request and its merge commit, closing commits and merged pull requests cross-referenced from the issue timeline); and (c) default-branch commits whose message matches a keyword and that modify Rust files using PyO3. For each candidate we stored the issue/PR text, linked SHAs, timestamps and the fix diff restricted to Rust files that use PyO3 (the diff contains PyO3 constructs, or the file lies in a crate that directly depends on `pyo3`) and the Python files changed alongside them.

**Filtering and deduplication (Stage 3).** Candidates that reference each other (issue ↔ pull request through closing keywords or cross-references) or share a fix commit were merged into a single bug. A bug was kept only if (i) a fix diff exists, (ii) the fix changes Rust code that uses PyO3, (iii) the changed lines contain binding constructs (PyO3 macros and types such as `#[pyclass]`, `#[pymethods]`, `PyRef`, `Bound<`, `Python<`, `allow_threads`, or FFI-facing constructs), and (iv) the report text, commit messages or changed lines contain boundary-related terms (GIL, borrow checking of Python-owned objects, lifetimes, reference counting, `unsafe`, threading, serialisation, …). Every excluded repository, merged duplicate and rejected bug is logged in `exclusions.csv` with the reason.

**Classification (Stage 4).** Each retained bug was classified by an LLM (model and endpoint configurable, temperature 0) into exactly one category and sub-category of the study's scheme, with a confidence (low/medium/high) and a 1–3 sentence justification quoting the report or code. Output is validated against the scheme; invalid output is retried and then labelled `unclassified/other` with a reason. The model can never add categories: suggested categories are written separately to `proposed_categories.csv`. The system prompt, its SHA-256, and the requested and served model names are recorded.

**Validation (Stage 5).** A proportional stratified random sample (strata = agent category) of max(100, 20 %) of the classified bugs was drawn with seed 42 (logged). Two human labellers independently label the sample without seeing the agent's label; agreement is quantified with Cohen's κ (human–human and human–agent) and per-category confusion matrices.

**Limitations.** Keyword search has limited recall; code search results are capped by GitHub (1,000 per query); "Python files they bind to" are approximated by Python files changed in the same fix; binding/boundary filtering is heuristic and its parameters are in `config.yaml`; PyO3 version is taken from the manifest requirement, not the resolved lockfile.

## Security

Tokens are read from environment variables only, are never logged (a redacting log filter masks token-like strings and secret env values) and are never written to the cache. The real category scheme must stay in a gitignored file.
