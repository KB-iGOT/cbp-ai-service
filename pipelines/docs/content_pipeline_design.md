# Content Pipeline: Design

## 1. Problem

CBP keeps its own copy of iGOT course data, and today it is kept in sync by hand.

**New and updated courses.** CBP recommends courses by searching the course metadata table
(`course_metadata_weightage_v2`), which holds each course's metadata with three embeddings
(description, keywords, combined). That table is loaded by a **batch script** from a CSV export:

* someone has to export the CSV and run the script by hand,
* every run processes the **whole** export, even when only a few courses changed,
* new and updated courses stay **invisible to recommendations until the next manual load**
  (days or weeks).

**Retired courses.** When a course is retired on iGOT, CBP keeps showing it:

* it can still be **recommended** (its row is still in the course metadata table),
* it stays in **recommended courses**, **suggested courses** and saved **CBP plans**,
* it stays in plan snapshots sent for **approval**, including approved ones.

Courses are stored as JSON arrays inside those tables, so no ordinary index can find them. Today
they are removed by hand with a script run against a CSV of retired course IDs, days or weeks after
the retirement.

The platform already publishes an event whenever a course is published, updated or retired.

---

## 2. Solution: one content pipeline

A single Kafka worker, `content_pipeline`, reads every course event from one topic and keeps CBP in
sync within seconds:

| `operationType` | What the pipeline does |
|---|---|
| `PUBLISHED` / `UPDATED` | Re-reads the course from KB, creates three Gemini embeddings and replaces its row in `course_metadata_weightage_v2` |
| `RETIRED` | Deletes the course's row, then removes it from every recommendation, suggestion, plan and approval snapshot |

### Event format

`status` and `versionKey` are at the root of the event. `transactionData` is not read.

```json
{
  "identifier": "do_114725744548659200113",
  "operationType": "PUBLISHED",
  "objectType": "Collection",
  "primaryCategory": "Course",
  "courseCategory": "Course",
  "contentType": "Course",
  "status": "Live",
  "versionKey": "1797576911270",
  "transactionData": { "properties": { "...": "..." } }
}
```

| `operationType` | Expected root `status` |
|---|---|
| `PUBLISHED` | `Live` |
| `UPDATED` | `Live` |
| `RETIRED` | `Retired` |

### Workflow

```mermaid
flowchart TD
    KB["iGOT platform"] -- "PUBLISHED / UPDATED / RETIRED" --> K[("Kafka content topic")]
    K --> W["Worker: poll · validate · latest event per course · retry · commit"]
    W --> V{"Valid event?"}
    V -- no --> DLQV[("Dead-letter topic<br/>InvalidEventError, not retried")]
    V -- "PUBLISHED / UPDATED" --> S["Read course metadata<br/>from KB content read API"]
    V -- RETIRED --> R1["Delete course row"]

    S --> F{"Found, a Course,<br/>Live or Retired?"}
    F -- no --> DLQN[("Dead-letter topic<br/>NonRetryableError, not retried")]
    F -- "Retired in KB" --> DEL["Delete row if present"]
    F -- Live --> VK{"KB older than event?"}
    VK -- yes --> RT["Retry later<br/>(KB read cache lagging)"]
    VK -- no --> SAME{"Same versionKey<br/>already stored?"}
    SAME -- yes --> UN["Unchanged: no Gemini call"]
    SAME -- no --> EMB["3 Gemini embeddings → replace row"]

    R1 --> R2["Remove from recommended · suggested ·<br/>cbp_plans · approval items<br/>(batches of 500)"]

    RT -. "after 4 attempts" .-> DLQ[("Dead-letter topic<br/>replay later")]
    R2 -. "DB error after 4 attempts" .-> DLQ
```

### Event validation

Every message is checked before KB or the database is touched. A message that fails a check is
**not ignored**: it goes straight to the dead-letter topic, without retries, marked
`InvalidEventError` with the reason, so the team can see it, fix the sender and re-publish.

