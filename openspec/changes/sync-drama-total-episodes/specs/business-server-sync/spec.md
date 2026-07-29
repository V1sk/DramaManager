## ADDED Requirements

### Requirement: drama sync carries effective total episode count

Every non-delete `POST /sync/dramas` payload SHALL include `total_episodes` as a non-negative integer. Its value SHALL equal the number of episode rows for that drama whose `sync_status` is not `pending_delete`, regardless of encode status or episode sync status. The business server MUST validate and persist this value with the drama row and expose it as the authoritative total episode count rather than deriving it from the subset of episode rows already present on the business server.

#### Scenario: drama with active episodes reports its total
- **GIVEN** drama `ly` has three episode rows with statuses ready, encoding, and failed, and none is pending deletion
- **WHEN** HLS builds `POST /sync/dramas` for `ly`
- **THEN** the payload contains `"total_episodes": 3`

#### Scenario: pending deletion is excluded before physical removal
- **GIVEN** drama `ly` has episode rows 1, 2, and 3
- **AND** episode 3 has `sync_status='pending_delete'`
- **WHEN** HLS builds `POST /sync/dramas` for `ly`
- **THEN** the payload contains `"total_episodes": 2`

#### Scenario: drama without episodes reports zero
- **GIVEN** drama `empty` has no episode rows
- **WHEN** HLS builds `POST /sync/dramas` for `empty`
- **THEN** the payload contains `"total_episodes": 0`

### Requirement: effective episode count changes dirty the drama

The service SHALL mark the owning drama `dirty` and refresh its `updated_at` whenever the effective total episode count changes. Inserting a new episode, restoring an episode from `pending_delete`, moving an active episode to `pending_delete`, or directly deleting an active episode SHALL dirty the drama. Re-uploading an already-active episode and physically removing an already-`pending_delete` episode SHALL NOT dirty an otherwise clean drama because neither operation changes the effective count.

#### Scenario: adding an episode dirties a clean drama
- **GIVEN** drama `ly` is clean with two active episodes
- **WHEN** episode 3 is inserted
- **THEN** drama `ly` becomes dirty
- **AND** its next drama payload reports `total_episodes=3`

#### Scenario: delete intent decrements total before physical deletion
- **GIVEN** drama `ly` is clean with three active episodes
- **WHEN** episode 3 enters `pending_delete`
- **THEN** drama `ly` becomes dirty
- **AND** its next drama payload reports `total_episodes=2`

#### Scenario: final physical cleanup does not redirty the drama
- **GIVEN** episode 3 is already `pending_delete`
- **AND** drama `ly` was synced clean with `total_episodes=2`
- **WHEN** the worker physically removes episode 3 after business deletion succeeds
- **THEN** drama `ly` remains clean
