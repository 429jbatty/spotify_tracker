/* @vitest-environment jsdom */

import { afterEach, describe, expect, it, vi } from "vitest";
import {
  createAlbum,
  connectListenBrainz,
  disconnectListenBrainz,
  fetchListenBrainzStatus,
  syncListenBrainzNow,
  createUser,
  fetchAlbumState,
  fetchCurrentAccount,
  storeGoogleSessionFromFragment,
} from "./albumApi";

afterEach(() => {
  localStorage.clear();
  vi.unstubAllGlobals();
});

function respondWith(payload) {
  const fetch = vi.fn().mockResolvedValue({
    ok: true,
    status: 200,
    json: async () => payload,
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

describe("account session storage", () => {
  it("gets profile ownership from the current account after Google sign-in", async () => {
    const account = { email: "owner@example.test", profiles: [{ slug: "owner", display_name: "Owner" }] };
    const fetch = respondWith(account);
    localStorage.setItem("spotify_tracker_owned_profiles", '["old-profile"]');

    storeGoogleSessionFromFragment("#session_token=google-token");
    expect(await fetchCurrentAccount()).toEqual(account);
    expect(fetch).toHaveBeenCalledWith("/api/auth/me", expect.objectContaining({
      headers: expect.objectContaining({ Authorization: "Bearer google-token" }),
    }));
    expect(localStorage.getItem("spotify_tracker_owned_profiles")).toBeNull();
  });

  it("keeps using the Google session when creating a profile", async () => {
    const user = { slug: "created", display_name: "Created" };
    const fetch = respondWith(user);
    storeGoogleSessionFromFragment("#session_token=google-token");

    expect(await createUser({ slug: "created", display_name: "Created" })).toEqual(user);
    expect(fetch).toHaveBeenCalledWith("/api/users", expect.objectContaining({
      headers: expect.objectContaining({ Authorization: "Bearer google-token" }),
    }));
    expect(localStorage.getItem("spotify_tracker_auth_session")).toBe("google-token");
  });
});

describe("profile-scoped requests", () => {
  it("uses the existing owner routes and keeps a verification token in the POST body only", async () => {
    const fetch = respondWith({ connected: true, username: "verified" });
    storeGoogleSessionFromFragment("#session_token=owner-session");
    await fetchListenBrainzStatus("profile name");
    await connectListenBrainz("profile name", "private-proof");
    expect(fetch).toHaveBeenNthCalledWith(1, "/api/users/profile%20name/listenbrainz/status", expect.objectContaining({
      headers: expect.objectContaining({ Authorization: "Bearer owner-session" }),
    }));
    expect(fetch).toHaveBeenNthCalledWith(2, "/api/users/profile%20name/listenbrainz/connect", expect.objectContaining({
      method: "POST", body: JSON.stringify({ token: "private-proof" }),
    }));
    expect(localStorage.getItem("private-proof")).toBeNull();
    fetch.mockResolvedValueOnce({ ok: true, status: 204 });
    expect(await disconnectListenBrainz("profile name")).toBeNull();
    expect(fetch).toHaveBeenLastCalledWith("/api/users/profile%20name/listenbrainz", expect.objectContaining({ method: "DELETE" }));
  });
  it("requires a profile before making an album request", async () => {
    const fetch = respondWith({});

    await expect(fetchAlbumState()).rejects.toThrow("Select a profile");
    await expect(createAlbum(undefined, {})).rejects.toThrow("Select a profile");
    expect(fetch).not.toHaveBeenCalled();
  });

  it("posts an authenticated ListenBrainz sync request without a proof token", async () => {
    const result = { accepted_plays: 1 };
    const fetch = respondWith(result);
    storeGoogleSessionFromFragment("#session_token=owner-session");

    await expect(syncListenBrainzNow("profile name")).resolves.toEqual(result);
    expect(fetch).toHaveBeenCalledWith("/api/users/profile%20name/listenbrainz/sync", expect.objectContaining({
      method: "POST",
      headers: expect.objectContaining({ Authorization: "Bearer owner-session" }),
    }));
    expect(fetch.mock.calls[0][1].body).toBeUndefined();
  });

  it("uses the supplied profile for each read and write", async () => {
    const fetch = respondWith({});
    const album = { artist: "Artist", name: "Album" };

    await fetchAlbumState("first-listener");
    await createAlbum("second-listener", album);

    expect(fetch).toHaveBeenNthCalledWith(1, "/api/users/first-listener/album-state", expect.any(Object));
    expect(fetch).toHaveBeenNthCalledWith(2, "/api/users/second-listener/albums", expect.objectContaining({
      method: "POST",
      body: JSON.stringify(album),
    }));
  });
});

it("addresses repeated listens and import conflicts by stable ids", async () => {
  const { deleteAlbumListen, updateAlbumListen, fetchImportReview, dismissImportReview, dismissLegacyImportReview } = await import("./albumApi");
  const fetch = respondWith({});
  await deleteAlbumListen("owner", 12, 31);
  await updateAlbumListen("owner", 12, 32, "2022-03-04");
  await fetchImportReview("owner", 8);
  await dismissImportReview("owner", 8, 45);
  await dismissLegacyImportReview("owner", 8, 46);
  expect(fetch).toHaveBeenNthCalledWith(1, "/api/users/owner/albums/12/listens/31", expect.objectContaining({ method: "DELETE" }));
  expect(fetch).toHaveBeenNthCalledWith(2, "/api/users/owner/albums/12/listens/32", expect.objectContaining({ method: "PATCH", body: JSON.stringify({ listened_at: "2022-03-04" }) }));
  expect(fetch).toHaveBeenNthCalledWith(3, "/api/users/owner/imports/8/review", expect.any(Object));
  expect(fetch).toHaveBeenNthCalledWith(4, "/api/users/owner/imports/8/review/45/dismiss", expect.objectContaining({ method: "POST" }));
  expect(fetch).toHaveBeenNthCalledWith(5, "/api/users/owner/imports/8/review/legacy/46/dismiss", expect.objectContaining({ method: "POST" }));
});