| Check | Rejected example |
|---|---|
| Message is not empty and is valid JSON | empty message, `not json` |
| Message is a JSON object | `"PUBLISHED"`, `[...]` |
| `operationType` is `PUBLISHED`, `UPDATED` or `RETIRED` (any case) | `DELETED`, missing |
| `identifier` is a course ID (`do_…`), not a draft image node | missing, `123`, `abc-1`, `do_1.img` |
| `primaryCategory`, `courseCategory` and `contentType` are all `Course` | `Resource`, `Program`, missing |
| Root `status` matches the operation (table above) | `PUBLISHED` with `Draft`, `RETIRED` with `Live`, missing |

`versionKey` is optional; when present it is used to spot a stale KB read.

### Several events for one course

The worker processes messages in batches. If one batch holds several events for the same course,
**only the latest one runs**: the latest event describes the course's current state. A `PUBLISHED`
followed by `RETIRED` in the same batch only runs the retirement; a `RETIRED` followed by a
re-`PUBLISHED` only runs the indexing, which re-reads the course from KB.

---

## 3. PUBLISHED / UPDATED: indexing a course

| Step | Action |
|---|---|
| 1 | Read the course from the **KB content read API** (only the fields needed). The event is only a trigger; KB is the source of truth. |
| 2 | If KB has no such course, it isn't a Course, or its status is neither Live nor Retired, send the event to the dead-letter topic. If it is Retired, delete its row. |
| 3 | If KB still returns an older `versionKey` than the event, retry later. If the same `versionKey` is already stored, stop: no Gemini cost. |
| 4 | Build three texts and create three embeddings with **Gemini**: description, keywords, combined (name, instructions, source, difficulty, level, competencies). |
| 5 | Replace the course's row in `course_metadata_weightage_v2` in one transaction. |

```mermaid
sequenceDiagram
    autonumber
    participant KB as iGOT platform
    participant K as Kafka
    participant W as Worker
    participant S as KB content read API
    participant G as Gemini
    participant DB as Postgres

    KB->>K: {"identifier":"do_12345","operationType":"PUBLISHED","status":"Live",...}
    W->>K: poll batch
    W->>W: validate (invalid → dead-letter topic) · latest event per course
    W->>S: GET /api/content/v4/read/do_12345?fields=…
    S-->>W: course metadata (status, versionKey, ...), or 404 → dead-letter topic
    W->>DB: stored versionKey for do_12345?
    alt versionKey unchanged
        W-->>W: unchanged (no Gemini call)
    else new or changed
        W->>G: embed description · keywords · combined (in parallel)
        G-->>W: 3 vectors
        W->>DB: BEGIN · lock identifier · DELETE old row · INSERT new row · COMMIT
    end
    W->>K: commit offsets
```

### What is stored per course

| Column | Source |
|---|---|
| Course metadata: `identifier`, `name`, `description`, `instructions`, `keywords`, `organisation`, `language`, `duration`, `difficulty_level`, `course_level`, `competencies_v6`, `course_type` | KB content read API (empty values stored as NULL) |
| `version_key` | KB `versionKey`, used to avoid re-embedding unchanged courses |
| `description_embedding`, `keywords_embedding`, `combined_embedding` | Gemini (`gemini-embedding-2`, 1536 dimensions) |

Example of the combined embedding text:

```
title: Effective Noting & Drafting | text: Name: Effective Noting & Drafting | Instructions: ... |
Source: ISTM | Difficulty Level: Beginner | Course Level: Tactical |
Competencies: [1] Type: Functional -> Theme: Noting and Drafting -> Sub-Theme: ...
```

---

## 4. RETIRED: removing a course everywhere

| Step | Table | Action |
|---|---|---|
| 1 | `course_metadata_weightage_v2` | Delete the course row, so it can't be recommended again |
| 2 | `recommended_courses` | Remove the course from `filtered_courses` |
| 3 | `suggested_courses` | Remove the course ID from `course_identifiers` |
| 4 | `cbp_plans` | Remove the course from `selected_courses` |
| 5 | `approval_request_items` | Remove the course from every plan snapshot, all statuses |

Only the retired course is removed; every other course in the row stays, in the same order. KB is
not called and no embeddings are created. If the course is in none of these tables, the outcome is
`skipped`.

### How a course is stored today (example)

The same course `do_12345` is **copied in full** into four tables. Values are illustrative; the
field names are the real ones.

