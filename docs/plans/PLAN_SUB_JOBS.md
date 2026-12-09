# Implementation Plan: Sub-Jobs & Parent-Job Inheritance

**Specification:** [`docs/specs/SPEC_SUB_JOBS.md`](../specs/SPEC_SUB_JOBS.md)  
**Related Systems:** [`docs/PROJECT_JOBS.md`](../PROJECT_JOBS.md), [`docs/specs/SPEC_EPISODIC_DYNAMIC_SCOPING.md`](../specs/SPEC_EPISODIC_DYNAMIC_SCOPING.md), [`docs/plans/PLAN_EPISODIC_DYNAMIC_SCOPING.md`](PLAN_EPISODIC_DYNAMIC_SCOPING.md)  
**Target Modules:** `eidos/jobs/types.py`, `eidos/jobs/runner.py`, `eidos/jobs/processor.py`, `eidos/core/tool_registry.py`, `eidos/core/loop.py`, `eidos/memory/types.py`, `eidos/memory/scope_resolver.py`, `eidos/memory/episodic_store.py`, `eidos/memory/recall_stream.py`, `eidos/gateway/server.py`, `eidos/ui/app.py`, `eidos/ui/pill.py`, `web/src/types/gateway.ts`, `web/src/components/Header.tsx`  
**Status:** Proposed  
**Estimated Complexity:** Medium (Manifest inheritance, dual-key episodic scoping/migration, prompt assembly, tool wiring, and UI breadcrumb tags)

---

## 1. Objectives & Architectural Guardrails

### Primary Goal
Implement **1-level Parent-Job Inheritance (Sub-Jobs)** across the Project Jobs engine, AgentLoop prompt/tools, batch workers, UI tags, and Episodic Memory (`job_id` + `child_job_id`) so multi-part creative or engineering projects (such as comic strip series with many individual issues) share a single parent `job.yaml` and `notes/` canon while scoping active work, decisions, artifacts, and episodic recall to the active sub-job.

### Non-Negotiable Guardrails
1. **1-Level Inheritance Cap:** `BatchJobRunner._find_parent_job_yaml()` walks upward only to the **nearest** ancestor `job.yaml` before `default_jobs_dir`. Never merge grand-parent chains.
2. **Clean On-Disk Child Briefs:** `save_brief()`, `update_brief()`, and `save_queue()` must only serialize child-owned fields to the child's `job.yaml`. Parent data is merged dynamically in `load_manifest()` at read time.
3. **Non-Breaking SQLite Migration:** Adding `child_job_id TEXT` to `episodes` in `episodic.db` must use safe `ALTER TABLE` checks under `EpisodicStore._lock`, preserving full compatibility with legacy episodes where `child_job_id IS NULL`.
4. **PC Resource Protection (User Rule Compliance):** All verification must use isolated, lightweight `pytest` unit tests against temporary directories and `:memory:` / temp SQLite databases. **Never run full-app integration suites back-to-back** that boot the desktop/gateway processes and overload the PC.
5. **Backward Compatibility:** Standalone jobs, `group.yaml` bindings, `focus.yaml`, and `conversation_store` records continue working without requiring migration.

---

## 2. File Modification Inventory

| File | Change Type | Responsibility |
| :--- | :--- | :--- |
| `eidos/jobs/types.py` | Modification | Add optional `parent_job_id` to `ProjectBrief` and `source` (`"child"` \| `"parent"`) metadata on `JobDocument`. |
| `eidos/jobs/runner.py` | Modification | Implement `_find_parent_job_yaml()`, parent+child merge in `load_manifest()`, parent-aware `create_project_job()`, `list_jobs()` hierarchy metadata/filter, `read_document()` parent fallback, and `update_brief()` guardrails. |
| `eidos/jobs/processor.py` | Modification | Render `parent_identity`, `parent_boundary`, and `parent_constraints` ahead of child brief in `SkillJobProcessor._format_brief_block()`. |
| `eidos/core/tool_registry.py` | Modification | Extend `create_job` (`parent_job`), `list_jobs` (`parent_job`), `update_job_brief` (`target_parent`), and `read_job_document` descriptions. |
| `eidos/core/loop.py` | Modification | Render parent+child brief sections in `_assemble_system_prompt()`, pass `parent_job_id`/`child_job_id` through tool handlers (`create_job`, `list_jobs`, `update_job_brief`), and persist `child_job_id` on indexed episodes. |
| `eidos/memory/types.py` | Modification | Add `child_job_id: Optional[str] = None` to `TaskScope`, `EpisodeMetadata`, and `EpisodicSearchResult`. |
| `eidos/memory/scope_resolver.py` | Modification | Map `parent_job_id` -> `TaskScope.job_id` and sub-job `job_id` -> `TaskScope.child_job_id` in `resolve_current_scope()`. |
| `eidos/memory/episodic_store.py` | Modification | Migrate `episodes` schema (`child_job_id` + index), persist `child_job_id` in `index_episode()`, implement hierarchical `(job_id, child_job_id)` isolation/boosts in `_evaluate_candidate_scope()` and `search()`, and update `retrieve_macro_context()` labels. |
| `eidos/memory/recall_stream.py` | Modification | Include `child_job_id` attribute in `<recalled_memory>` XML output and preserve parent/child distinction in mid-stream recall. |
| `eidos/gateway/server.py`, `eidos/ui/app.py`, `eidos/ui/pill.py`, `web/src/types/gateway.ts`, `web/src/components/Header.tsx` | Modification | Add `parent_job_id` and `parent_name` to `job_focus` payload and render parent › sub-job breadcrumb tags. |
| `tests/test_sub_jobs.py` | **New File** | Isolated unit tests for manifest inheritance, disk cleanliness, document fallback, sub-job tools, and dual-key episodic recall. |

