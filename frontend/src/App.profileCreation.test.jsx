/* @vitest-environment jsdom */

import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import App from "./App";
import {
  createUser,
  fetchAlbumState,
  fetchCurrentAccount,
  fetchSpotifyStatus,
  fetchUsers,
  spotifyConnectUrl,
} from "./services/albumApi";

vi.mock("./services/albumApi", () => ({
  createUser: vi.fn(),
  recordLanding: vi.fn().mockResolvedValue(),
  recordSection: vi.fn().mockResolvedValue(),
  disconnectSpotify: vi.fn(),
  fetchAlbumState: vi.fn(),
  fetchSpotifyStatus: vi.fn(),
  fetchCurrentAccount: vi.fn().mockRejectedValue(new Error("No active session")),
  fetchUsers: vi.fn(),
  login: vi.fn(),
  signOut: vi.fn(),
  spotifyConnectUrl: vi.fn(),
  storeGoogleSessionFromFragment: vi.fn(),
  syncSpotifyNow: vi.fn(),
}));

vi.mock("./components/splash/SplashPage", () => ({
  default: ({ onCreateProfile }) => (
    <button
      type="button"
      onClick={() => onCreateProfile({ display_name: "New Listener", slug: "new-listener" })}
    >
      Create test profile
    </button>
  ),
}));

afterEach(() => {
  cleanup();
  localStorage.clear();
});

function CurrentPath() {
  const location = useLocation();
  return <output data-testid="current-path">{location.pathname}{location.search}</output>;
}

describe("profile creation route", () => {
  it("opens the created profile using the slug returned by the API", async () => {
    const user = userEvent.setup();
    createUser.mockResolvedValue({ slug: "returned-slug" });
    fetchUsers.mockResolvedValue([{ slug: "returned-slug", display_name: "New Listener" }]);
    fetchAlbumState.mockResolvedValue({ completed_albums: {} });
    fetchSpotifyStatus.mockResolvedValue({ connected: false, spotify_sync_eligible: false });
    render(
      <MemoryRouter initialEntries={["/"]}>
        <App />
        <CurrentPath />
      </MemoryRouter>
    );

    await user.click(screen.getByRole("button", { name: "Create test profile" }));

    expect(createUser).toHaveBeenCalledWith({
      display_name: "New Listener",
      slug: "new-listener",
    });
    await waitFor(() => {
      expect(screen.getByTestId("current-path")).toHaveTextContent("/returned-slug/discovery");
    });
  });

  it("sends a first-time Google account directly to profile creation", async () => {
    fetchCurrentAccount.mockResolvedValueOnce({ profiles: [] });
    render(
      <MemoryRouter initialEntries={["/auth/callback"]}>
        <App />
        <CurrentPath />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByTestId("current-path")).toHaveTextContent("/?create_profile=1");
    });
  });

  it("routes a returning Google account to its owned profile", async () => {
    fetchCurrentAccount.mockResolvedValueOnce({
      profiles: [{ slug: "returning", display_name: "Returning" }],
    });
    fetchUsers.mockResolvedValue([]);
    render(
      <MemoryRouter initialEntries={["/auth/callback"]}>
        <App />
        <CurrentPath />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByTestId("current-path")).toHaveTextContent("/returning/discovery");
    });
  });

  it("returns an OAuth callback error to the splash page", async () => {
    render(
      <MemoryRouter initialEntries={["/auth/callback?auth_error=cancelled"]}>
        <App />
        <CurrentPath />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByTestId("current-path")).toHaveTextContent("/?auth_error=cancelled");
    });
  });

  it("leaves an old cached profile read-only after the account request rejects", async () => {
    localStorage.setItem("spotify_tracker_owned_profiles", '["former-owner"]');
    fetchUsers.mockResolvedValue([{ slug: "former-owner", display_name: "Former Owner" }]);
    fetchCurrentAccount.mockRejectedValue(new Error("No active session"));
    fetchAlbumState.mockResolvedValue({ completed_albums: {} });
    fetchSpotifyStatus.mockClear();
    render(
      <MemoryRouter initialEntries={["/former-owner/discovery"]}>
        <App />
      </MemoryRouter>
    );

    await screen.findByRole("tab", { name: "Discovery" });
    expect(screen.queryByRole("button", { name: "Connect Spotify" })).not.toBeInTheDocument();
    expect(fetchSpotifyStatus).not.toHaveBeenCalled();
  });

  it("starts Spotify authorization from an empty owned profile", async () => {
    const user = userEvent.setup();
    fetchUsers.mockResolvedValue([{ slug: "owner", display_name: "Owner" }]);
    fetchCurrentAccount.mockResolvedValue({ profiles: [{ slug: "owner", display_name: "Owner" }] });
    fetchAlbumState.mockResolvedValue({ completed_albums: {} });
    fetchSpotifyStatus.mockResolvedValue({ connected: false, spotify_sync_eligible: true });
    spotifyConnectUrl.mockResolvedValue(null);

    render(
      <MemoryRouter initialEntries={["/owner/discovery"]}>
        <App />
      </MemoryRouter>
    );

    await user.click(await screen.findByRole("button", { name: "Connect Spotify" }));
    expect(spotifyConnectUrl).toHaveBeenCalledWith("owner");
  });
});
