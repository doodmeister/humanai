# Demo transcript (WP-19)

Real commands and their real output, recorded on a clean install made from a fresh `git clone` of commit 9ee142b
(WP-19 clean replay): new data root, nothing shared with the operator's install, no model provider enabled. Every
id below is an evidence id that can be looked up on that install (`memory_get`, `/v1/tasks/<id>`, `humanai ui`).
Long JSON is cut where marked; search results are summarized as rank, id, lifecycle, score and content.

The only configuration is the local tool grant that README "Let the service run tasks" describes (`[tools]
allowed_roots` and `allowlist`), which section 3 needs. The path contains a space and non-ASCII characters
(`humanai clean Ã¼`).

What it shows:
1. Demo data is explicit and inspectable: plan first (`--dry-run`), then the write, then the export with ids.
2. Remember -> idempotent replay -> search -> correction (supersedes, with history) -> stale correction refused
   -> deletion through the same door the UI uses -> gone from search and `memory_get`.
3. A user-authorized goal runs a real `pytest` inside its grant, without any provider. The task trace shows the act,
   its receipt (exit status 0, output hash) and the critic's checks, each tied to that receipt id. The outcome is
   published as an episode.

---
Recorded 2026-12-04T17:51:01+00:00 on a clean install (data root `home-demo2`), Windows PowerShell, `uv run humanai ...` from the source tree.

## 1. Demo data (explicit only; a new install starts empty)

```
> uv run humanai demo --dry-run
{
  "dry_run": true,
  "namespace": "demo",
  "source_namespace": "demo",
  "valid": true,
  "counts": {
    "event": {
      "create": 3
    },
    "memory": {
      "create": 5
    },
    "goal": {
      "create": 2
    },
    "tombstone": {
      "tombstone": 1
    },
    "goal_version": {
      "in_document": 1
    }
  },
  "errors": [],
  "warnings": [],
  "items": [
    {
      "type": "event",
      "id": "68cfbd10-77d4-5f9c-ae83-a165fac330f0",
      "action": "create",
      "detail": ""
    },
    {
      "type": "event",
      "id": "ebebcf86-9877-5ef7-aa3d-fe87975a4dd9",
      "action": "create",
      "detail": ""
    },
    {
      "type": "event",
      "id": "4a2ed8c4-072a-5f7c-8780-6933b7989e47",
      "action": "create",
      "detail": ""
    },
    {
      "type": "memory",
      "id": "b90cb0bb-e361-5a23-b558-505c3681c50b",
      "action": "create",
      "detail": ""
    },
    {
      "type": "memory",
      "id": "e32078ae-800e-573b-a0b7-b8f440bfdff9",
      "action": "create",
      "detail": ""
    },
    {
      "type": "memory",
      "id": "d2efc844-4552-5c4a-842b-f8cbe0062289",
      "action": "create",
      "detail": ""
    },
    {
      "type": "mem
```
(exit 0)

```
> uv run humanai demo
  },
  "deletions": {
    "deleted_again": 0,
    "tombstones_added": 1,
    "already": 0
  },
  "indexing": "indexed",
  "detail": "imported"
}
demo: synthetic data in namespace 'demo'; evidence ids:
  memory b90cb0bb-e361-5a23-b558-505c3681c50b  superseded The user prefers tabs for indentation.
  memory e32078ae-800e-573b-a0b7-b8f440bfdff9  active     The user prefers four spaces for indentation.
  memory d2efc844-4552-5c4a-842b-f8cbe0062289  active     Ran the demo project's tests from its root: exit 0, 12 passed.
  memory 802e298f-3d11-59b0-b0f4-652381c64504  candidate  Procedure (candidate): run the tests from the project root, where pypr
  memory ae02d7a6-fb2a-562d-ab38-e50ea0b691cb  candidate  Hypothesis (dream): caching query embeddings might cut retrieval p95. 
  tombstone 48a7a815-04b3-5f21-b5f6-6c15446d50be  (deleted record: content-free)
browse it: humanai ui --namespace demo
```
(exit 0)

```
> uv run humanai export 'C:\Users\kswai\AppData\Local\Temp\humanai clean Ã¼\projects\demo-export.json' --namespace demo
export: namespace demo -> C:\Users\kswai\AppData\Local\Temp\humanai clean Ã¼\projects\demo-export.json: 5 memories, 3 events, 2 goals (+1 earlier versions), 1 tombstones; format humanai-export v1
```
(exit 0)

