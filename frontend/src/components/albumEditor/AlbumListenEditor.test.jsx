/* @vitest-environment jsdom */
import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import AlbumListenEditor from "./AlbumListenEditor";
import { deleteAlbumListen, updateAlbumListen } from "../../services/albumApi";

vi.mock("../../services/albumApi", () => ({
  addAlbumListen: vi.fn(), deleteAlbumListen: vi.fn(), updateAlbumListen: vi.fn(),
}));
afterEach(() => { cleanup(); vi.clearAllMocks(); });

it("edits and removes the selected listen by id when dates repeat", async () => {
  const user = userEvent.setup();
  const album = { id: 23, listens: [
    { id: 81, listened_at: "2020-01-02", source: "legacy", precision: "date", origins: ["unknown"] },
    { id: 82, listened_at: "2020-01-02", source: "manual", precision: "date", origins: ["manual"] },
    { id: 83, listened_at: "2020-01-02", source: "automatic", precision: "date", origins: ["lastfm_import", "spotify_import"] },
  ] };
  deleteAlbumListen.mockResolvedValue(album);
  updateAlbumListen.mockResolvedValue(album);
  render(<MemoryRouter initialEntries={["/owner"]}><Routes><Route path="/:userSlug" element={<AlbumListenEditor album={album} onAlbumUpdated={() => {}} />} /></Routes></MemoryRouter>);
  expect(screen.getByText("Last.fm Import · Spotify Import")).toBeVisible();
  expect(screen.getByText("Manual")).toBeVisible();
  expect(screen.getByText("Unknown")).toBeVisible();
  const removes = screen.getAllByRole("button", { name: "Remove" });
  expect(screen.getAllByRole("button", { name: "Edit" })).toHaveLength(2);
  await user.click(removes[0]);
  expect(deleteAlbumListen).toHaveBeenCalledWith("owner", 23, 83);
  const secondRow = screen.getAllByRole("button", { name: "Remove" })[1].closest("div.flex.items-center");
  await user.click(within(secondRow).getByRole("button", { name: "Edit" }));
  const date = within(secondRow).getByLabelText("Listen date");
  await user.clear(date);
  await user.type(date, "2021-05-06");
  await user.click(within(secondRow).getByRole("button", { name: "Save" }));
  expect(updateAlbumListen).toHaveBeenCalledWith("owner", 23, 82, "2021-05-06");
});
