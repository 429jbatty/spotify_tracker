/* @vitest-environment jsdom */
import "@testing-library/jest-dom/vitest";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import UniversalHeader from "./universalHeader";
import useListeningConnections from "@/hooks/useListeningConnections";
import * as api from "@/services/albumApi";

const { toast } = vi.hoisted(() => ({ toast: vi.fn() }));
vi.mock("../services/albumApi", () => ({
  fetchSpotifyStatus: vi.fn(), fetchListenBrainzStatus: vi.fn(),
  connectListenBrainz: vi.fn(), disconnectListenBrainz: vi.fn(),
  syncListenBrainzNow: vi.fn(),
  disconnectSpotify: vi.fn(), spotifyConnectUrl: vi.fn(), syncSpotifyNow: vi.fn(),
}));
vi.mock("./AlbumCreateDialog", () => ({ default: () => null }));
vi.mock("@/hooks/use-toast", () => ({ useToast: () => ({ toast }) }));
afterEach(cleanup);
beforeEach(() => {
  vi.resetAllMocks();
  api.fetchSpotifyStatus.mockResolvedValue({ connected: false, spotify_sync_eligible: false });
  api.fetchListenBrainzStatus.mockResolvedValue({ connected: false });
  api.disconnectListenBrainz.mockResolvedValue(null);
});
function Header({ isOwner = true, onDataChanged = vi.fn() }) {
  const connections = useListeningConnections({ userSlug: "listener", ownerKey: "owner", isOwner, onDataChanged });
  const [setupOpen, setSetupOpen] = useState(false);
  return <UniversalHeader
    view="discovery"
    albums={[]}
    selectedUser={{ slug: "listener" }}
    isOwner={isOwner}
    connections={connections}
    listenBrainzSetupOpen={setupOpen}
    onListenBrainzSetupOpenChange={setSetupOpen}
  />;
}
const showHeader = (props = {}) => render(<MemoryRouter><Header {...props} /></MemoryRouter>);
async function openTools(user) { await user.click(screen.getByRole("button", { name: "Open profile tools" })); }

