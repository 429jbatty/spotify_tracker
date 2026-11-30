/* @vitest-environment jsdom */

import { afterEach, describe, expect, it, vi } from "vitest";
import {
  createAlbum,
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
  it("requires a profile before making an album request", async () => {
    const fetch = respondWith({});

    await expect(fetchAlbumState()).rejects.toThrow("Select a profile");
    await expect(createAlbum(undefined, {})).rejects.toThrow("Select a profile");
    expect(fetch).not.toHaveBeenCalled();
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
