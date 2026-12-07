import { describe, expect, it } from "vitest";
import normalizeAlbums from "./albumNormalizer";
import { aggregateDiscoveryInsights } from "../components/utils/discoveryInsights";

it("keeps same-name albums and repeated listens distinct by stable id", () => {
  const albums = normalizeAlbums(Object.fromEntries([1, 2].map((id) => [String(id), {
    id, album_key: "Artist - Album", artist: "Artist", name: "Album",
    listens: [{ id: id * 10, listened_at: "2026-06-19", source: "legacy" }, { id: id * 10 + 1, listened_at: "2026-06-19", source: "manual" }],
  }])));
  expect(Object.keys(albums)).toEqual(["1", "2"]);
  expect(albums[1].listen_history).toHaveLength(2);
  const result = aggregateDiscoveryInsights(albums, "7d", { now: new Date(2026, 5, 20) });
  expect(result.buckets.at(-1).catalogAlbums).toBe(2);
  expect(result.summary.totalListens).toBe(4);
});
import { normalizeAlbum } from "./albumNormalizer.jsx";

describe("normalizeAlbum", () => {
  it("keeps legacy tuple credits display-compatible", () => {
    const album = normalizeAlbum({
      release_year: 2026,
      tracklist: [
        {
          title: "Track",
          credits: [["Producer One", "producer", "co"]],
        },
      ],
    });

    expect(album.tracklist[0].credits).toEqual([["Producer One", "producer", "co"]]);
    expect(album.album_credits).toEqual([["Producer One", "producer", "co"]]);
  });

  it("normalizes enriched object credits into display tuples", () => {
    const album = normalizeAlbum({
      release_year: 2026,
      tracklist: [
        {
          title: "Track",
          credits: [
            {
              name: "Producer One",
              role: "producer",
              attributes: ["co", "additional"],
              artist_mbid: "artist-1",
              source_scope: "recording",
              ingestion_version: "musicbrainz_credit_v2",
            },
          ],
        },
      ],
    });

    expect(album.tracklist[0].credits).toEqual([
      ["Producer One", "producer", "co, additional"],
    ]);
    expect(album.album_credits).toEqual([
      ["Producer One", "producer", "co, additional"],
    ]);
  });
});