Exported records (id, version, lifecycle, status, first 60 chars):

- `b90cb0bb-e361-5a23-b558-505c3681c50b` v2 superseded user_asserted: The user prefers tabs for indentation.
- `e32078ae-800e-573b-a0b7-b8f440bfdff9` v1 active user_asserted: The user prefers four spaces for indentation.
- `802e298f-3d11-59b0-b0f4-652381c64504` v1 candidate inferred: Procedure (candidate): run the tests from the project root, 
- `d2efc844-4552-5c4a-842b-f8cbe0062289` v1 active tool_verified: Ran the demo project's tests from its root: exit 0, 12 passe
- `ae02d7a6-fb2a-562d-ab38-e50ea0b691cb` v1 candidate hypothetical: Hypothesis (dream): caching query embeddings might cut retri
- tombstone `48a7a815-04b3-5f21-b5f6-6c15446d50be` (content-free)

## 2. Remember, recall, correct, history, delete (namespace `default`)

```
> uv run humanai tool experience_record '{"event": {"content": "Use concise answers for project Orion", "occurred_at": "2026-12-04T09:00:00Z", "source_actor": "user", "scope": "project", "kind_hint": "relationship", "assertion": {"subject": "user", "predicate": "answer_style_orion", "value": "concise"}}, "idempotency_key": "demo-pref-1"}'
{
  "contract_version": 1,
  "event_id": "9181f260-888f-40c4-b99f-8fcc2e61695e",
  "memory_ids": [
    "6762858f-daeb-59f7-899e-aefba3fd0f75"
  ],
  "indexing_status": "indexed",
  "extraction_pending": true,
  "replayed": false
}
```
(exit 0)

```
> uv run humanai tool experience_record '{"event": {"content": "Use concise answers for project Orion", "occurred_at": "2026-12-04T09:00:00Z", "source_actor": "user", "scope": "project", "kind_hint": "relationship", "assertion": {"subject": "user", "predicate": "answer_style_orion", "value": "concise"}}, "idempotency_key": "demo-pref-1"}'
{
  "contract_version": 1,
  "event_id": "9181f260-888f-40c4-b99f-8fcc2e61695e",
  "memory_ids": [
    "6762858f-daeb-59f7-899e-aefba3fd0f75"
  ],
  "indexing_status": "indexed",
  "extraction_pending": true,
  "replayed": true
}
```
(exit 0)

The repeat with the same idempotency key returns the original result (`replayed: true`), no second memory.

```
> uv run humanai tool memory_search '{"query": "how should answers about Orion be written?"}'
1. 6762858f-daeb-59f7-899e-aefba3fd0f75 active score=1.120: Use concise answers for project Orion
```
(exit 0)

```
> uv run humanai tool memory_correct '{"memory_id": "6762858f-daeb-59f7-899e-aefba3fd0f75", "correction": "Use detailed step-by-step answers for project Orion", "evidence": "user correction in chat", "expected_version": 1}'
{
  "contract_version": 1,
  "memory_id": "31310c9c-f8fd-5dd9-b6a7-6b0cdcde2a3a",
  "supersedes": "6762858f-daeb-59f7-899e-aefba3fd0f75",
  "record_version": 1,
  "indexing_status": "indexed"
}
```
(exit 0)

```
> uv run humanai tool memory_correct '{"memory_id": "6762858f-daeb-59f7-899e-aefba3fd0f75", "correction": "stale write", "expected_version": 1}'
{"contract_version": 1, "error": {"code": "version_conflict", "message": "6762858f-daeb-59f7-899e-aefba3fd0f75: current version is 2", "retryable": false, "details": {"current_version": 2}}}
```
(exit 1)

A second correction against the old version is refused with `version_conflict` (optimistic versions).

```
> uv run humanai tool memory_search '{"query": "what did the user prefer earlier for Orion answers, historically?"}'
1. 6762858f-daeb-59f7-899e-aefba3fd0f75 superseded score=1.120: Use concise answers for project Orion
2. 31310c9c-f8fd-5dd9-b6a7-6b0cdcde2a3a active score=1.020: Use detailed step-by-step answers for project Orion
```
(exit 0)

