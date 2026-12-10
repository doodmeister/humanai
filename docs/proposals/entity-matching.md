# Enhancement proposal: entity matching for assertion keys

**Implementation packet** [WP-24](../PLAN.md#wp-24-entity-matching-for-assertion-keys). **Decision needed first:** [decisions.md #63](../decisions.md) (PROPOSED).

## The gap

Belief revision only compares memories whose assertion keys share subject, predicate and qualifier exactly (`CaptureService._rivals`). A subject is a free string chosen by whoever records the memory: an agent calling `experience_record`, or an extraction candidate (WP-23, which case-folds and reuses stored names). Nothing decides that two different names are the same subject.

Example: "Sam lives in Denver" is stored as `person:sam / lives_in / Denver`. Later the operator approves "Sam Lee moved to Austin" as `person:sam lee / lives_in / Austin`. Capture resolves it as `different_subject`: both stay active, `current` gives Denver for one name and Austin for the other, and nothing asks which is right. Typed `remember` compares raw strings, so even `Person:Sam` and `person:sam` are two subjects today.

SPEC 5 requires: "Implement entity resolution conservatively and make merges reversible." `docs/audit.md` row 5.6 lists the gap: no merging at all. The opposite failure is already gated: the false-memory case `no-fuzzy-entity-merge` requires that "Jon Smith from QA" and "Johnny in finance" never change what John Smith likes.

## Design

1. **One normal form for names.** Every path compares subjects and predicates by WP-23's `_norm` (trim, case-fold, runs of spaces and hyphens to `_`). Memory nodes gain `a_subject_norm` and `a_predicate_norm`; a migration backfills them; `find_by_key`, `_rivals`, `current` and the per-key write lock use them. The stored text stays as written. Under decision 1A this is the only automatic matching.
2. **A merge is an alias, never a rewrite.** `(:EntityAlias {id, namespace, scope, alias, canonical, version, lifecycle: active|revoked, reason, created_at, revoked_at})`, with `alias` and `canonical` in normal form.
   - One hop only: a canonical name cannot itself be an active alias, and merging into an alias targets its canonical. At most one active alias per namespace, scope and name. No merges across namespaces or scopes.
   - Memories keep their subject text. Belief revision, `current`, the WP-23 review view (`meets`) and the write lock resolve a subject to its canonical name before comparing. Locking on the canonical name keeps a write under the alias and a write under the canonical from racing.
   - Alias writes go through the canonical write door with an outbox event (context-cache invalidation; nothing changes in the vector index).
3. **Only the operator merges, after a preview.** `humanai entity merge "person:sam" "person:sam lee"` is a dry run. It shows the alias, the memory count under each name, and the keys that would start to compete (`lives_in: Denver | Austin`). `--apply` commits the alias and gives each competing pair the outcome a new conflicting write gets today. Same value: reported, nothing written. Different value: both `disputed`, with the targeted question. A merge never supersedes: the operator settles it afterwards with the existing correction path. Merging a name into `user` (the author) is allowed and flagged in the preview. There is no MCP tool for this. The API routes take the operator token, as `extract accept` does, so a host agent cannot merge (AGENTS.md law 2).
4. **Unmerge restores what the merge changed.** Every record whose lifecycle changed because of an alias carries `(:Memory)-[:VIA_ALIAS {prior_lifecycle, record_version}]->(:EntityAlias)`. That covers disputes made at merge time, and disputes or supersessions committed later while the rivals sat under the two different names. `humanai entity unmerge <alias id>` (dry run, then `--apply`) revokes the alias as a new version and walks those links, with no graph scan. A record still at the linked `record_version` gets a new version with its prior lifecycle. A record changed since is listed for review and left alone. History keeps every step.
5. **Suggestions, never merges.** A local, deterministic rule flags candidate pairs: same namespace and scope, both names carry open direct assertions, and one name's words begin the other's, type prefix included (`person:sam` and `person:sam lee`). It runs over the most recent `[entity] suggest_subjects_max` subject names. Suggestions appear in two places:
   - at extraction review, on a candidate whose subject has one ("possibly the same as `person:sam lee`, 3 memories; merge to make them meet");
   - in `humanai entity suggest`.

   Under decision 2A, `jon smith` / `john smith` and `johnny` / `john` are not suggested. Nicknames (Bob / Robert) are missed too: those are merged by hand.
6. **Extraction follows aliases.** After WP-23's `check_key` passes, a proposed subject maps through the active aliases. A note about "Sam" then meets Sam Lee's memories once the merge exists. Under decision 3A the prompt does not change.
7. **Contracts and export.** New `EntityAlias` v1 and `MergePreview` v1 (also used by unmerge). `MemoryRecord` is unchanged. Logical export goes to `format_version` 2 and carries aliases. Version 1 exports still import, with no aliases. `docs/contracts.md` is regenerated.

## Decisions for the operator (#63)

### 1. What may be matched without the operator

- **(A, recommended) Only the normal form.** `Person:Sam` and `person:sam` are one subject. Any other pair needs an operator merge.
- **(B) A, plus automatic merging of a suggestion that is unique in the namespace** (only one name starts with `sam`). The merge is still reversible. Risk: "unique" stops being true as memory grows, and a wrong merge disputes true memories until someone notices. This is hard to square with "conservatively".
- **(C) Nothing automatic.** Exact strings, as typed `remember` works today, so `Person:Sam` and `person:sam` stay two subjects.

### 2. What is suggested

- **(A, recommended)** The word-prefix rule (design 5), at extraction review and in `entity suggest`.
- **(B)** A, plus near spellings (one edit: Jon / John). Finds more, with more noise: the gate's Jon Smith would be suggested beside John Smith (shown only, never merged).
- **(C)** No suggestions. The operator finds pairs in `humanai entity list`.

### 3. Whether names go to the model

- **(A, recommended) No new egress.** Aliases resolve locally after the model answers. The key vocabulary from #60 keeps sending only the stored subject and predicate names it already sends.
- **(B)** Add aliases to the vocabulary lines (`person:sam lee (also: person:sam)`) so the model picks the canonical name itself. Sends the alias names too.
- **(C)** Ask the model whether two names are the same person, with their memories as context. This sends memory text through the egress door (recorded, budgeted, refused under `no_egress`). It is the most capable option and the most exposing.

## Acceptance tests

Real stores. A scripted reasoner where extraction is involved.

| Scenario | Evidence required |
| --- | --- |
| Normal form | `Person:Sam` and `person:sam` meet as one subject (duplicate or conflict). The migration backfills existing nodes; stored text is unchanged. |
| Merge preview | Dry run lists the counts and the competing pairs, and writes nothing. |
| Merge apply | Denver and Austin both become `disputed`, with the question; a same-value pair is reported and unchanged; `current` under either name returns the same records. |
| Writes after a merge | "Sam lives in Boston" meets Sam Lee's memories; `extract accept --as change` supersedes across the two names and is linked `VIA_ALIAS`. |
| Unmerge | Revoking restores the prior lifecycle of every linked record as new versions, history kept; a record changed since is listed, not touched; the names no longer compete. |
| Concurrency | A write under the alias and one under the canonical serialize on the canonical lock: no lost dispute. |
| Rules | Merging into an alias targets its canonical; cycles, self-merges and cross-namespace or cross-scope merges are refused. |
| Suggestions | `sam` / `sam lee` suggested; `jon smith` / `john smith` and `johnny` / `john` not (2A); suggesting never writes. |
| Extraction | Before the merge, review shows the suggestion; after it, a note subject "Sam" maps to the canonical name and review shows the conflict with Sam Lee. |
| Operator only | No MCP tool merges; the API refuses a merge without the operator token. |
| Replay and deletion | A retried merge returns the original receipt; merge and unmerge never recreate a deleted memory; tombstoned records are skipped. |
| Export and import | Aliases round-trip; a v1 export imports with none. |
| Egress (3A) | The extraction prompt is byte-for-byte what WP-23 sends for the same input. |
| No regression | Belief-revision and false-memory gate categories unchanged, including `no-fuzzy-entity-merge`; WP-23 extraction tests pass. |

## Not in scope

`Entity` nodes for `entity_refs` and entity-neighborhood expansion in retrieval (SPEC 6); merging predicates (`home_city` vs `lives_in`); nickname dictionaries; merges across namespaces or scopes; automatic merges beyond what decision 1 allows.

## As built (WP-24, decided 1A 2A 3A in #64)

Where the implementation differs from the design above:

- **Lock:** assertion writes, merges and unmerges share one in-process lock per namespace and scope, not one per
  canonical key. A merge group spans keys, and the daemon is the only writer.
- **Alias writes:** the alias is created in the same transaction as the disputes it causes, through the capture door.
  It has no outbox event of its own; the records it changes get theirs, and their caches are invalidated.
- **History:** a record an alias changes moves to a new `record_version` in place, as disputes always have. The
  prior state lives on its `VIA_ALIAS` link; the alias itself keeps both versions.
- **Extraction (design 6):** no mapping in `check_key`. Capture resolves every subject through the active aliases at
  review (`meets`) and at approval, which covers the same case.

## Claude Code pickup

Claim WP-24 after #63 is decided. Contracts first, then the normal form and its migration (first failing test: `Person:Sam` vs `person:sam`), then the alias store and canonical resolution in capture, then merge and unmerge with their previews, then suggestions and extraction review, then CLI, API, doctor check and export.
