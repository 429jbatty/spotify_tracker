/* @vitest-environment jsdom */
import { StrictMode } from "react";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import useListeningConnections from "./useListeningConnections";
import * as api from "@/services/albumApi";

const { toast } = vi.hoisted(() => ({ toast: vi.fn() }));
vi.mock("@/hooks/use-toast", () => ({ useToast: () => ({ toast }) }));
vi.mock("@/services/albumApi", () => ({
  fetchSpotifyStatus: vi.fn(), fetchListenBrainzStatus: vi.fn(),
  connectListenBrainz: vi.fn(), disconnectListenBrainz: vi.fn(),
  spotifyConnectUrl: vi.fn(), disconnectSpotify: vi.fn(), syncSpotifyNow: vi.fn(),
}));
const deferred = () => { let resolve; let reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return { promise, resolve, reject }; };
const defaults = { userSlug: "owner", ownerKey: "owner@example.test", isOwner: true };
const view = (result, id) => result.current.providers.find((item) => item.id === id);
const mount = (props = {}) => renderHook((args) => useListeningConnections(args), { initialProps: { ...defaults, ...props } });
beforeEach(() => {
  vi.resetAllMocks();
  api.fetchSpotifyStatus.mockResolvedValue({ connected: false, spotify_sync_eligible: true });
  api.fetchListenBrainzStatus.mockResolvedValue({ connected: false });
  api.disconnectListenBrainz.mockResolvedValue(null);
});
afterEach(cleanup);

