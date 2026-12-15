/* @vitest-environment jsdom */

import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import PageDiscovery from "./PageDiscovery";

vi.mock("./AlbumCardVertical", () => ({
  default: ({ album }) => <div data-testid="discovery-album">{album.name}</div>,
}));

vi.mock("./discovery/DiscoveryMetricRail", () => ({ default: () => null }));
vi.mock("./discovery/DiscoveryQualityCard", () => ({ default: () => null }));
vi.mock("./discovery/NewToYouTrend", () => ({ default: () => null }));

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-07-16T12:00:00.000Z"));
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

function album(index) {
  return {
    album_key: `Artist - Album ${index}`,
    artist: "Artist",
    id: String(index),
    listen_history: [`2026-06-${String(index).padStart(2, "0")}T12:00:00.000Z`],
    name: `Album ${index}`,
  };
}

describe("PageDiscovery", () => {
  it("shows every in-range album from the full collection, not only the filtered first eight", () => {
    const allAlbums = Array.from({ length: 10 }, (_, index) => album(index + 1));

    render(
      <MemoryRouter initialEntries={["/listener/discovery?range=1y"]}>
        <PageDiscovery
          albums={allAlbums.slice(0, 1)}
          allAlbums={allAlbums}
          onOpenAlbum={vi.fn()}
        />
      </MemoryRouter>
    );

    expect(screen.getByRole("heading", { name: "Listens in this range" })).toBeVisible();
    expect(screen.getAllByTestId("discovery-album")).toHaveLength(10);
    expect(screen.getAllByTestId("discovery-album")[0]).toHaveTextContent("Album 10");
    expect(screen.getByText("Album 1")).toBeVisible();
    expect(screen.queryByRole("button", { name: /View all listens/i })).not.toBeInTheDocument();
  });

  it("offers only bounded ranges and normalizes the obsolete all-time range", () => {
    render(
      <MemoryRouter initialEntries={["/listener/discovery?range=all"]}>
        <PageDiscovery albums={[album(1)]} allAlbums={[album(1)]} />
      </MemoryRouter>
    );

    expect(screen.getByRole("tab", { name: "1Y" })).toHaveAttribute(
      "data-state",
      "active"
    );
    expect(screen.queryByRole("tab", { name: "All" })).not.toBeInTheDocument();
  });

  it("guides an empty owned profile to each supported first-listen path", () => {
    const onAddAlbum = vi.fn();
    const onImport = vi.fn();
    const onConnectListenBrainz = vi.fn();

    render(
      <MemoryRouter>
        <PageDiscovery
          albums={[]}
          allAlbums={[]}
          onAddAlbum={onAddAlbum}
          onImport={onImport}
          onConnectListenBrainz={onConnectListenBrainz}
        />
      </MemoryRouter>
    );

    expect(screen.getByText("Turn album listens into a map of your taste.")).toBeVisible();
    const add = screen.getByRole("button", { name: "Add your first album" });
    const connect = screen.getByRole("button", { name: "Connect Spotify via ListenBrainz" });
    const history = screen.getByRole("region", { name: "Import listening history" });
    const lastfm = within(history).getByRole("button", { name: "Import Last.fm" });
    const spotifyZip = within(history).getByRole("button", { name: "Upload Spotify ZIP" });

    expect(screen.getAllByRole("button").filter((button) => [add, connect, lastfm, spotifyZip].includes(button)))
      .toEqual([add, connect, lastfm, spotifyZip]);
    expect(connect).toBeEnabled();
    [add, connect, lastfm, spotifyZip].forEach((button) => fireEvent.click(button));

    expect(onAddAlbum).toHaveBeenCalledOnce();
    expect(onConnectListenBrainz).toHaveBeenCalledOnce();
    expect(onImport).toHaveBeenNthCalledWith(1, "lastfm");
    expect(onImport).toHaveBeenNthCalledWith(2, "spotify_import");
  });
});
