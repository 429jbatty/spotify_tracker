/* @vitest-environment jsdom */
import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import AlbumSidePanel from "./AlbumSidePanel";
import AlbumMetadata from "./AlbumMetadata";

vi.mock("../services/albumApi", () => ({
  addAlbumListen: vi.fn(), deleteAlbumListen: vi.fn(), updateAlbumListen: vi.fn(),
  refreshAlbumMetadata: vi.fn(), updateAlbum: vi.fn(), deleteAlbum: vi.fn(),
  updateAlbumUserFeedback: vi.fn(), updateAlbumUserTags: vi.fn(),
}));
afterEach(cleanup);

const album = {
  id: 23, name: "Test album", artist: "Test artist", release_year: 1997,
  label: "Test label", entry_source: "manual", genres: ["Rock"], tracklist: [],
  listens: [
    { id: 81, listened_at: "1997", source: "legacy", precision: "year" },
    { id: 82, listened_at: "2026-12-09T12:00:00Z", source: "automatic", precision: "timestamp" },
  ],
};

function renderPanel(isOwner) {
  return render(<MemoryRouter initialEntries={["/owner"]}><Routes>
    <Route path="/:userSlug" element={<AlbumSidePanel album={album} isOwner={isOwner} />} />
  </Routes></MemoryRouter>);
}

it("keeps one listen editor while metadata editing is open", async () => {
  const user = userEvent.setup();
  renderPanel(true);
  await user.click(screen.getByRole("button", { name: /Listen history/ }));
  await user.click(screen.getByRole("button", { name: /Metadata tools/ }));
  // The legacy listen also has an Edit button; choose the metadata tools section.
  const tools = screen.getByRole("button", { name: /Metadata tools/ }).closest("section");
  await user.click(within(tools).getByRole("button", { name: "Edit", exact: true }));
  expect(screen.getAllByRole("button", { name: "Add listen" })).toHaveLength(1);
  const metadataForm = screen.getByRole("button", { name: "Save metadata" }).closest("form");
  expect(within(metadataForm).queryByRole("button", { name: "Add listen" })).not.toBeInTheDocument();
  expect(screen.getByText("First: 1997")).toBeInTheDocument();
  expect(screen.queryByText("2026-12-09T12:00:00Z")).not.toBeInTheDocument();
  expect(screen.getAllByRole("button", { name: "Remove" })).toHaveLength(2);
});

it("keeps public history read-only and preserves its partial dates", async () => {
  const user = userEvent.setup();
  renderPanel(false);
  await user.click(screen.getByRole("button", { name: /Listen history/ }));
  expect(screen.getByText("First: 1997")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Add listen" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /Metadata tools/ })).not.toBeInTheDocument();
});

it("shows metadata without genre or filter buttons and ignores padded release dates", () => {
  render(<AlbumMetadata album={{ ...album, release_date: "1997-01-01" }} />);
  expect(screen.getByText("Release")).toBeInTheDocument();
  expect(screen.getByText("1997")).toBeInTheDocument();
  expect(screen.getByText("Test label")).toBeInTheDocument();
  expect(screen.getByText("Source")).toBeInTheDocument();
  expect(screen.queryByText("Rock")).not.toBeInTheDocument();
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
});
