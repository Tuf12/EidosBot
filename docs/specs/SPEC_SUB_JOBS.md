# Specification: Sub-Jobs & Parent-Job Inheritance

**Document:** `docs/specs/SPEC_SUB_JOBS.md`  
**Plan:** [`docs/plans/PLAN_SUB_JOBS.md`](../plans/PLAN_SUB_JOBS.md)  
**Status:** Proposed  
**Related Systems:** [`docs/PROJECT_JOBS.md`](../PROJECT_JOBS.md), [`docs/specs/SPEC_EPISODIC_DYNAMIC_SCOPING.md`](SPEC_EPISODIC_DYNAMIC_SCOPING.md), `eidos/jobs/`, `eidos/memory/`, `eidos/core/loop.py`

---

## 1. Executive Summary & Problem Statement

### 1.1. Problem Statement
Project Jobs (`PROJECT_JOBS.md`) solve scope drift by giving an ongoing project its own `job.yaml` brief, `notes/` depth documents, `artifacts/`, and isolated episodic recall. However, recurring multi-part projects—such as a comic strip series with many individual issues, a software app with distinct feature tracks, or a multi-phase build—currently face two bad options:

1. **One Monolithic Job:** Putting every issue/episode inside a single job (`job.yaml`) causes `decisions`, `documents`, `notes/`, and `artifacts/` to bloat indefinitely. Because `AgentLoop._assemble_system_prompt()` truncates `decisions[-5:]` and `documents[:6]`, recent issue details crowd out older shared rules, and unrelated artifacts collide in one folder.
2. **Duplicated Standalone Jobs:** Splitting each issue into an independent top-level job forces duplicating shared series rules (`canon_story_bible.md`, style boundaries, voice/render recipes, constraints) across every `job.yaml` and `notes/` directory. Updating a shared rule does not propagate, and episodic memory's strict `job_id` wall blocks useful series-wide lessons (e.g., TTS pitch recipes or animation bug fixes) learned in earlier issues.

While **Job Groups** (`group.yaml` in `PROJECT_JOBS.md` Section 14) allow child jobs to inherit a `skill` and an `integration`, a group folder has no `job.yaml` brief and no `notes/` depth documents of its own.

### 1.2. Proposed Solution: 1-Level Parent-Job Inheritance ("Sub-Jobs")
Introduce **Sub-Jobs** using **1-level parent-job inheritance** over the existing `job.yaml` + `notes/*.md` primitives:
- A **Parent Job** is a standard project job directory (`job.yaml` + `notes/`) holding shared series identity, boundaries, constraints, skills, integrations, and shared canon `.md` documents.
- A **Child Job (Sub-Job)** is a standard project job directory nested underneath a parent job (directly or under an organizational subfolder like `issues/` or `subjobs/`) containing its own focused `job.yaml`, `notes/`, `artifacts/`, and optional `queue.json`.
- **Runtime Composition:** Focusing a sub-job automatically loads and merges the parent job's rules, constraints, skills, integrations, and document index with the sub-job's own brief and `.md` notes—without duplicating parent fields into the child `job.yaml` on disk.
- **Dual-Key Episodic Recall (`job_id` + `child_job_id`):** Episodic memory ties episodes to both the main parent `job_id` and the specific `child_job_id`, keeping cross-project isolation strict while allowing exact sub-job hits to rank highest and parent/sibling sub-job lessons to remain recallable within the same job family.

---

## 2. Architectural Mandates

> **1. Same `job.yaml` + `notes/` primitive—no separate `subjob.yaml` schema.**  
> A sub-job is a `ProjectBrief` (`job.yaml`) whose ancestor directory contains a parent `job.yaml`. Every existing job tool (`focus_job`, `update_job_brief`, `read_job_document`, `close_job`, `BatchJobRunner`) works on sub-jobs.
>
> **2. Maximum 1 level of parent-job inheritance.**  
> Inheritance resolves only the **nearest** ancestor `job.yaml` above the child job (stopping before `~/EidosWorkspace/jobs/`). Deep N-level brief hierarchies are explicitly prohibited to prevent prompt bloat and ambiguous overrides.
>
> **3. Keep child `job.yaml` clean on disk.**  
> Parent fields are merged dynamically in memory by `load_manifest()`. Writing or updating a sub-job (`save_brief`, `update_brief`, `save_queue`) must **never** copy parent constraints, decisions, boundaries, or documents into the child's `job.yaml`.
>
> **4. One primary focus.**  
> EidosBot still focuses one primary job at a time (the active sub-job). The parent brief provides framing context and shared rules, not a competing focus state.
>
> **5. Dual-key episodic isolation (`job_id` + `child_job_id`).**  
> Foreign jobs (different `job_id`) remain strictly isolated unless bridged by the Entity Graph. Within the same `job_id` family, episodes from the active `child_job_id` receive the highest scope boost, while parent and sibling sub-job episodes remain eligible with clear scope labels.