---

## 3. Detailed Phase-by-Phase Implementation Plan

### Phase 1: Schema, Manifest Inheritance & Document Fallback (`eidos/jobs/types.py`, `eidos/jobs/runner.py`)

1. **Extend `ProjectBrief` & `JobDocument` (`eidos/jobs/types.py`):**
   - Add `parent_job_id: Optional[str] = None` to `ProjectBrief`.
   - Include `"parent_job_id": self.parent_job_id` in `to_dict()` only when non-null, and parse it in `from_dict()`.
   - Add optional `source: Optional[str] = None` (`"child"` or `"parent"`) to `JobDocument` (runtime-only or ignored if absent on disk).

2. **Parent Discovery (`BatchJobRunner._find_parent_job_yaml(job_dir: Path)`):**
   - Walk upward starting at `job_dir.resolve().parent` up to `self.default_jobs_dir.resolve()` (inclusive).
   - Return the **first** `job.yaml` found, or `None` if none exists.
   - Guard against self-matching (`candidate.parent != job_dir.resolve()`).

3. **Merged Runtime Manifest in `BatchJobRunner.load_manifest()`:**
   - First load the child's own `job.yaml` (and apply `group.yaml` inheritance if applicable).
   - Resolve `parent_yaml = self._find_parent_job_yaml(job_dir)` (or fall back to `self._resolve_job_dir(manifest_data["parent_job_id"])` if explicitly set and moved).
   - Load the parent's manifest (using the parent's `job.yaml` + `group.yaml` **without** recursing into any grandparent, enforcing the 1-level cap).
   - Populate merged runtime fields on `manifest_data`:
     - `parent_job_id`, `parent_job_name`, `parent_job_dir`
     - `parent_identity`, `parent_boundary`, `parent_decisions`
     - `constraints`: ordered deduplicated union of `parent.constraints + child.constraints`
     - `skills`: deduplicated merge of `parent.skills + child.skills` (preserving child `use_when` if both name the same skill; update `skill_name`/`skill` fallback if child had none)
     - `integrations`: deduplicated merge of `parent.integrations + child.integrations`
     - `documents`: `[ {**d, "source": "parent"} for d in parent.documents ] + [ {**d, "source": "child"} for d in child.documents ]`

4. **Sub-Job Creation, Listing & Document Fallback (`eidos/jobs/runner.py`):**
   - **`create_project_job(..., parent_job: Optional[str] = None)`:**
     - If `parent_job` is given, resolve `parent_dir = self._resolve_job_dir(parent_job)` and load parent `job_id`.
     - Default `out_path` under `parent_dir / "subjobs" / slug` (or `parent_dir / Path(*parts)` if `name` contains `/`).
     - If `output_dir` was passed without `parent_job`, check `_find_parent_job_yaml(out_path)` and auto-populate `parent_job_id`.
   - **`list_jobs(group=None, parent_job=None, include_archived=False)`:**
     - If `parent_job` is supplied, resolve `search_root` to that parent job's directory and return only child sub-jobs underneath it (excluding the parent itself unless requested).
     - Add `parent_job_id`, `parent_job_name`, and `is_subjob` to each returned entry.
   - **`read_document(job_id_or_path, relative_path, heading=None)`:**
     - Support explicit `parent:` prefix (`parent:notes/canon_story_bible.md`) targeting `parent_job_dir`.
     - Otherwise check `job_dir` (`root`, `notes/`, `artifacts/`), and if not found and `parent_job_dir` exists, fall back to `parent_job_dir` (`root`, `notes/`, `artifacts/`).
     - Include `"source": "parent" | "child"` in the result dictionary.
   - **`update_brief()` / `save_brief()`:**
     - Ensure `ProjectBrief` only writes child fields to the child `job.yaml` on disk (do not persist merged parent fields into `constraints`, `skills`, `integrations`, or `documents`).

---