```
> uv run humanai tool memory_get '{"ids": ["6762858f-daeb-59f7-899e-aefba3fd0f75", "31310c9c-f8fd-5dd9-b6a7-6b0cdcde2a3a"]}'
6762858f-daeb-59f7-899e-aefba3fd0f75 v2 superseded revision={'supersedes': [], 'superseded_by': '31310c9c-f8fd-5dd9-b6a7-6b0cdcde2a3a', 'kind': 'correction', 'contradicts': []}: Use concise answers for project Orion
31310c9c-f8fd-5dd9-b6a7-6b0cdcde2a3a v1 active revision={'supersedes': ['6762858f-daeb-59f7-899e-aefba3fd0f75'], 'superseded_by': None, 'kind': 'correction', 'contradicts': []}: Use detailed step-by-step answers for project Orion
```
(exit 0)

```
> POST /v1/memory/delete {"memory_id": "31310c9c-f8fd-5dd9-b6a7-6b0cdcde2a3a"}  (what the UI's delete button calls)
{
 "memory_id": "31310c9c-f8fd-5dd9-b6a7-6b0cdcde2a3a",
 "deleted": true,
 "indexing_status": "purged",
 "detail": "canonical deleted; vector rows purged"
}
```

```
> uv run humanai tool memory_search '{"query": "how should answers about Orion be written?"}'
(no hits)
```
(exit 0)

```
> uv run humanai tool memory_get '{"ids": ["31310c9c-f8fd-5dd9-b6a7-6b0cdcde2a3a"]}'
{
  "contract_version": 1,
  "records": [],
  "not_found": [
    "31310c9c-f8fd-5dd9-b6a7-6b0cdcde2a3a"
  ]
}
```
(exit 0)

Checked: `31310c9c-f8fd-5dd9-b6a7-6b0cdcde2a3a` is in neither the search result nor `memory_get` after the delete (the script asserts the search). Nothing current answers the question any more: the earlier value is superseded history, which ordinary search does not return as a current fact (the history query above does).

## 3. An authorized goal with a real local tool step (orchestrator path, no provider)

```
> uv run humanai tool goal_upsert '{"goal": {"id": "d83d4a09-fe13-4e65-a2a3-96977830e92d", "version": 1, "description": "demo: run the calc tests", "owner": "user", "namespace": "default", "scope": "project", "authorization": "granted", "priority": 0.5, "success_criteria": ["the calc tests pass"], "status": "active", "created_at": "2026-12-04T17:51:09.967042+00:00", "updated_at": "2026-12-04T17:51:09.967042+00:00", "step": {"argv": ["C:\\Users\\kswai\\AppData\\Local\\Temp\\humanai clean \u00c3\u00bc\\src\\.venv\\Scripts\\python.exe", "-m", "pytest", "-q", "-p", "no:cacheprovider"], "cwd": "C:\\Users\\kswai\\AppData\\Local\\Temp\\humanai clean \u00c3\u00bc\\projects\\calc", "roots": ["C:\\Users\\kswai\\AppData\\Local\\Temp\\humanai clean \u00c3\u00bc\\projects"], "allowlist": ["C:\\Users\\kswai\\AppData\\Local\\Temp\\humanai clean \u00c3\u00bc\\src\\.venv\\Scripts\\python.exe"], "expected_output": "tests pass"}}}'
{
  "contract_version": 1,
  "goal_id": "d83d4a09-fe13-4e65-a2a3-96977830e92d",
  "version": 2
}
```
(exit 0)

