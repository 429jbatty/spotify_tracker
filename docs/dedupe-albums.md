# Album identity and duplicate maintenance

The listening-model cutover retired the album deduplication command. Each
verified MusicBrainz release group has one shared identity. Distinct albums
can have the same artist and title, so profile actions and maintenance select
them by album ID. Identity conflicts in edits and refreshes preserve both
albums and their histories.

The production migration uses a separately reviewed crosswalk for historical
identity reconciliation. [Migration inventory and crosswalk](listening-data-model-implementation-plan.md#old-to-new-crosswalk)