**`recommended_courses.filtered_courses`**: one JSON array per role mapping, each course copied with
its details.

```json
[
  {
    "identifier": "do_12345",
    "course": "Effective Noting & Drafting",
    "relevancy": 86,
    "rationale": "Builds the drafting skills needed for file work in this role.",
    "course_level": "Beginner",
    "duration": "3600",
    "organisation": "ISTM"
  },
  { "identifier": "do_67890", "course": "...", "relevancy": 74, "...": "..." }
]
```

**`suggested_courses.course_identifiers`**: a plain list of IDs.

```json
["do_12345", "do_55555"]
```

**`cbp_plans.selected_courses`**: the user's chosen courses, copied again from the recommendation
(plus iGOT-searched and self-added courses).

```json
[
  { "identifier": "do_12345", "course": "Effective Noting & Drafting", "relevancy": 86, "...": "..." },
  { "identifier": "3f2b9c1e-...", "name": "Self-added workshop", "relevancy": 70, "...": "..." }
]
```

**`approval_request_items.cbp_plan_data`**: a snapshot of the whole plan at submission, nested one
level deeper.

```json
[
  {
    "id": "9a1c...",
    "role_mapping_id": "41d7...",
    "selected_courses": [
      { "identifier": "do_12345", "course": "Effective Noting & Drafting", "relevancy": 86, "...": "..." }
    ]
  }
]
```

### How it protects the database

* **One retirement clean-up at a time per pod.** A burst of retirements doesn't become many
  parallel table scans.
* **One scan per table, returning only row IDs**, using a JSONB containment query (`@>`) that a GIN
  index can answer.
* **Batches of 500 rows**, each in its own short transaction that locks only those rows, with a
  0.1s pause between batches. A course used in 60,000 rows becomes 120 small transactions, never
  one large lock. Rows are locked in ID order, so two pods never deadlock.
* **Fails fast.** If a user is editing the same plan, the batch gives up after 5s and is retried
  later instead of blocking the app. Scans are capped at 120s.
* **Safe to repeat.** Every step removes only what is still there, so retries and replays are
  harmless.

**GIN indexes.** Without them, each retirement scans the four tables in full, and the cost grows
with the tables. With them, each scan is an index lookup:

```sql
CREATE INDEX CONCURRENTLY ON recommended_courses    USING gin (filtered_courses jsonb_path_ops);
CREATE INDEX CONCURRENTLY ON suggested_courses      USING gin (course_identifiers jsonb_path_ops);
CREATE INDEX CONCURRENTLY ON cbp_plans              USING gin (selected_courses jsonb_path_ops);
CREATE INDEX CONCURRENTLY ON approval_request_items USING gin ((cbp_plan_data::jsonb) jsonb_path_ops);
```

---

## 5. Key design decisions

**One pipeline, one topic.** Publish, update and retire events for a course arrive on the same topic
and are handled by the same worker. Because Kafka keeps events with the same key in order, events
for one course are processed in the order they happened, so a retirement can't overtake the
publish before it. This needs the producer to key events by `identifier`.

**Event is a trigger, KB is the truth.** For `PUBLISHED` / `UPDATED` the pipeline always re-reads
the course from the KB content read API, so duplicate, missed or out-of-order events can't store
wrong data.

**Content read API, not search.** The read API is served from the content store, so a course is
readable as soon as it is published; search is fed by a separate index that can lag by seconds to
minutes. Only the fields the pipeline needs are requested (`?fields=…`), about 17 instead of ~90.

