/* @vitest-environment jsdom */
import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import App from "./App";
import { fetchAlbumState, fetchCurrentAccount, fetchUsers } from "./services/albumApi";
vi.mock("./services/albumApi", () => ({
  fetchUsers: vi.fn(), fetchAlbumState: vi.fn(), fetchCurrentAccount: vi.fn(),
  fetchSpotifyStatus: vi.fn(), createUser: vi.fn(), disconnectSpotify: vi.fn(),
  signOut: vi.fn(), spotifyConnectUrl: vi.fn(), storeGoogleSessionFromFragment: vi.fn(), syncSpotifyNow: vi.fn(),
}));
vi.mock("./components/AlbumTable", () => ({ default: ({ albums, onOpenAlbum }) =>
  Object.values(albums).map((album) => <button key={album.id} onClick={() => onOpenAlbum(album)}>Open {album.id}</button>),
}));
vi.mock("./components/AlbumPanelSheet", () => ({ default: ({ album, onOpenChange }) => album ? <><output data-testid="selected-album">{album.id}</output><button onClick={() => onOpenChange(false)}>Close album</button></> : null }));
vi.mock("./components/ImportHistoryDialog", () => ({ default: () => null }));
vi.mock("./components/discovery/DiscoveryMetricRail", () => ({ default: () => null }));
vi.mock("./components/discovery/DiscoveryQualityCard", () => ({ default: () => null }));
vi.mock("./components/discovery/NewToYouTrend", () => ({ default: () => null }));
function Path() {
  const { pathname, search } = useLocation();
  return <output data-testid="path">{pathname}{search}</output>;
}
afterEach(() => { cleanup(); vi.clearAllMocks(); });
it("navigates independently to same-name albums by their ids", async () => {
  fetchUsers.mockResolvedValue([{ slug: "owner", display_name: "Owner" }]);
  fetchCurrentAccount.mockRejectedValue(new Error("No session"));
  fetchAlbumState.mockResolvedValue({ completed_albums: Object.fromEntries([11, 12].map((id) => [id, {
    id, album_key: "Same - Album", artist: "Same", name: "Album", listens: [],
  }])) });
  const user = userEvent.setup();
  render(<MemoryRouter initialEntries={["/owner/library"]}><App /><Path /></MemoryRouter>);
  await user.click(await screen.findByRole("button", { name: "Open 11" }));
  await waitFor(() => expect(screen.getByTestId("path")).toHaveTextContent("/owner/albums/11"));
  expect(screen.getByTestId("selected-album")).toHaveTextContent("11");
  await user.click(screen.getByRole("button", { name: "Open 12" }));
  await waitFor(() => expect(screen.getByTestId("path")).toHaveTextContent("/owner/albums/12"));
  expect(screen.getByTestId("selected-album")).toHaveTextContent("12");
});

it("opens and closes a Discovery album without leaving its page or range", async () => {
  fetchUsers.mockResolvedValue([{ slug: "owner", display_name: "Owner" }]);
  fetchCurrentAccount.mockRejectedValue(new Error("No session"));
  fetchAlbumState.mockResolvedValue({ completed_albums: {
    11: { id: 11, artist: "Artist", name: "Discovery Album",
      listens: [{ id: 1, listened_at: new Date().toISOString() }] },
  } });
  const user = userEvent.setup();
  const path = "/owner/discovery?range=30d";
  render(<MemoryRouter initialEntries={[path]}><App /><Path /></MemoryRouter>);

  await user.click(await screen.findByRole("button", { name: /Discovery Album/ }));
  expect(screen.getByTestId("selected-album")).toHaveTextContent("11");
  expect(screen.getByTestId("path").textContent).toBe(path);
  expect(screen.getByRole("heading", { name: "Discovery", exact: true })).toBeVisible();
  expect(screen.getByRole("tab", { name: "30D" })).toHaveAttribute("data-state", "active");

  await user.click(screen.getByRole("button", { name: "Close album" }));
  expect(screen.queryByTestId("selected-album")).not.toBeInTheDocument();
  expect(screen.getByTestId("path").textContent).toBe(path);
  expect(screen.getByRole("heading", { name: "Discovery", exact: true })).toBeVisible();
  expect(screen.getByRole("tab", { name: "30D" })).toHaveAttribute("data-state", "active");
});