describe("profile connection tools", () => {
  it("uses the current Spotify sync response and refreshes profile state", async () => {
    api.fetchSpotifyStatus.mockResolvedValue({ connected: true, spotify_sync_eligible: true });
    api.syncSpotifyNow.mockResolvedValue({ accepted_plays: 4, pending_batch_count: 1 });
    const onDataChanged = vi.fn().mockResolvedValue({});
    const user = userEvent.setup(); showHeader({ onDataChanged });
    await openTools(user);
    await user.click(await screen.findByText("Sync Spotify"));
    await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Spotify sync finished", description: expect.stringContaining("4 new plays") })));
    expect(onDataChanged).toHaveBeenCalledOnce();
    expect(api.syncSpotifyNow).toHaveBeenCalledWith("listener");
  });
  it("keeps disconnect available for ineligible Spotify connections", async () => {
    api.fetchSpotifyStatus.mockResolvedValue({ connected: true, spotify_sync_eligible: false });
    const user = userEvent.setup(); showHeader(); await openTools(user);
    expect(await screen.findByText("Sync Spotify")).toHaveAttribute("data-disabled");
    expect(screen.getByText("Disconnect Spotify")).not.toHaveAttribute("data-disabled");
  });
  it("disables direct Spotify setup without disabling ListenBrainz", async () => {
    const user = userEvent.setup(); showHeader(); await openTools(user);
    expect(await screen.findByText("Connect Spotify")).toHaveAttribute("data-disabled");
    expect(await screen.findByText("Connect Spotify via ListenBrainz")).not.toHaveAttribute("data-disabled");
    expect(screen.getByText("Import history")).toBeVisible();
  });
  it("connects and disconnects through the guided dialog without exposing the token", async () => {
    api.connectListenBrainz.mockResolvedValue({ connected: true, username: "verified" });
    const user = userEvent.setup(); showHeader(); await openTools(user);
    await user.click(await screen.findByText("Connect Spotify via ListenBrainz"));
    expect(screen.getByText("Record listening history")).toBeVisible();
    const input = screen.getByLabelText("ListenBrainz user token");
    expect(input).toHaveAttribute("type", "password");
    await user.type(input, "secret-proof");
    await user.click(screen.getByRole("button", { name: "Verify and connect" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(api.connectListenBrainz).toHaveBeenCalledWith("listener", "secret-proof");
    expect(localStorage.length).toBe(0);
    await openTools(user);
    expect(await screen.findByText("ListenBrainz · verified")).toBeVisible();
    expect(screen.getByText("Waiting for the first Spotify play from ListenBrainz.")).toBeVisible();
    expect(screen.getByRole("menuitem", { name: "Sync ListenBrainz now" })).not.toHaveAttribute("data-disabled");
    await user.click(screen.getByText("Disconnect ListenBrainz"));
    await openTools(user);
    expect(await screen.findByText("Connect Spotify via ListenBrainz")).toBeVisible();
    await user.click(screen.getByText("Connect Spotify via ListenBrainz"));
    expect(screen.getByLabelText("ListenBrainz user token")).toHaveValue("");
  });
  it("shows the first received play after one manual ListenBrainz sync", async () => {
    const checkedAt = "2026-12-17T15:00:00Z";
    const playedAt = "2026-12-17T15:03:00Z";
    api.fetchListenBrainzStatus.mockResolvedValueOnce({ connected: true, username: "verified", last_success_at: checkedAt })
      .mockResolvedValue({ connected: true, username: "verified", newest_accepted_at: playedAt });
    let finishSync;
    api.syncListenBrainzNow.mockReturnValue(new Promise((resolve) => { finishSync = resolve; }));
    const onDataChanged = vi.fn().mockResolvedValue({});
    const user = userEvent.setup(); showHeader({ onDataChanged });
    await openTools(user);
    expect(await screen.findByText("Waiting for the first Spotify play from ListenBrainz.")).toBeVisible();
    expect(screen.getByText(/Last checked/)).toBeVisible();
    await user.click(screen.getByRole("menuitem", { name: "Sync ListenBrainz now" }));
    await openTools(user);
    const pending = screen.getByRole("menuitem", { name: "Syncing ListenBrainz…" });
    expect(pending).toHaveAttribute("data-disabled");
    await user.click(pending);
    expect(api.syncListenBrainzNow).toHaveBeenCalledExactlyOnceWith("listener");
    await act(async () => finishSync({ accepted_plays: 1 }));
    expect(screen.getByText(new Date(playedAt).toLocaleString())).toHaveAttribute("datetime", playedAt);
    expect(screen.queryByText(/Waiting for the first Spotify play/)).not.toBeInTheDocument();
    expect(api.fetchListenBrainzStatus).toHaveBeenCalledTimes(2);
    expect(onDataChanged).toHaveBeenCalledOnce();
    expect(toast).toHaveBeenCalledWith({
      title: "ListenBrainz sync finished", description: "Received 1 new Spotify play.",
    });
  });

  it("surfaces the ListenBrainz sync error and recent cooldown", async () => {
    const connected = { connected: true, username: "verified" };
    const retryAt = new Date(Date.now() + 60_000).toISOString();
    const message = "ListenBrainz is rate limited. Try again after the cooldown.";
    api.fetchListenBrainzStatus.mockResolvedValueOnce(connected)
      .mockResolvedValue({ ...connected, last_error: "rate_limited", retry_at: retryAt });
    api.syncListenBrainzNow.mockRejectedValue(Object.assign(new Error(message), { status: 429 }));
    const onDataChanged = vi.fn();
    const user = userEvent.setup(); showHeader({ onDataChanged });
    await openTools(user);
    await user.click(await screen.findByRole("menuitem", { name: "Sync ListenBrainz now" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith({ title: "Sync failed", description: message, variant: "destructive" }));
    expect(onDataChanged).not.toHaveBeenCalled();
    await openTools(user);
    expect(screen.getByText(message)).toBeVisible();
    expect(screen.getByText(new Date(retryAt).toLocaleString())).toHaveAttribute("datetime", retryAt);
    expect(screen.getByRole("menuitem", { name: "Sync ListenBrainz now" })).toHaveAttribute("data-disabled");
    expect(screen.getByRole("menuitem", { name: "Disconnect ListenBrainz" })).not.toHaveAttribute("data-disabled");
  });

  it("reports an incomplete sync and keeps the first-play distinction after an empty check", async () => {
    api.fetchListenBrainzStatus.mockResolvedValue({ connected: true, username: "verified" });
    api.syncListenBrainzNow.mockResolvedValue({ accepted_plays: 0, last_error: "incomplete_history" });
    const user = userEvent.setup(); showHeader();
    await openTools(user);
    await user.click(await screen.findByRole("menuitem", { name: "Sync ListenBrainz now" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith({
      title: "ListenBrainz sync partially completed",
      description: "No new Spotify plays were received. Some listening history could not be acquired yet.",
    }));
    await openTools(user);
    expect(screen.getByText("Waiting for the first Spotify play from ListenBrainz.")).toBeVisible();
  });

  it("offers re-verification of a missing account and keeps disconnect available", async () => {
    api.fetchListenBrainzStatus.mockResolvedValue({ connected: true, username: "old-account", last_error: "account_not_found" });
    const user = userEvent.setup(); showHeader(); await openTools(user);
    expect(await screen.findByRole("menuitem", { name: "Sync ListenBrainz now" })).toHaveAttribute("data-disabled");
    expect(screen.getByRole("menuitem", { name: "Disconnect ListenBrainz" })).not.toHaveAttribute("data-disabled");
    await user.click(await screen.findByText("Verify ListenBrainz account"));
    expect(screen.getByText(/Current account: old-account/)).toBeVisible();
  });
  it("hides all owner tools from a public viewer", async () => {
    showHeader({ isOwner: false });
    expect(screen.queryByRole("button", { name: "Open profile tools" })).not.toBeInTheDocument();
    expect(api.fetchListenBrainzStatus).not.toHaveBeenCalled();
  });
});