**Nothing is silently dropped.** Every message is either processed or sent to the dead-letter topic
with the reason, so a wrong or unexpected event is always visible. See
[Event validation](#event-validation).

**Latest event per course wins.** Within a batch, earlier events for the same course are dropped
(`superseded`) because the latest one already reflects the course's state.

**No wasted Gemini calls.** If the stored `versionKey` matches KB, the row is already up to date
(`unchanged`) and Gemini is not called. Retirements never call Gemini.

**Read cache lag is handled.** If KB still returns an older `versionKey` than the event, the event is
retried after 5s, 10s and 20s, then sent to the dead-letter topic for replay.

**Publish and retire out of order.** If an `UPDATED` event arrives but KB already says the course is
Retired, its row is deleted instead of indexed (or left absent if it was never indexed).

**No duplicate rows.** The table has no unique key on `identifier`, so every write and delete takes a
per-course lock (`pg_advisory_xact_lock`) and replaces the row in one transaction.

**Schema kept up to date automatically.** At startup the pipeline creates the course table and
indexes if missing, and adds any missing metadata columns and indexes to an existing table.

---

## 6. Failure handling

No message is dropped: each one is either processed or ends up in the dead-letter topic
`cbp-ai.content_pipeline.dlq`.

| Situation | Retried? | What happens |
|---|---|---|
| Invalid message (see validation above) | No | Dead-letter topic immediately (`InvalidEventError`) |
| `PUBLISHED` / `UPDATED`: course not found in KB (404) | No | Dead-letter topic immediately (`NonRetryableError`) |
| `PUBLISHED` / `UPDATED`: KB content is not a Course, or not Live / Retired | No | Dead-letter topic immediately (`NonRetryableError`) |
| `PUBLISHED` / `UPDATED`: KB returns an older `versionKey` than the event | Yes: 5s, 10s, 20s | Then dead-letter topic |
| `RETIRED`: course not in any table | — | Done, nothing to change (`skipped`) |
| KB API 5xx / timeout, Gemini error or quota, DB busy (row locked, scan timeout), connection lost | Yes: 5s, 10s, 20s | Then dead-letter topic |
| KB token rejected (401/403) | — | Worker stops **without** committing; Kubernetes restarts it and nothing is lost |
| Worker crash | — | Offsets not committed, so the batch is re-read; every step is idempotent |

Messages in the dead-letter topic are replayed with the `replay_dlq` job after the cause is fixed.
Invalid messages are not replayed as they are: they would fail again. Fix the sender and re-publish
a corrected event instead.

---

## 7. Performance, cost and scaling

| | Batch scripts (CSV) | Pipeline |
|---|---|---|
| Courses processed per run | The whole CSV export / list of retired IDs | Only the course in the event |
| Gemini calls | 3 per course in the export | 3 per new or changed course; none when `versionKey` is unchanged; none for retirements |
| Delay before a change is visible | Until the next manual run | Seconds |
| Database writes | Large batches | One row per index event; batches of 500 rows per retirement |

* Throughput is set by `PIPELINE_CONCURRENCY` (events in parallel, default 10) and
  `EMBEDDING_CONCURRENCY` (Gemini calls in parallel, default 20), within the Gemini quota.
* Retirement clean-ups run one at a time per pod, so a batch with many retirements takes longer.
  If retirements often arrive in bursts, lower `KAFKA_MAX_POLL_RECORDS` (e.g. to 10–20).
* The pipeline runs in every cbp-ai-service replica (`RUN_PIPELINES=true`), so the number of
  consumers follows the API's replica count; replicas beyond the topic's partition count are idle
  consumers. Each one can run one retirement clean-up at a time, which adds database load.
* **Bulk retirements** (thousands of courses at once) are slower than the manual script, which
  scans once for all of them. Use the script for backlogs.

---

## 8. Long-term: normalize course references (proposed)

Removing a retired course means scanning four tables and rewriting JSON arrays, because each course
is **copied** into them. The long-term fix is to store **one row per course reference**, holding
only the course ID and the data that belongs to that reference (relevancy, rationale, order), and
to give the course metadata table a **status** column.

Retiring a course then becomes **one UPDATE of one row**. Every read hides retired courses
automatically. Nothing is deleted from any other table.

```mermaid
erDiagram
    role_mappings ||--o{ role_mapping_courses : has
    course_metadata ||--o{ role_mapping_courses : "referenced by"
    approval_request_items ||--o{ approval_item_courses : has
    course_metadata ||--o{ approval_item_courses : "referenced by"

    course_metadata {
        text identifier PK "do_..."
        text status "Live | Retired"
        timestamptz retired_at
        text name
        vector embeddings
    }
    role_mapping_courses {
        uuid id PK
        uuid role_mapping_id FK
        text course_identifier "indexed"
        text list_type "recommended | suggested | selected"
        int relevancy
        text rationale
        int position
    }
    approval_item_courses {
        uuid id PK
        uuid approval_request_item_id FK
        text course_identifier "indexed"
        int relevancy
        text rationale
        int position
    }
```

`role_mapping_courses` replaces the JSON arrays in `recommended_courses.filtered_courses`,
`suggested_courses.course_identifiers` and `cbp_plans.selected_courses`, with `list_type` saying
which list a row belongs to. `approval_item_courses` replaces the courses inside
`approval_request_items.cbp_plan_data`.

Reads join the metadata table and hide retired courses:

```sql
SELECT c.course_identifier, c.relevancy, c.rationale, m.name, m.duration
  FROM role_mapping_courses c
  LEFT JOIN course_metadata m ON m.identifier = c.course_identifier
 WHERE c.role_mapping_id = $1
   AND c.list_type = 'selected'
   AND m.status IS DISTINCT FROM 'Retired'      -- hides retired courses only
 ORDER BY c.position;
```

| | Today: pipeline clean-up | Proposed: normalize + status |
|---|---|---|
| Retirement cost | Scan 4 tables + batched updates per course | 1 UPDATE of 1 row |
| Database load | Low with GIN indexes, grows with table size without them | Negligible |
| Data | Course deleted from plans and approvals | Kept and hidden; audit preserved |
| Course re-published | Not restored in plans | Reappears automatically |
| App code changes | None | Large: plans, recommendations, suggestions, approvals, reports, dashboard (about 100 code references) |
| Data migration | None | Yes: copy JSON arrays into the new tables, keep both in sync, then switch over |
| Time to deliver | Ready now | Multi-sprint |

**Recommendation:** ship the pipeline clean-up now with the GIN indexes; plan the normalized model
as the long-term design. Once it is in place, `RETIRED` handling reduces to the single status
update, and `PUBLISHED` / `UPDATED` set `status = 'Live'` instead of rows being deleted.

---

## 9. Points to confirm before go-live

| Point | Why it matters |
|---|---|
| **Event format and topic** | Only the format above is accepted; anything else is dead-lettered. Confirm the topic name and format with the platform team. |
| **What the topic carries** | Every non-course event (Resources, Programs, …) and every `UPDATED` for a course that isn't Live (Draft or Review edits) is dead-lettered as invalid. If the topic carries those, the DLQ will fill with them: confirm the topic carries only Live/Retired course events, or decide how to treat the others. |
| **Partition key** | Events must be keyed by `identifier`, so events for one course stay in order. |
| **Course metadata table** | The pipeline writes `course_metadata_weightage_v2`, the same table the recommendation search reads, so changes take effect immediately. |
| **Curated CSV data is replaced on update** | The table was loaded from a curated CSV (`m_*` columns, provider in `source`). When a course is re-indexed, the whole row is rebuilt from **KB metadata**: a value KB doesn't have becomes NULL, and `source` is left empty. Confirm KB carries the same metadata as the CSV. |
| **First event per existing course re-embeds it** | CSV-loaded rows have no `versionKey`, so the first `PUBLISHED` / `UPDATED` event for each of them re-embeds the course (3 Gemini calls) and replaces the CSV data. |
| **Approved plans** | Retirement removes the course from approved plan snapshots too (as required). Confirm the business accepts this; the normalized model would keep them and hide the course. |
| **Full reload** | Not done by the pipeline; it only reacts to events. The CSV load stays the way to rebuild the table, e.g. when the embedding model changes. |

---

## 10. Rollout

1. Confirm the event format, topic and partition key with the platform team.
2. Create the GIN indexes on the four JSON columns.
3. Check on staging that the KB content read API returns the same course metadata as the curated
   CSV for a sample of courses.
4. Deploy cbp-ai-service with `RUN_PIPELINES=true`: the pipeline runs inside the API container
   (`start_combined.sh`), one consumer per API replica. No initial load is needed:
   `course_metadata_weightage_v2` is already populated.
5. Monitor logs (`inserted` / `updated` / `unchanged` / `deleted` / `skipped` / `dead_lettered`),
   consumer lag and the dead-letter topic for the first week. Early dead-letters usually mean a
   format mismatch with the sender, or the topic carrying events the pipeline doesn't accept.
