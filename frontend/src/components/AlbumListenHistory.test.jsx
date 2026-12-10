/* @vitest-environment jsdom */
import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import AlbumSidePanel from "./AlbumSidePanel";
import AlbumListenHistory from "./AlbumListenHistory";
import ListenDetails from "./ListenDetails";

vi.mock("./AlbumUserFeedback", () => ({ default: () => null }));
vi.mock("./AlbumUserTags", () => ({ default: () => null }));
vi.mock("./AlbumMetadataActions", () => ({ default: () => null }));
afterEach(cleanup);

const album = {
  id: 1, name: "Example", artist: "Artist", tracklist: [],
  listens: [
    { id: 11, listened_at: "2020", precision: "year", source: "legacy", origins: ["unknown"] },
    { id: 12, listened_at: "2021-01-02", precision: "date", source: "manual", origins: ["manual"] },
    { id: 13, listened_at: "2022-01-02T12:00:00Z", precision: "timestamp", source: "automatic",
      origins: ["lastfm_import", "spotify_import"] },
  ],
};

it.each([false, true])("shows each listen origin to a profile viewer (owner=%s)", async (isOwner) => {
  const user = userEvent.setup();
  render(<MemoryRouter><AlbumSidePanel album={album} isOwner={isOwner} /></MemoryRouter>);
  await user.click(screen.getByRole("button", { name: /Listen history/ }));
  expect(screen.getByText("Last.fm Import · Spotify Import")).toBeVisible();
  expect(screen.getByText("Manual")).toBeVisible();
  expect(screen.getByText("Unknown", { selector: "p" })).toBeVisible();
  const history = screen.getByText("Last.fm Import · Spotify Import").parentElement.parentElement;
  expect(history.firstElementChild).toHaveTextContent("Last.fm Import · Spotify Import");
  if (isOwner) {
    expect(screen.getAllByRole("button", { name: "Remove" })).toHaveLength(3);
    expect(screen.getAllByRole("button", { name: "Edit" })).toHaveLength(2);
  } else {
    expect(screen.queryByRole("button", { name: "Remove" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add listen" })).not.toBeInTheDocument();
  }
  const metadata = screen.getByRole("heading", { name: "Album metadata" }).parentElement;
  expect(within(metadata).queryByText("Source")).not.toBeInTheDocument();
});

it("retains partial date precision and uses a safe unknown label", () => {
  render(<ListenDetails listen={{ listened_at: "2020-03", precision: "month", origins: ["private-unknown-value"] }} />);
  expect(screen.getByText("2020-03")).toBeInTheDocument();
  expect(screen.getByText("Unknown")).toBeInTheDocument();
  expect(screen.queryByText("private-unknown-value")).not.toBeInTheDocument();
});

it("does not fabricate history rows for an empty library entry", () => {
  const { container } = render(<AlbumListenHistory listenStats={null} listens={[]} />);
  expect(container).toBeEmptyDOMElement();
});
