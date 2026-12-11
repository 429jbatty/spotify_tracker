/* @vitest-environment jsdom */
import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import AlbumSidePanel from "./AlbumSidePanel";

vi.mock("./AlbumUserFeedback", () => ({ default: () => null }));
vi.mock("./AlbumUserTags", () => ({ default: () => null }));
vi.mock("./AlbumMetadataActions", () => ({ default: () => null }));
afterEach(cleanup);

const album = {
  id: 1, name: "Example", artist: "Artist", tracklist: [],
  listens: [
    { id: 11, listened_at: "2020-06", precision: "month", source: "legacy", origins: ["unknown"] },
    { id: 12, listened_at: "2021-01-02", precision: "date", source: "manual", origins: ["manual"] },
    { id: 13, listened_at: "2022-01-02T12:00:00Z", precision: "timestamp", source: "automatic",
      origins: ["lastfm_import", "spotify_import"] },
    { id: 14, listened_at: "2023-01-02T12:00:00Z", precision: "timestamp", source: "automatic",
      origins: ["listenbrainz_sync"] },
  ],
};

it("shows source history to visitors without owner controls", async () => {
  const user = userEvent.setup();
  render(<MemoryRouter><AlbumSidePanel album={album} isOwner={false} /></MemoryRouter>);
  await user.click(screen.getByRole("button", { name: /Listen history/ }));
  expect(screen.getByText("Last.fm Import · Spotify Import")).toBeVisible();
  expect(screen.getByText("Spotify via ListenBrainz")).toBeVisible();
  expect(screen.getByText("Manual")).toBeVisible();
  expect(screen.getByText("Jun 2020", { exact: true })).toBeVisible();
  expect(screen.getByText("First: Jun 2020")).toBeVisible();
  expect(screen.getByText("Unknown", { selector: "p" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Remove" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Add listen" })).not.toBeInTheDocument();
});
