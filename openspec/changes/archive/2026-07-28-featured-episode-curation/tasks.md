## 1. Data model and domain helpers

- [x] 1.1 Add the `featured_episodes` schema, ordered uniqueness constraints, foreign-key cascade, and initialization behavior.
- [x] 1.2 Implement validation, atomic ordered replacement, ordered references/summaries, and grouped ready-episode picker queries.
- [x] 1.3 Remove selected entries and mark the shared operations snapshot dirty when an episode enters deletion or is physically deleted.

## 2. Management API and operations UI

- [x] 2.1 Add the featured episode replacement endpoint and extend the operations page/JSON context with selected and selectable episode data.
- [x] 2.2 Add the 精选 module with episode cards, direct removal, shared pointer/keyboard sorting, and failure restoration.
- [x] 2.3 Add the searchable drama accordion picker with cross-drama episode selection while preserving existing order and appending new selections.

## 3. Business synchronization

- [x] 3.1 Extend the complete operations snapshot with ordered `featured_episodes` references.
- [x] 3.2 Keep the shared dirty state on sync failure, clear it on success, and return the featured episode snapshot in the sync response/logging.

## 4. Verification

- [x] 4.1 Add database and API tests for ordering, deduplication, atomic validation, ready-only selection, no-op dirty behavior, and deletion cleanup.
- [x] 4.2 Add rendered page tests for the 精选 module, hierarchical picker, removal, drag/keyboard sorting, and failure restoration hooks.
- [x] 4.3 Update sync tests for the new payload and run the focused plus full pytest suites.