describe("persistent listening connections", () => {
  it("preloads Spotify only for owners and deduplicates fresh menu reads", async () => {
    const { result, rerender } = mount({ isOwner: false });
    await act(async () => result.current.onMenuOpen(true));
    expect(api.fetchSpotifyStatus).not.toHaveBeenCalled();
    expect(api.fetchListenBrainzStatus).not.toHaveBeenCalled();
    rerender(defaults);
    await waitFor(() => expect(view(result, "spotify").known).toBe(true));
    expect(api.fetchListenBrainzStatus).not.toHaveBeenCalled();
    await act(async () => { result.current.onMenuOpen(true); result.current.onMenuOpen(true); });
    expect(api.fetchListenBrainzStatus).toHaveBeenCalledTimes(1);
    expect(api.fetchSpotifyStatus).toHaveBeenCalledTimes(1);
  });

  it("refreshes only stale statuses on menu open", async () => {
    let now = 1_000_000;
    const clock = vi.spyOn(Date, "now").mockImplementation(() => now);
    const { result } = mount();
    await act(async () => result.current.onMenuOpen(true));
    now += 60_001;
    await act(async () => result.current.onMenuOpen(true));
    expect(api.fetchSpotifyStatus).toHaveBeenCalledTimes(2);
    expect(api.fetchListenBrainzStatus).toHaveBeenCalledTimes(2);
    clock.mockRestore();
  });

  it("keeps provider failures independent and unknown instead of disconnected", async () => {
    api.fetchListenBrainzStatus.mockRejectedValue(new Error("Offline"));
    const { result } = mount();
    await act(async () => result.current.onMenuOpen(true));
    expect(view(result, "spotify").known).toBe(true);
    expect(view(result, "listenbrainz")).toMatchObject({ known: false, connected: undefined, error: "Offline", canConnect: false });
    api.fetchListenBrainzStatus.mockResolvedValue({ connected: true, username: "verified" });
    await act(async () => result.current.refresh("listenbrainz", { force: true }));
    expect(view(result, "listenbrainz")).toMatchObject({ connected: true, account: "verified", error: null });
  });

  it("uses the connect response and rejects stale reads and duplicate writes", async () => {
    const oldRead = deferred(); const connecting = deferred();
    api.fetchListenBrainzStatus.mockReturnValue(oldRead.promise);
    api.connectListenBrainz.mockReturnValue(connecting.promise);
    const { result } = mount();
    await act(async () => result.current.onMenuOpen(true));
    let operation;
    act(() => { operation = result.current.connect("listenbrainz", "proof"); });
    await act(async () => result.current.connect("listenbrainz", "proof"));
    expect(api.connectListenBrainz).toHaveBeenCalledTimes(1);
    await act(async () => { connecting.resolve({ connected: true, username: "verified" }); await operation; });
    await act(async () => oldRead.resolve({ connected: false }));
    expect(view(result, "listenbrainz")).toMatchObject({ connected: true, account: "verified" });
    expect(api.fetchListenBrainzStatus).toHaveBeenCalledTimes(1);
    await act(async () => result.current.disconnect("listenbrainz"));
    expect(view(result, "listenbrainz").connected).toBe(false);
    expect(api.fetchListenBrainzStatus).toHaveBeenCalledTimes(1);
  });

  it("ignores late mutations after switching away and back, including toasts", async () => {
    const connecting = deferred();
    api.connectListenBrainz.mockReturnValue(connecting.promise);
    const { result, rerender } = mount();
    let operation;
    act(() => { operation = result.current.connect("listenbrainz", "proof"); });
    rerender({ ...defaults, userSlug: "another" });
    rerender(defaults);
    await act(async () => { connecting.resolve({ connected: true, username: "old" }); await operation; });
    expect(view(result, "listenbrainz").known).toBe(false);
    expect(toast).not.toHaveBeenCalled();
  });

  it("reconciles an ambiguous mutation once without resubmitting the proof", async () => {
    api.connectListenBrainz.mockRejectedValue(new TypeError("Network lost"));
    api.fetchListenBrainzStatus.mockResolvedValue({ connected: true, username: "server-account" });
    const { result } = mount();
    let outcome;
    await act(async () => { outcome = await result.current.connect("listenbrainz", "proof"); });
    expect(outcome.ok).toBe(false);
    expect(view(result, "listenbrainz")).toMatchObject({ account: "server-account", pending: null });
    expect(api.connectListenBrainz).toHaveBeenCalledTimes(1);
    expect(api.fetchListenBrainzStatus).toHaveBeenCalledTimes(1);
  });

  it("preserves disconnect for ineligible Spotify and reports current acquisition counts", async () => {
    api.fetchSpotifyStatus.mockResolvedValue({ connected: true, spotify_sync_eligible: false });
    api.syncSpotifyNow.mockResolvedValue({ accepted_plays: 3, pending_batch_count: 9 });
    const onDataChanged = vi.fn().mockResolvedValue({});
    const { result } = mount({ onDataChanged });
    await waitFor(() => expect(view(result, "spotify").known).toBe(true));
    expect(view(result, "spotify")).toMatchObject({ canDisconnect: true, canSync: false });
    await act(async () => result.current.sync());
    expect(onDataChanged).toHaveBeenCalledTimes(1);
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Spotify sync finished", description: expect.stringContaining("3 new plays") }));
  });

  it("distinguishes successful acquisition from failed refresh and suppresses stale followup toasts", async () => {
    api.syncSpotifyNow.mockResolvedValue({ accepted_plays: 1 });
    const refresh = deferred();
    const { result, rerender } = mount({ onDataChanged: () => refresh.promise });
    let syncing;
    act(() => { syncing = result.current.sync(); });
    await waitFor(() => expect(api.fetchSpotifyStatus).toHaveBeenCalledTimes(2));
    rerender({ ...defaults, isOwner: false });
    await act(async () => { refresh.reject(new Error("Offline")); await syncing; });
    expect(toast).not.toHaveBeenCalled();
  });

  it("recovers the preload under React strict effects", async () => {
    const { result } = renderHook(() => useListeningConnections(defaults), { wrapper: StrictMode });
    await waitFor(() => expect(view(result, "spotify").known).toBe(true));
    expect(view(result, "spotify").loading).toBe(false);
  });

  it("keeps sync busy through refresh and reports a refresh failure separately", async () => {
    api.syncSpotifyNow.mockResolvedValue({ accepted_plays: 2 });
    const library = deferred();
    const { result } = mount({ onDataChanged: () => library.promise });
    let syncing;
    act(() => { syncing = result.current.sync(); });
    await waitFor(() => expect(api.fetchSpotifyStatus).toHaveBeenCalledTimes(2));
    expect(view(result, "spotify").pending).toBe("sync");
    await act(async () => result.current.sync());
    expect(api.syncSpotifyNow).toHaveBeenCalledTimes(1);
    await act(async () => { library.reject(new Error("Could not load albums")); await syncing; });
    expect(view(result, "spotify").pending).toBeNull();
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Sync finished; could not refresh" }));
  });
});
