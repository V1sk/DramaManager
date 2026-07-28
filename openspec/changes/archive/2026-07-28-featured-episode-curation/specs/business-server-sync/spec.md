## ADDED Requirements

### Requirement: featured category wire snapshot includes featured episodes

The `PUT /sync/featured-categories` request body SHALL include an ordered `featured_episodes` array alongside the existing four-key `categories` object:

```json
{
  "categories": {
    "recommend": ["drama-a"],
    "new": [],
    "hot": [],
    "exclusive": []
  },
  "featured_episodes": [
    {"drama_slug": "drama-a", "ep_number": 2},
    {"drama_slug": "drama-b", "ep_number": 1}
  ]
}
```

The business server MUST treat `featured_episodes` as an ordered list without duplicate `(drama_slug, ep_number)` pairs. It MUST validate that each referenced drama and episode already exists, then atomically replace all four drama categories and the featured episode list. A missing reference or malformed entry SHALL reject the complete snapshot without changing any of the five collections. An empty array SHALL clear the featured episode list.

#### Scenario: complete operations snapshot replaces all collections
- **GIVEN** the business server contains all referenced dramas and episodes
- **WHEN** HLS sends four ordered category arrays and ordered featured episodes
- **THEN** the business server atomically stores all five exact collections
- **AND** returns 200

#### Scenario: missing featured episode rejects all changes
- **GIVEN** one featured episode reference is absent from the business server
- **WHEN** HLS sends the operations snapshot
- **THEN** the business server returns 409
- **AND** neither the drama categories nor the featured episode list changes

## MODIFIED Requirements

### Requirement: HLS featured category sync action

The HLS service SHALL provide `POST /admin/featured-categories/sync`, protected by the existing `can_sync` permission. If business sync is disabled it SHALL return 503. Otherwise it SHALL synchronously send the current complete ordered operations snapshot, including four drama categories and the featured episode list, to `PUT /sync/featured-categories`. Business-server non-2xx responses and network errors SHALL return 502 to the operator without changing local category or featured episode data and without clearing the shared dirty state.

#### Scenario: operator publishes current operations snapshot
- **GIVEN** business sync is configured and local categories and featured episodes contain ordered members
- **WHEN** an authorized operator posts `/admin/featured-categories/sync`
- **THEN** HLS sends one `PUT /sync/featured-categories` request using the configured API key
- **AND** the request includes all four categories and `featured_episodes`
- **AND** returns 200 and clears dirty state only after the business server accepts it

#### Scenario: sync permission is required
- **GIVEN** a staff account without `can_sync`
- **WHEN** it posts `/admin/featured-categories/sync`
- **THEN** the response is 403

#### Scenario: disabled sync returns 503
- **GIVEN** `BUSINESS_SYNC_BASE_URL` is unset
- **WHEN** an authorized operator posts `/admin/featured-categories/sync`
- **THEN** the response is 503 and no outbound request occurs