### Phase 2: Dual-Key Episodic Recall (`job_id` + `child_job_id`)

1. **Extend Memory Schemas (`eidos/memory/types.py`):**
   - Add `child_job_id: Optional[str] = None` to `TaskScope`, `EpisodeMetadata`, and `EpisodicSearchResult`.

2. **Update `ScopeResolver.resolve_current_scope()` (`eidos/memory/scope_resolver.py`):**
   - Check `parent_job_id = active_job.get("parent_job_id")` and `own_job_id = active_job.get("job_id")`.
   - If `parent_job_id`:
     - `job_id = parent_job_id`
     - `child_job_id = own_job_id`
   - Else:
     - `job_id = own_job_id`
     - `child_job_id = None`

3. **SQLite Migration & Indexing (`eidos/memory/episodic_store.py`):**
   - In `_ensure_episode_schema_migrations()`:
     ```sql
     ALTER TABLE episodes ADD COLUMN child_job_id TEXT;
     CREATE INDEX IF NOT EXISTS idx_episodes_job_child ON episodes(job_id, child_job_id);
     ```
   - Update `index_episode()` and all `SELECT` lists in `search()` and `_search_numpy_fallback()` to read/write `child_job_id`.
   - Update `_finish_and_index_episode()` in `eidos/core/loop.py` to copy `scope.child_job_id` onto `rec.metadata.child_job_id`.

4. **Hierarchical Scoping & Re-Ranking (`eidos/memory/episodic_store.py`):**
   - Update `_evaluate_candidate_scope(...)` to accept `cand_child_job_id: Optional[str]`:
     - When `scope.job_id` matches `cand_job_id`:
       - Keep candidate (`cross_job_shared = False`).
       - Award `+0.20` family base boost.
       - If `scope.child_job_id` is set and `cand_child_job_id == scope.child_job_id`: award `+0.25` extra (`+0.45` total).
       - Else if `cand_child_job_id is None` (parent-level episode): award `+0.10` extra (`+0.30` total).
     - When `scope.job_id` differs from `cand_job_id`: enforce existing strict vector pruning + Entity Graph bridge (`cross_job_shared = True`).
   - Update the `WHERE job_id = ?` SQL pre-fetch in `search()` so exact `child_job_id` rows are fetched first before `LIMIT`.
   - Update `retrieve_macro_context()` scope tags:
     - `[Sub-Job: {child_job_id} | Job: {job_id}]`
     - `[Parent Job: {job_id}]`
     - `[Sibling Sub-Job: {child_job_id} | Job: {job_id}]`
     - `[Cross-Job Entity Match: {job_id}]`

5. **Mid-Stream `<recall>` XML Tagging (`eidos/memory/recall_stream.py`):**
   - Emit `child_job_id="{res.child_job_id}"` on `<recalled_memory>` when present so the model clearly distinguishes sub-job vs parent vs sibling memories during thought-stream recall.

---

### Phase 3: Prompt Assembly, Base Tools & Batch Workers (`eidos/core/tool_registry.py`, `eidos/core/loop.py`, `eidos/jobs/processor.py`)

1. **Tool Schema Updates (`eidos/core/tool_registry.py`):**
   - `create_job`: add `parent_job` string property (`"Optional parent job ID, name, or path to create this as a sub-job inheriting the parent's rules, skills, and canon docs."`).
   - `list_jobs`: add `parent_job` string property (`"Optional parent job ID, name, or path to list only its sub-jobs."`).
   - `update_job_brief`: add `target_parent: bool` property (`"Set true to update the parent job brief instead of the focused sub-job."`).
   - `read_job_document`: document `parent:` prefix support in parameter description.

2. **AgentLoop Dispatch & System Prompt (`eidos/core/loop.py`):**
   - In `_assemble_system_prompt()`:
     - If `self.active_job.get("parent_job_id")` is present, format `PRIMARY SUB-JOB` with `Parent Job`, `Parent Summary`, `Parent Boundary`, `Parent Decisions` (up to 3), merged `Constraints`, merged `Skills`, and clearly labeled `Parent Documents` (`parent:...`) + `Sub-Job Documents`.
   - In `_dispatch_tool()`:
     - `create_job`: pass `parent_job=args.get("parent_job")` to `self.jobs.create_project_job(...)`, then reload merged manifest via `self.jobs.load_manifest(brief.job_id)` so `self.active_job` and inherited skills activate immediately.
     - `list_jobs`: pass `parent_job=args.get("parent_job")`.
     - `update_job_brief`: if `args.get("target_parent")` and `self.active_job.get("parent_job_id")`, target `parent_job_id`; afterward, if the active job's parent was updated, reload `self.active_job` via `self.jobs.load_manifest(curr_id)` so inherited fields refresh in memory immediately.

