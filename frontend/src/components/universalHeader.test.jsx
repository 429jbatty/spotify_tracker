/* @vitest-environment jsdom */
import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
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
    expect(screen.queryByText("Sync ListenBrainz")).not.toBeInTheDocument();
    await user.click(screen.getByText("Disconnect ListenBrainz"));
    await openTools(user);
    expect(await screen.findByText("Connect Spotify via ListenBrainz")).toBeVisible();
    await user.click(screen.getByText("Connect Spotify via ListenBrainz"));
    expect(screen.getByLabelText("ListenBrainz user token")).toHaveValue("");
  });
  it("offers re-verification of a missing account and keeps disconnect available", async () => {
    api.fetchListenBrainzStatus.mockResolvedValue({ connected: true, username: "old-account", last_error: "account_not_found" });
    const user = userEvent.setup(); showHeader(); await openTools(user);
    await user.click(await screen.findByText("Verify ListenBrainz account"));
    expect(screen.getByText(/Current account: old-account/)).toBeVisible();
  });
  it("hides all owner tools from a public viewer", async () => {
    showHeader({ isOwner: false });
    expect(screen.queryByRole("button", { name: "Open profile tools" })).not.toBeInTheDocument();
    expect(api.fetchListenBrainzStatus).not.toHaveBeenCalled();
  });
});
