import { expect, it } from "vitest";
import { filterAlbums } from "./albumFilters";

it("does not search album attribution or listen origins", () => {
  const album = { id: 1, name: "Example", artist: "Artist", source: "musicbrainz", entry_source: "spotify_sync",
    listens: [{ origins: ["spotify_import"] }] };
  expect(filterAlbums([album], "spotify")).toEqual([]);
  expect(filterAlbums([album], "musicbrainz")).toEqual([]);
  expect(filterAlbums([album], "Example")).toHaveLength(1);
});