```
> uv run humanai tool goal_status '{"goal_id": "d83d4a09-fe13-4e65-a2a3-96977830e92d"}'
{
  "contract_version": 1,
  "goal": {
    "contract_version": 2,
    "id": "d83d4a09-fe13-4e65-a2a3-96977830e92d",
    "version": 3,
    "description": "demo: run the calc tests",
    "owner": "user",
    "namespace": "default",
    "scope": "project",
    "source_refs": [],
    "authorization": "granted",
    "authorization_refs": [],
    "priority": 0.5,
    "due_at": null,
    "parent_id": null,
    "child_ids": [],
    "depends_on": [],
    "success_criteria": [
      "the calc tests pass"
    ],
    "status": "succeeded",
    "plan_ids": [],
    "run_ids": [
      "24d5e660-448e-4f2f-8448-e6347d3bba25"
    ],
    "outcome_ids": [
      "24d5e660-448e-4f2f-8448-e6347d3bba25"
    ],
    "step": {
      "argv": [
        "C:\\Users\\kswai\\AppData\\Local\\Temp\\humanai clean Ã¼\\src\\.venv\\Scripts\\python.exe",
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider"
      ],
      "cwd": "C:\\Users\\kswai\\AppData\\Local\\Temp\\humanai clean Ã¼\\projects\\calc",
      "roots": [
        "C:\\Users\\kswai\\AppData\\Local\\Temp\\humanai clean Ã¼\\projects"
      ],
      "allowlist": [
        "C:\\Users\\kswai\\AppData\\Local\\Temp\\humanai clean Ã¼\\src\\.venv\\Scripts\\python.exe"
      ],
      "timeout_seconds": null,
      "idempotent": false,
      "requires": [],
      "expected_output": "tests pass",
      "check": [],
      "produces": []
    },
    "created_at": "2026-12-04T17:51:09.967042Z",
    "updated_at": "2026-12-04T17:51:20.6
```
(exit 0)

```
> GET /v1/tasks?view=all&limit=5   
{
 "tasks": [
  {
   "id": "24d5e660-448e-4f2f-8448-e6347d3bba25",
   "origin": "background",
   "kind": "authorized_task",
   "objective": "goal step: demo: run the calc tests",
   "state": "succeeded",
   "publication": "published",
   "episode_id": "21422510-bd2f-5051-8d99-f985cc9c33b4",
   "summary": "execute_authorized_task: succeeded",
   "attempts": 1,
   "idle_unit": null,
   "created_at": "2026-12-04T17:51:10.484556+00:00",
   "updated_at": "2026-12-04T17:51:11.318398+00:00"
  }
 ]
}
```

```
> GET /v1/tasks/24d5e660-448e-4f2f-8448-e6347d3bba25  (task trace: the acts and their receipts)
[
 {
  "result": {
   "contract_version": 1,
   "id": "9d74e26c-c80f-4c31-b780-1d4999b8d05e",
   "proposal_id": "663bac16-f172-423f-bca8-4da9c49a7837",
   "act": "execute_authorized_task",
   "operation": "ran C:\\Users\\kswai\\AppData\\Local\\Temp\\humanai clean \u00c3\u00bc\\src\\.venv\\Scripts\\python.exe (exited)",
   "status": "succeeded",
   "receipt": {
    "id": "rcpt-aaf89e49-34c8-499d-9a81-0c5381efc174",
    "kind": "tool_run",
    "ref": "C:\\Users\\kswai\\AppData\\Local\\Temp\\humanai clean \u00c3\u00bc\\src\\.venv\\Scripts\\python.exe pid 117132",
    "exit_status": 0,
    "output_hash": "7c8c26c49ae271bc7700d59922103ef9492a0ccd6185e53b7f4d28ab2505c908",
    "recorded_at": "2026-12-04T17:51:11.203551Z"
   },
   "evidence_ids": [
    "rcpt-aaf89e49-34c8-499d-9a81-0c5381efc174"
   ],
   "state_changes": [
    {
     "target": "learning",
     "change": "capability local/python/python-tests: 0.67 from 1 verified (1 ok, 0 failed)",
     "evidence_id": "rcpt-aaf89e49-34c8-499d-9a81-0c5381efc174"
    }
   ],
   "observed_cost": {
    "tokens": 0,
    "seconds": 0.566,
    "usd": 0.0
   },
   "uncertainty": null,
   "detail": null
  },
  "critic": {
   "contract_version": 1,
   "id": "eaf32fac-0532-49d8-bd56-cd94d0db651d",
   "act_result_id": "9d74e26c-c80f-4c31-b780-1d4999b8d05e",
   "passed": true,
   "checked_criteria": [
    {
     "criterion": "execute_authorized_task performed with a receipt",
     "passed": true,
     "evidence_ids": [
      "rcpt-aaf89e49-34c8-499d-9a81-0c5381efc174"
     ]
    },
    {
     "criterion": "exit status 0",
     "passed": true,
     "evidence_ids": [
      "rcpt-aaf89e49-34c8-499d-9a81-0c5381efc174"
     ]
    },
    {
     "criterion": "receipt recorded",
     "passed": true,
     "evidence_ids": [
      "rcpt-aaf89e49-34c8-499d-9a81-0c5381efc174"
     ]
    },
    {
     "criterion": "within budget",
     "passed": true,
     "evidence_ids": [
      "rcpt-aaf89e49-34c8-499d-9a81-0c5381efc174"
     ]
    },
    {
     "criterion": "evidence ids known to this turn",
     "passed": true,
     "evidence_ids": [
      "rcpt-aaf89e49-34c8-499d-9a81-0c5381efc174"
     ]
    }
   ],
   "supporting_evidence_ids": [
    "rcpt-aaf89e49-34c8-499d-9a81-0c5381efc174"
   ],
   "contradicting_evidence_ids": [],
   "failure_category": null,
   "confidence_change": 0.1,
   "recommended_next": "continue"
  }
 }
]
```