---

## 3. Directory Layout & Precedence

A sub-job sits inside a parent job directory, either directly or under a navigation folder (e.g. `issues/`, `phases/`, `features/`):

```text
~/EidosWorkspace/jobs/
├── Eidos-Comics/                         # Optional group.yaml can still live here or above
│   ├── job.yaml                          # Parent job brief (series canon, style, shared rules)
│   ├── notes/
│   │   ├── INDEX.md
│   │   ├── canon_story_bible.md          # Shared character specs & measurements
│   │   └── qc_review_crew.md             # Shared QC checklist
│   ├── artifacts/                        # Series-wide shared assets
│   └── issues/                           # Optional navigation subfolder (no job.yaml)
│       ├── 07_snow_exe/                  # Sub-job 1
│       │   ├── job.yaml                  # Sub-job brief (parent_job_id + Snow.exe specifics)
│       │   ├── notes/
│       │   │   ├── INDEX.md
│       │   │   └── script.md             # Issue-specific script & panel notes
│       │   └── artifacts/                # Snow.exe PNGs, videos, renders
│       └── 08_next_strip/                # Sub-job 2
│           ├── job.yaml
│           ├── notes/
│           └── artifacts/
```

### Resolution Order with `group.yaml`
If a `group.yaml` also exists at or above the parent job, inheritance composes cleanly from outermost to innermost:
1. Nearest `group.yaml` (provides baseline `skill` and `integration`)
2. Nearest parent `job.yaml` (provides shared project brief, `constraints`, `boundary`, `skills`, `integrations`, `documents`)
3. Focused child `job.yaml` (provides sub-job `identity`, `decisions`, `open_questions`, specific `boundary`, `constraints`, `documents`, `queue.json`, and `directories`)

---

## 4. Schema & Manifest Merge Rules

### 4.1. `ProjectBrief` Additions (`eidos/jobs/types.py`)
Add optional parent-link metadata to `ProjectBrief`:

```yaml
# Inside ~/EidosWorkspace/jobs/Eidos-Comics/issues/07_snow_exe/job.yaml
job_id: job_20261203_020254_snow
name: "Issue #7: SNOW.EXE"
parent_job_id: job_20261122_115825_f93d    # Optional on disk; auto-resolved from ancestor job.yaml if omitted
status: active
focus: primary
identity:
  summary: 6-panel winter snow-day comic strip and animated video spin-off.
  goal: Finalize Panel 4 sled scarf clearance and render v16 strip.
  phase: review
...
```

- `parent_job_id` on disk is optional: if a `job.yaml` lives beneath an ancestor `job.yaml`, `BatchJobRunner._find_parent_job_yaml()` automatically resolves the parent even if `parent_job_id` was not manually written. When `create_job(..., parent_job=...)` creates a sub-job, it writes `parent_job_id` explicitly.
- **No parent brief fields are persisted into the child `job.yaml`.**

### 4.2. Runtime Manifest Merge (`BatchJobRunner.load_manifest()`)
When `load_manifest()` resolves a child job directory that has a parent `job.yaml`, it attaches parent metadata and merges additive fields into the returned runtime dict:

| Field | Merge Behavior | Rationale |
| :--- | :--- | :--- |
| `job_id`, `name`, `status`, `focus` | **Child only** | Focus identity belongs to the active sub-job. |
| `directories`, `components`, `progress` | **Child only** | Filesystem paths and batch queues stay isolated per sub-job. |
| `parent_job_id`, `parent_job_name`, `parent_job_dir` | **Populated from parent** | Enables prompt header, UI breadcrumbs, `ScopeResolver`, and document fallback. |
| `parent_identity` | **Populated from parent `identity`** | Gives the agent series-level framing without overwriting the sub-job's `identity`. |
| `identity` | **Child only** | Keeps current goal/phase focused on the sub-job. |
| `boundary` | **Parent preserved as `parent_boundary` + Child `boundary`** | Parent `this_is` / `this_is_not` / `distinct_from` act as series-wide guardrails; child narrows further. |
| `constraints` | **Parent + Child (ordered, deduplicated)** | Shared rules stay enforced alongside sub-job constraints. |
| `decisions` | **Parent preserved as `parent_decisions` + Child `decisions`** | Prevents parent history from pushing out child decisions, while keeping key parent decisions visible. |
| `open_questions` | **Child only** | Keeps active questions scoped to the work at hand. |
| `skills` | **Parent + Child (deduplicated by `name`; child `use_when` wins)** | Sub-jobs automatically inherit the parent job's skills/job mode. |
| `integrations` | **Parent + Child (deduplicated by `name`; child `use_when` wins)** | Sub-jobs automatically inherit the parent job's attached MCP apps. |
| `documents` | **Parent (`source: "parent"`) + Child (`source: "child"`)** | Both canon docs and sub-job docs appear in the `Documents` index. |

---

## 5. Prompt Injection & Depth Document Resolution

### 5.1. System Prompt Block (`AgentLoop._assemble_system_prompt()`)
When a sub-job is focused, the prompt renders the parent context concisely ahead of the sub-job brief:

```text
---
PRIMARY SUB-JOB: Issue #7: SNOW.EXE (job_20261203_020254_snow)
Parent Job: Eidos and Tuf Comic Strip (job_20261122_115825_f93d)
Parent Summary: Ongoing funny newspaper-style comic series starring Tuf and EidosBot...
- Status: active
- Working Directory: .../Eidos-Comics/issues/07_snow_exe
- Parent Directory: .../Eidos-Comics
...
Parent Boundary:
- This is: A fun creative series reimagining Tuf and EidosBot...
- This is not: Not a single one-off image; not vampire lore...
Sub-Job Boundary:
- This is: 6-panel winter snow-day story (Forecast > Shovel > Snowman > Sled > Wipeout > Cocoa)
...
Constraints (inherited + sub-job):
- [series constraints + sub-job constraints]
Parent Decisions (pinned):
- [up to last 3 parent decisions]
Sub-Job Decisions:
- [up to last 5 child decisions]
Skills:
- [merged parent + child skills]
Parent Documents (read only when the step matches):
- parent:notes/canon_story_bible.md (Shared body/neck/scarf measurements) [Read when: Before drawing/editing any pose]
Sub-Job Documents (read only when the step matches):
- notes/script.md (Panel 1-6 dialogue and staging) [Read when: Editing Snow.exe dialogue]
If a similar memory or search result conflicts with this brief, follow the brief.
---
```

### 5.2. `read_job_document` Parent Fallback (`BatchJobRunner.read_document()`)
`read_job_document(path, heading)` resolves `path` in the following order:
1. If `path` starts with `parent:` (e.g. `parent:notes/canon_story_bible.md`), strip `parent:` and search exclusively under `parent_job_dir` (`parent_job_dir/`, `parent_job_dir/notes/`, `parent_job_dir/artifacts/`).
2. Otherwise, search the active sub-job directory first (`job_dir/`, `job_dir/notes/`, `job_dir/artifacts/`).
3. If not found in the sub-job directory and the job has a parent, fall back to `parent_job_dir` (`parent_job_dir/`, `parent_job_dir/notes/`, `parent_job_dir/artifacts/`).
4. Return `source: "parent"` or `"child"` in the tool response so the agent knows which scope the document came from.

---

## 6. Job Management Tools (`eidos/core/tool_registry.py` & `eidos/jobs/runner.py`)

Extend existing base job tools without adding separate `subjob_*` tools:

| Tool | Behavior Change |
| :--- | :--- |
| `create_job` | Add optional `parent_job: str` parameter (parent job ID, name, or path). When set, creates the new directory under `<parent_job_dir>/subjobs/<slug>` (or `<parent_job_dir>/<subpath>` if `output_dir` or `/` path is given), writes `parent_job_id` in `job.yaml`, inherits parent skill activation on focus, and leaves parent `job.yaml` untouched. Also auto-detects parent if `output_dir` is inside an existing job directory. |
| `focus_job` | Unchanged signature. Focusing any sub-job loads its merged manifest via `load_manifest()`, unlocks merged parent+child skills/integrations, and persists the sub-job ID in `focus.yaml` and `conversation_store`. |
| `list_jobs` | Add optional `parent_job: str` filter to list sub-jobs under a specific parent job. Each entry includes `parent_job_id`, `parent_job_name`, and `is_subjob`. |
| `update_job_brief` | Continues updating the focused sub-job's `job.yaml` by default (never writing parent fields into it). Passing `job_id=<parent_job_id>` (or `target_parent: true`) updates the parent `job.yaml` and refreshes the in-memory merged manifest. |

---

## 7. Dual-Key Episodic Recall (`job_id` + `child_job_id`)

### 7.1. Why Both `job_id` and `child_job_id`
Using a single `job_id` column cannot express both "this belongs to the Eidos Comic Strip series" and "this specifically happened in Issue #7 (`SNOW.EXE`)". Tying episodic recall through both keys solves both needs:
- **Exact Sub-Job Recall:** When continuing Issue #7, experiences from Issue #7 rank highest.
- **Cross-Sub-Job / Parent Reuse:** Procedural lessons learned in Issue #4 or #5 (e.g., *"`GuyNeural` pitched 1.23025x fixes Eidos's voice"*, *"avoid animating parent group + child parts in the same manim `play()` call"*) share the same `job_id` and can still be surfaced when working on Issue #8.
- **Cross-Project Isolation Preserved:** Episodes from unrelated projects (e.g., `Pole Barn Takeoff` or `EidosBot IDE Fork`) have a different `job_id` and continue to be strictly pruned unless bridged by the Entity Graph.

