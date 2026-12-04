# Prepare coherence judgments

Curators and Consolidators read this topic before preparing a coherence judgment. It explains what to verify before publishing and defines the judgment fields.

In a full `memory_quality_check` answer, `finalFullCatalog` is the projection for later certification: affected closure, census certification and `finalizationEligible`. It is not a leaf gate. The leaf's memory gates are readiness for closeout, current coherence and integrity.

Back each judgment with evidence you read for that surface. Resolve every prepared surface before publishing.

Carry a judgment from an earlier record only after checking the current evidence and confirming that both the surface and its evidence are unchanged. Give a fresh judgment when the surface, evidence or disposition changes.

Use `prepare` as the read-only planning step for the `curator_coherence` record. It writes the candidate report for verification. Before publishing, verify the code and memory trees and the candidate-set digest against `prepare`. If either tree or the digest has changed, withhold publication. Once the binding matches, call `publish` directly. The tool has no preview action or `dry_run` field.

When publishing `curator_coherence`, set `semantic_requirement_revision` to the leaf's primary requirement as `<ID>@v<N>`, `delivery_attempt` to the Worker's delivery-attempt identifier from its attempt journal, and `caller.task_document_ref` to `{"repository": "<repo-id>", "path": "<task-slug>/<leaf>.json"}` (task-root-relative JSON document). Each judgment's `evidenceRef` names one existing file with an explicit `code:<path>`, `memory:<path>`, or `task:<path>` prefix (such as `code:src/example.py`). Because `curator_coherence` writes only task and enclosure artifacts (never `memoryRoot`), follow `publish` and `validate` directly with the closing `memory_quality_check` without an extra `knowledge_integrity_check`.

Use the disposition that describes what happened to the artifact:

| Disposition | Meaning |
| --- | --- |
| `reconciled` | Authored content was corrected to agree with approved intent and code, with one history row. A citation pointing elsewhere changes content; a refreshed hash of the same anchor does not. |
| `extended`, `superseded` | Content was added or replaced under an existing requirement or decision, which you cite. |
| `preserved` | A record was reviewed and remains current, unchanged. |
| `no-content-impact` | A file card remains correct and its bytes are unchanged. |
| `no-route-impact` | An overview remains correct and its bytes are unchanged. |
| `contradicted` | Requirement and code cannot both hold. Report the blocker to its owner. |
| `capture-candidate` | Possible knowledge nobody requested. Put it in the report; it never closes a judgment alone. |

## Publish request shape

Copy the six `expected_*` values from the `expected` block of the JSON file at `candidatesPath` returned by `prepare` (`predecessorAuthorityDigest`, `codeCandidateTree`, `memoryCandidateTree`, `taskTopologyFingerprint`, `taskIntent`, `attestationSha256`). Supply `judgments` (and optional `review_assessments`) either inline or via one JSON file named by `judgments_file`, never both. Copy each judgment's `sourceFile`, `onboardingFile`, and `classification` verbatim from the candidates file (`candidates`):

```json
{
  "action": "publish",
  "contract_path": "<enclosure-contract-path>",
  "semantic_requirement_revision": "<ID>@v<N>",
  "delivery_attempt": "<worker-delivery-attempt>",
  "expected_predecessor_digest": "<candidatesPath expected.predecessorAuthorityDigest or empty string>",
  "expected_code_candidate_tree": "<candidatesPath expected.codeCandidateTree>",
  "expected_memory_candidate_tree": "<candidatesPath expected.memoryCandidateTree>",
  "expected_task_topology_fingerprint": "<candidatesPath expected.taskTopologyFingerprint>",
  "expected_task_intent": {"schema": "task-intent/v1", "digest": "<candidatesPath expected.taskIntent.digest>"},
  "expected_attestation_sha256": "<candidatesPath expected.attestationSha256>",
  "caller": {
    "role": "curator",
    "task_document_ref": {"repository": "<repo-id>", "path": "<task-slug>/<leaf>.json"}
  },
  "judgments": [
    {
      "sourceFile": "src/example.py",
      "onboardingFile": "src/example.py.md",
      "classification": "file-sidecar",
      "disposition": "reconciled",
      "rationale": "Updated card and sidecar citations to match the landed implementation.",
      "evidenceRef": "code:src/example.py"
    }
  ]
}
```
