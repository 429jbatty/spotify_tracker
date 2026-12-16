/* @vitest-environment jsdom */
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { createAlbum } from "../services/albumApi";
import AlbumCreateDialog from "./AlbumCreateDialog";

const toast = vi.fn();
vi.mock("@/hooks/use-toast", () => ({ useToast: () => ({ toast }) }));
vi.mock("../services/albumApi", () => ({ createAlbum: vi.fn() }));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

async function submitAlbum(result) {
  createAlbum.mockResolvedValueOnce(result);
  const user = userEvent.setup();
  render(<AlbumCreateDialog />);
  await user.click(screen.getByRole("button", { name: "Add" }));
  await user.click(screen.getByRole("button", { name: "New album" }));
  await user.type(screen.getByLabelText("Artist"), "Artist");
  await user.type(screen.getByLabelText("Album"), "Record");
  await user.click(screen.getByRole("button", { name: "Create album" }));
  expect(createAlbum).toHaveBeenCalledOnce();
  expect(screen.queryByRole("dialog")).toBeNull();
}

it("confirms the save and explains how to retry an unlinked album", async () => {
  await submitAlbum({ id: 1, release_group_mbid: null, listens: [{ source: "manual" }] });
  expect(toast).toHaveBeenCalledWith({
    title: "Album saved.",
    description: expect.stringMatching(/MusicBrainz.*Refresh metadata/),
  });
});

it.each([
  ["a linked album", { id: 1, release_group_mbid: "group", listens: [{ source: "manual" }] }],
  ["a missing response", null],
  ["an invalid response", {}],
])("skips the unlinked album notice for %s", async (_, result) => {
  await submitAlbum(result);
  expect(toast).not.toHaveBeenCalled();
});
