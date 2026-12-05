# Import testing

Exercise the acquisition entry points on an explicitly migrated disposable
`0005` database. Mock the Last.fm, Spotify user and Spotify catalog boundaries.
The task plan records which application readers and jobs still await integration.
[Listening data model implementation plan](listening-data-model-implementation-plan.md#3-route-the-three-acquisition-paths-through-one-contract)

```sh
python -m unittest tests.test_listening_ingestion tests.test_spotify_oauth_service -v
```

The target tests cover upload security and cleanup, receipt ownership and
dispatch, scrobble paging and interruption, cursor fencing, credential failure
rollback, first-origin replay, and profile isolation. Resolution, review and
album publication are later integration stages. [Import workflow](imports.md)
