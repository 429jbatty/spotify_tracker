/* @vitest-environment jsdom */

import { afterEach, describe, expect, it, vi } from "vitest";
import {
  createUser,
  fetchCurrentAccount,
  getOwnedProfileSlugs,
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
  it("stores owned slugs from profile entries after Google sign-in", async () => {
    const account = { email: "owner@example.test", profiles: [{ slug: "owner", display_name: "Owner" }] };
    const fetch = respondWith(account);
    localStorage.setItem("spotify_tracker_owned_profiles", '["old-profile"]');

    storeGoogleSessionFromFragment("#session_token=google-token");
    expect(getOwnedProfileSlugs()).toEqual([]);
    expect(await fetchCurrentAccount()).toEqual(account);
    expect(fetch).toHaveBeenCalledWith("/api/auth/me", expect.objectContaining({
      headers: expect.objectContaining({ Authorization: "Bearer google-token" }),
    }));
    expect(getOwnedProfileSlugs()).toEqual(["owner"]);
  });

  it("stores the new profile slug and session from the profile creation response", async () => {
    const user = { slug: "created", display_name: "Created", session_token: "created-token" };
    respondWith(user);

    expect(await createUser({ slug: "created", display_name: "Created" })).toEqual(user);
    expect(localStorage.getItem("spotify_tracker_auth_session")).toBe("created-token");
    expect(getOwnedProfileSlugs()).toEqual(["created"]);
  });
});