3. **Batch Processor Support (`eidos/jobs/processor.py` & `eidos/jobs/runner.py`):**
   - In `BatchJobRunner.step_next()`, include `parent_job_name`, `parent_identity`, `parent_boundary`, and `parent_decisions` in `context` when present on `manifest`.
   - In `SkillJobProcessor._format_brief_block()`, prepend parent boundary/constraints before the sub-job brief block.

---

### Phase 4: Gateway & UI Scope Breadcrumbs (`server.py`, `app.py`, `pill.py`, `Header.tsx`, `gateway.ts`)

1. **Payload Extension (`eidos/gateway/server.py` & `eidos/ui/app.py`):**
   - Include `"parent_job_id": active_job.get("parent_job_id")` and `"parent_name": active_job.get("parent_job_name")` inside `primary` when present.
2. **TypeScript Types & Web Header (`web/src/types/gateway.ts`, `web/src/components/Header.tsx`):**
   - Add optional `parent_job_id?: string` and `parent_name?: string` to `PrimaryJobInfo`.
   - Render `Job · {parent_name} › {name}` (with full parent + sub-job tooltip).
3. **Desktop Floating Pill (`eidos/ui/pill.py`):**
   - Update `update_job_scope()` to render `Job · {parent_name} › {j_name}` when `parent_name` is present and include `Parent Job` in the pill tooltip.

---

### Phase 5: Isolated Unit Tests & Verification (`tests/test_sub_jobs.py`)

Run lightweight unit tests only (using `tempfile.TemporaryDirectory()` and mock embeddings; no full-app boots):

1. **`test_parent_job_manifest_inheritance_and_disk_cleanliness()`:**
   - Create parent job with boundary, constraints, skills, decisions, and `notes/canon.md`.
   - Create child sub-job via `create_project_job(..., parent_job=parent.job_id)`.
   - Verify `load_manifest(child.job_id)` merges skills/constraints/documents and exposes `parent_job_id`, `parent_boundary`, `parent_identity`.
   - Update child brief via `update_brief()` and verify raw child `job.yaml` on disk does **not** duplicate parent fields.
   - Verify 1-level cap: a grandchild directory does not merge grandparent fields.
2. **`test_read_job_document_child_first_then_parent_fallback()`:**
   - Create `notes/script.md` in child and `notes/canon.md` in parent.
   - Verify `read_document(child.job_id, "notes/script.md")` returns `source == "child"`.
   - Verify `read_document(child.job_id, "notes/canon.md")` and `"parent:notes/canon.md"` return `source == "parent"`.
3. **`test_dual_key_episodic_recall_hierarchy()`:**
   - Index 4 episodes with similar embeddings:
     - `ep_child`: `job_id=parent_id`, `child_job_id=child_a_id`
     - `ep_parent`: `job_id=parent_id`, `child_job_id=None`
     - `ep_sibling`: `job_id=parent_id`, `child_job_id=child_b_id`
     - `ep_foreign`: `job_id=other_job_id`, `child_job_id=None`
   - Search with `TaskScope(job_id=parent_id, child_job_id=child_a_id)`:
     - Assert `ep_foreign` is strictly pruned (without shared entity).
     - Assert ranking order is `ep_child` > `ep_parent` > `ep_sibling`.
   - Verify `retrieve_macro_context()` labels `[Sub-Job: ...]`, `[Parent Job: ...]`, and `[Sibling Sub-Job: ...]`.
4. **`test_scope_resolver_maps_parent_and_child_ids()`:**
   - Verify `ScopeResolver.resolve_current_scope(active_job=merged_child_manifest)` sets `scope.job_id == parent_id` and `scope.child_job_id == child_id`.
   - Verify standalone job sets `scope.job_id == own_id` and `scope.child_job_id is None`.

---

## 4. Rollout Checklist

- [ ] **Phase 1:** `eidos/jobs/types.py` & `eidos/jobs/runner.py` (parent discovery, 1-level merge, clean saves, `read_document` fallback, `create_project_job` & `list_jobs`)
- [ ] **Phase 2:** `eidos/memory/types.py`, `eidos/memory/scope_resolver.py`, `eidos/memory/episodic_store.py`, `eidos/memory/recall_stream.py` (schema migration, dual-key indexing, hierarchical boosts & labels)
- [ ] **Phase 3:** `eidos/core/tool_registry.py`, `eidos/core/loop.py`, `eidos/jobs/processor.py` (prompt assembly, tool schemas & dispatch, batch worker brief)
- [ ] **Phase 4:** `eidos/gateway/server.py`, `eidos/ui/app.py`, `eidos/ui/pill.py`, `web/src/types/gateway.ts`, `web/src/components/Header.tsx` (UI breadcrumbs)
- [ ] **Phase 5:** `tests/test_sub_jobs.py` + targeted regression run on `tests/test_jobs.py` and `tests/test_dynamic_scoping.py`
