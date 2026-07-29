## 1. Effective episode count

- [x] 1.1 Add a database helper that counts all episode rows for a drama except `pending_delete`.
- [x] 1.2 Mark the owning drama dirty only when episode insert, restore, delete intent, or direct deletion changes the effective count.

## 2. Sync contract and documentation

- [x] 2.1 Add `total_episodes` to every non-delete drama sync payload.
- [x] 2.2 Update both business-server synchronization documents with field semantics, persistence, and rollout requirements.

## 3. Verification

- [x] 3.1 Add focused tests for zero/active/pending-delete counts and drama dirty transitions without reupload/final-delete false positives.
- [x] 3.2 Run OpenSpec validation, focused tests, and the complete pytest suite.
