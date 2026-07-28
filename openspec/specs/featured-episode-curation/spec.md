# featured-episode-curation Specification

## Purpose
TBD - created by archiving change featured-episode-curation. Update Purpose after archive.
## Requirements
### Requirement: featured episodes are one ordered cross-drama collection

The service SHALL persist one global ordered list of distinct episode references identified by `drama_slug` and positive `ep_number`. Every stored reference MUST resolve to an existing episode. The collection MAY contain episodes from multiple dramas. Deleting an episode or its drama SHALL remove affected references without changing the relative order of remaining entries.

#### Scenario: episodes from different dramas retain explicit order
- **GIVEN** ready episodes `a/1`, `a/2`, and `b/3` exist
- **WHEN** the featured episode list is stored as `[b/3, a/1]`
- **THEN** reading the list returns `[b/3, a/1]` in exactly that order
- **AND** `a/2` is not included

#### Scenario: duplicate references are normalized
- **GIVEN** ready episodes `a/1` and `b/1` exist
- **WHEN** the list is replaced with `[a/1, b/1, a/1]`
- **THEN** the stored list is `[a/1, b/1]`

#### Scenario: deleting a selected episode removes its reference
- **GIVEN** the featured episode list is `[a/1, b/2, a/3]`
- **WHEN** episode `b/2` enters deletion or is physically deleted
- **THEN** the featured episode list becomes `[a/1, a/3]`
- **AND** the operations snapshot is marked dirty

### Requirement: featured episode management API atomically replaces the list

The service SHALL provide `PUT /admin/featured-episodes` accepting JSON `{"episodes": [{"drama_slug": str, "ep_number": int}, ...]}` and atomically replacing the complete featured episode list in the supplied order. The endpoint SHALL reject malformed references, non-positive episode numbers, missing episodes, non-ready episodes, and episodes pending deletion without changing the existing list. Saving the identical effective list SHALL be a no-op.

`GET /admin/featured-categories.json` SHALL include the ordered `featured_episodes` summaries and a drama-grouped `episode_picker_dramas` collection containing each selectable ready episode.

#### Scenario: valid replacement succeeds
- **GIVEN** ready episodes `a/1`, `a/2`, and `b/1` exist
- **WHEN** the client PUTs `{"episodes":[{"drama_slug":"a","ep_number":2},{"drama_slug":"b","ep_number":1}]}`
- **THEN** the endpoint returns 200
- **AND** the stored order is `[a/2, b/1]`

#### Scenario: invalid member preserves existing list
- **GIVEN** the featured episode list is `[a/1, b/1]`
- **WHEN** the client attempts to replace it with `[b/1, missing/2]`
- **THEN** the endpoint returns 404
- **AND** the stored list remains `[a/1, b/1]`

#### Scenario: non-ready episode is not selectable
- **GIVEN** episode `a/2` exists with encoding status `failed`
- **WHEN** the picker data is read
- **THEN** `a/2` is absent from `episode_picker_dramas`
- **WHEN** a client nevertheless attempts to save `a/2`
- **THEN** the replacement is rejected without changing the stored list

### Requirement: featured episode picker supports hierarchical cross-drama selection

The operations page SHALL render one “精选” module with an add/manage control. Activating it SHALL open a modal that lists dramas and allows each drama to expand or collapse its episode list. Operators SHALL be able to search dramas, select or deselect individual episodes across different dramas, save the selection, remove one selected episode directly, and reorder selected episodes using the same pointer and keyboard mechanisms as the drama categories. Existing selected order SHALL be preserved and newly selected episodes SHALL append in picker display order.

#### Scenario: operator selects episodes across dramas
- **GIVEN** drama `a` has episodes 1 and 2 and drama `b` has episode 3
- **WHEN** the operator expands both dramas, selects `a/2` and `b/3`, and saves
- **THEN** the 精选 module displays both episode cards
- **AND** each card identifies its drama and episode number

#### Scenario: operator reorders selected episodes
- **GIVEN** 精选 is `[a/2, b/3]`
- **WHEN** the operator drags `b/3` above `a/2` or uses the upward keyboard ordering key
- **THEN** the prospective order updates immediately
- **AND** release or keyboard activation persists `[b/3, a/2]`

#### Scenario: failed save restores previous episode order
- **GIVEN** 精选 is persisted as `[a/2, b/3]`
- **WHEN** reordering to `[b/3, a/2]` fails to save
- **THEN** the displayed order returns to `[a/2, b/3]`