```
> uv run humanai status
root: C:\Users\kswai\AppData\Local\Temp\humanai clean Ã¼\home-demo2
state: on  last shutdown: -  last start: {'kind': 'explicit', 'at': 1796406656.9633234, 'neo4j_ready_seconds': 6.76}
login startup: absent
  neo4j      pid 121280  cpu   0.0%  rss   187.0 MB  ports [7697]
  neo4j-jvm  pid 82796   cpu   7.8%  rss   901.5 MB  ports [7697]
  daemon-launcher pid 125064  cpu   0.0%  rss     4.1 MB  ports []
  daemon     pid 75456   cpu   0.0%  rss   395.5 MB  ports [53806]
daemon: pid 75456 on 127.0.0.1:53806, source 25a497aee1e59ad8, up 25.4s, paused False
  cold start: {'kind': 'explicit', 'at': 1796406656.9633234, 'neo4j_ready_seconds': 6.76, 'graph_open_seconds': 1.27, 'embedding_load_seconds': 0.29, 'daemon_ready_seconds': 2.84}
  vector owner: pid 75456 (gen-0001); projection lag 1
  idle: 1.2s since last client request; idle shutdown disabled; holds: ['outbox backlog: 1 outbox events pending']
  in flight: nothing; SSE subscribers 0
  {"status_json": {"pid": 75456, "port": 53806, "source_hash": "25a497aee1e59ad8", "source_hash_on_disk": "25a497aee1e59ad8", "started_at": 1796406657.3153336, "uptime_seconds": 25.4, "cold_start": {"kind": "explicit", "at": 1796406656.9633234, "neo4j_ready_seconds": 6.76, "graph_open_seconds": 1.27, "embedding_load_seconds": 0.29, "daemon_ready_seconds": 2.84}, "paused": false, "vector_owner_pid": 75456, "vector_generation": "gen-0001", "idle_shutdown_minutes": 0.0, "idle_seconds": 1.2, "holds": ["outbox backlog: 1 outbox events pending"], "in_flight": [], "projection_lag": 1, "last_background": {"at": 1796406680.685187, "projection": {"events": 3, "acked": 3, "failed": {}}}, "subscribers": 0, "cpu_percent": 0.0, "rss_mb": 395.5, "packet_cache_hits": 0, "latency": {"query_embedding": {"n": 2, "p50_ms": 3.02, "p95_ms": 3.08}, "dense": {"n": 3, "p50_ms": 18.67, "p95_ms": 63.25}, "lexical": {"n": 3, "p50_ms": 7.38, "p95_ms": 109.02}, "graph": {"n": 3, "p50_ms": 92.15, "p95_ms": 176.18}, "search": {"n": 3, "p50_ms": 114.07, "p95_ms": 287.22}, "context": {"n": 0}}, "self": {"identity_id": "32dc097f-93ed-4c32-9183-3dcd371ecee0", "display_name": "HumanAI", "identity_version": 1, "updated_at": "2026-12-04T17:51:22.693062+00:00", "appraisal": {"uncertainty": 0.0, "novelty": 0.0, "tension": 0.0, "load": 0.0, "valence": 0.2986760962855797}, "drives": {"understanding": 0.0, "competence": 0.0, "connection": 0.0, "autonomy": 0.39814269179164646, "coherence": 0.0995586987618599}, "focus": null, "trace_len": 3, "file": "C:\\Users\\kswai\\Ap
```
(exit 0)