### 7.2. Canonical Key Mapping
To keep queries simple and index-friendly, `TaskScope` and `EpisodeMetadata` use:
- **`job_id`**: The **root/main project job ID** (`parent_job_id` if the active job is a sub-job; otherwise the active job's own `job_id`).
- **`child_job_id`**: The **sub-job's `job_id`** when focused on a sub-job; `None` when focused on a standalone job or directly on a parent job.

Example:

| Active Focus | `TaskScope.job_id` | `TaskScope.child_job_id` |
| :--- | :--- | :--- |
| Standalone job (`job_pole_barn`) | `job_pole_barn` | `None` |
| Parent job directly (`job_eidos_comics`) | `job_eidos_comics` | `None` |
| Sub-job (`job_snow_exe` under `job_eidos_comics`) | `job_eidos_comics` | `job_snow_exe` |

### 7.3. Schema Extensions (`eidos/memory/types.py` & `eidos/memory/episodic_store.py`)
1. **`TaskScope`, `EpisodeMetadata`, `EpisodicSearchResult`:** Add `child_job_id: Optional[str] = None`.
2. **SQLite Migration (`episodic.db`):**
   ```sql
   ALTER TABLE episodes ADD COLUMN child_job_id TEXT;
   CREATE INDEX IF NOT EXISTS idx_episodes_job_child ON episodes(job_id, child_job_id);
   ```
3. **`ScopeResolver.resolve_current_scope()`:**
   Reads `active_job.get("parent_job_id")` and `active_job.get("job_id")`:
   - If `parent_job_id` is present: `job_id = parent_job_id`, `child_job_id = active_job["job_id"]`.
   - Otherwise: `job_id = active_job["job_id"]`, `child_job_id = None`.

### 7.4. Scope Isolation & Calibrated Re-Ranking (`EpisodicStore._evaluate_candidate_scope()`)
When `scope.job_id` is set:

1. **Boundary Isolation:**
   - If `cand_job_id == scope.job_id`: **Keep** (`cross_job_shared = False`). This admits parent-level episodes (`cand_child_job_id is None`), exact sub-job episodes (`cand_child_job_id == scope.child_job_id`), and sibling sub-job episodes under the same parent.
   - If `cand_job_id != scope.job_id` (foreign project): **Strict pruning** for pure vector hits; keep **only** if `matched_entity_count > 0` (`cross_job_shared = True`).
   - If `cand_job_id is None` (unscoped): Keep general environment pitfalls (`outcome != "success"` or `has_pitfall`) or entity-matched hits; prune unscoped pure-vector successes.

2. **Calibrated Hierarchical Boost ($\Delta_{job} + \Delta_{child\_job}$):**
   Replace the flat `+0.25` job boost with a two-tier boost when `scope.job_id == cand_job_id`:
   - **Same `job_id` base:** `+0.20`
   - **Exact sub-job match** (`scope.child_job_id` set and `cand_child_job_id == scope.child_job_id`): **`+0.25` additional** (total **`+0.45`**)
   - **Parent-level episode while inside a sub-job** (`scope.child_job_id` set and `cand_child_job_id is None`): **`+0.10` additional** (total **`+0.30`**)
   - **Parent-level focus matching parent-level episode** (`scope.child_job_id is None` and `cand_child_job_id is None`): **`+0.10` additional** (total **`+0.30`**)
   - **Sibling sub-job** (`scope.child_job_id` set and `cand_child_job_id != scope.child_job_id`): keeps the `+0.20` family boost, so it remains discoverable for reusable series techniques without outranking exact sub-job or parent-level hits of equal semantic similarity.

3. **SQLite Direct Candidate Fetch:**
   Update the job-scoped SQL pre-fetch in `EpisodicStore.search()` (`WHERE job_id = ?`) to order exact `child_job_id` matches first (`ORDER BY CASE WHEN child_job_id = ? THEN 0 WHEN child_job_id IS NULL THEN 1 ELSE 2 END`) so sibling episodes cannot crowd out the active sub-job's episodes before re-ranking.

4. **Prompt & XML Tag Labeling:**
   - **`retrieve_macro_context()`:**
     - Exact sub-job match: `[Sub-Job: {child_job_id} | Job: {job_id}]`
     - Parent-level match: `[Parent Job: {job_id}]`
     - Sibling sub-job match: `[Sibling Sub-Job: {child_job_id} | Job: {job_id}]`
     - Foreign entity-graph match: `[Cross-Job Entity Match: {job_id}]` (plus `/{child_job_id}` if present)
   - **`RecallStreamInterceptor` (`<recalled_memory>`):** Include `job_id="..."` and (when non-null) `child_job_id="..."` attributes on the XML container.

---

## 8. Batch Workers & UI Scope Tags

### 8.1. `SkillJobProcessor` (`eidos/jobs/processor.py`)
`BatchJobRunner.step_next()` passes `parent_identity`, `parent_boundary`, `parent_constraints`, and `parent_decisions` in `context`. `SkillJobProcessor._format_brief_block()` renders the parent boundary before the sub-job brief so per-item workers respect both series canon and sub-job specifics.

### 8.2. Gateway, Floating Pill & Web Header
- **`job_focus` payload (`eidos/gateway/server.py`, `eidos/ui/app.py`, `web/src/types/gateway.ts`):**
  Add optional `parent_job_id` and `parent_name` to `primary`:
  ```json
  {
    "primary": {
      "job_id": "job_20261203_020254_snow",
      "name": "Issue #7: SNOW.EXE",
      "parent_job_id": "job_20261122_115825_f93d",
      "parent_name": "Eidos and Tuf Comic Strip",
      "phase": "review",
      "status": "active",
      "path": "..."
    }
  }
  ```
- **Floating Pill (`eidos/ui/pill.py`) & Web Header (`web/src/components/Header.tsx`):**
  Display `Job · Eidos and Tuf Comic Strip › Issue #7: SNOW.EXE` (truncated cleanly if long), with parent details in the tooltip.

---

## 9. Backward Compatibility & Out of Scope

- **Backward Compatibility:**
  - Existing standalone jobs, `group.yaml` groups, and legacy `episodes` rows (`child_job_id IS NULL`) require no manual migration and continue working identically.
  - Existing `conversation_store` conversation-to-job bindings store the focused sub-job's `job_id`; restoring a conversation calls `load_manifest(job_id)` and automatically reconstructs the parent link.
- **Out of Scope:**
  - Multi-level (>1 parent) job hierarchies.
  - Automatic migration/splitting of existing monolithic jobs (can be done manually or via a separate user task).
  - Click-through sub-job creation UI in the web header.
