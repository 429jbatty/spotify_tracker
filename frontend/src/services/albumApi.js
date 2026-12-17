import { visitorId, landingDetails } from "./productVisitor";

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || "/api";
const AUTH_SESSION_STORAGE_KEY = "spotify_tracker_auth_session";
const MANUAL_ALBUM_CREATE_TIMEOUT_MS = 12_000;

function joinUrl(baseUrl, path) {
  return `${baseUrl.replace(/\/$/, "")}/${path.replace(/^\//, "")}`;
}

function profileApiPath(userSlug) {
  if (!userSlug) throw new Error("Select a profile to continue.");
  return `/users/${encodeURIComponent(userSlug)}`;
}

function authHeaders() {
  const token = window.localStorage.getItem(AUTH_SESSION_STORAGE_KEY);
  return token ? { Authorization: `Bearer ${token}` } : {};
}

async function requestJson(path, options = {}) {
  const { headers, ...requestOptions } = options;
  const response = await fetch(joinUrl(API_BASE_URL, path), {
    headers: {
      "Content-Type": "application/json",
      ...authHeaders(),
      ...(headers || {}),
    },
    ...requestOptions,
  });

  if (!response.ok) {
    let message = `Request failed with status ${response.status}`;
    let detail = null;
    try {
      const payload = await response.json();
      detail = payload.detail;
      message =
        typeof payload.detail === "string"
          ? payload.detail
          : payload.detail?.message || message;
    } catch {
      // Keep the generic status message when the API does not return JSON.
    }
    const error = new Error(message);
    error.status = response.status;
    error.detail = detail;
    throw error;
  }

  if (response.status === 204) {
    return null;
  }

  return response.json();
}

async function requestJsonWithTimeout(path, options, timeoutMs) {
  const controller = new AbortController();
  const timeoutId = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await requestJson(path, { ...options, signal: controller.signal });
  } catch (error) {
    if (error.name === "AbortError") {
      throw new Error(
        "Creating this album took too long. Check your Library before trying again; a retry is safe."
      );
    }
    throw error;
  } finally {
    window.clearTimeout(timeoutId);
  }
}

async function requestForm(path, formData, options = {}) {
  const { headers, ...requestOptions } = options;
  const response = await fetch(joinUrl(API_BASE_URL, path), {
    headers: {
      ...authHeaders(),
      ...(headers || {}),
    },
    ...requestOptions,
    body: formData,
  });

  if (!response.ok) {
    let message = `Request failed with status ${response.status}`;
    let detail = null;
    try {
      const payload = await response.json();
      detail = payload.detail;
      message =
        typeof payload.detail === "string"
          ? payload.detail
          : payload.detail?.message || message;
    } catch {
      // Keep the generic status message when the API does not return JSON.
    }
    const error = new Error(message);
    error.status = response.status;
    error.detail = detail;
    throw error;
  }

  if (response.status === 204) {
    return null;
  }

  return response.json();
}

export async function fetchAlbumState(userSlug, options = {}) {
  return requestJson(`${profileApiPath(userSlug)}/album-state`, options);
}

export async function fetchUsers() {
  return requestJson("/users");
}

export async function createUser(payload) {
  return requestJson("/users", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function beginGoogleSignIn() {
  const id = visitorId();
  return requestJson("/auth/google/start", { headers: id ? { "X-Visitor-Id": id } : {} });
}

export async function recordLanding() {
  if (localStorage.getItem(AUTH_SESSION_STORAGE_KEY)) return;
  const details = landingDetails();
  if (details.visitor_id) {
    await requestJson("/product/landing", { method: "POST", body: JSON.stringify(details) });
  }
}

export async function recordSection(slug, section) {
  await requestJson(`${profileApiPath(slug)}/product/view`, {
    method: "POST", body: JSON.stringify({ section }),
  });
}

export function storeGoogleSessionFromFragment(fragment = window.location.hash) {
  const params = new URLSearchParams(fragment.replace(/^#/, ""));
  const sessionToken = params.get("session_token");
  if (!sessionToken) throw new Error("Google sign-in did not return a session.");
  window.localStorage.setItem(AUTH_SESSION_STORAGE_KEY, sessionToken);
}

export async function fetchCurrentAccount() {
  window.localStorage.removeItem("spotify_tracker_owned_profiles");
  return requestJson("/auth/me");
}

export async function signOut() {
  try {
    await requestJson("/auth/logout", { method: "POST" });
  } finally {
    window.localStorage.removeItem(AUTH_SESSION_STORAGE_KEY);
  }
}

export async function fetchSplashData(options = {}) {
  return requestJson("/public/splash", options);
}

export async function fetchSpotifyStatus(userSlug, options = {}) {
  if (!userSlug) return { connected: false };
  return requestJson(`${profileApiPath(userSlug)}/spotify/status`, options);
}

export async function fetchListenBrainzStatus(userSlug, options = {}) {
  return requestJson(`${profileApiPath(userSlug)}/listenbrainz/status`, options);
}

export async function connectListenBrainz(userSlug, token, options = {}) {
  return requestJson(`${profileApiPath(userSlug)}/listenbrainz/connect`, {
    ...options,
    method: "POST",
    body: JSON.stringify({ token }),
  });
}

export async function disconnectListenBrainz(userSlug, options = {}) {
  return requestJson(`${profileApiPath(userSlug)}/listenbrainz`, { ...options, method: "DELETE" });
}

export async function syncListenBrainzNow(userSlug) {
  return requestJson(`${profileApiPath(userSlug)}/listenbrainz/sync`, { method: "POST" });
}

export async function fetchRecurringContributors(
  userSlug,
  { limit = 25, ...options } = {}
) {
  if (!userSlug) return null;
  return requestJson(`${profileApiPath(userSlug)}/connections/recurring?limit=${limit}`, options);
}

export async function searchContributors(
  userSlug,
  { query = "", limit = 25, offset = 0, ...options } = {}
) {
  if (!userSlug) return null;
  const params = new URLSearchParams({
    query,
    limit: String(limit),
    offset: String(offset),
  });
  return requestJson(`${profileApiPath(userSlug)}/connections/contributors?${params.toString()}`, options);
}

export async function fetchConnectionGraph(
  userSlug,
  {
    contributorLimit = 12,
    albumLimitPerContributor = 6,
    albumLimit = 48,
    focusNodeId = null,
    ...options
  } = {}
) {
  if (!userSlug) return null;
  const params = new URLSearchParams({
    contributor_limit: String(contributorLimit),
    album_limit_per_contributor: String(albumLimitPerContributor),
    album_limit: String(albumLimit),
  });
  if (focusNodeId) params.set("focus_node_id", focusNodeId);
  return requestJson(
    `${profileApiPath(userSlug)}/connections/graph?${params.toString()}`,
    options
  );
}

export async function fetchAlbumConnectionGraph(
  userSlug,
  { albumAId, albumBId, ...options } = {}
) {
  if (!userSlug || !albumAId || !albumBId) return null;
  const params = new URLSearchParams({
    album_a_id: String(albumAId),
    album_b_id: String(albumBId),
  });
  return requestJson(
    `${profileApiPath(userSlug)}/connections/album-connection?${params.toString()}`,
    options
  );
}

export async function fetchCreditPersonDetail(
  personKey,
  userSlug,
  options = {}
) {
  if (!userSlug || !personKey) return null;
  return requestJson(
    `${profileApiPath(userSlug)}/connections/people/${encodeURIComponent(personKey)}`,
    options
  );
}

export async function spotifyConnectUrl(userSlug) {
  if (!userSlug) return null;
  const payload = await requestJson(`${profileApiPath(userSlug)}/spotify/connect`, {
    method: "POST",
  });
  return payload.authorize_url;
}

export async function syncSpotifyNow(userSlug) {
  return requestJson(`${profileApiPath(userSlug)}/spotify/sync`, {
    method: "POST",
  });
}

export async function disconnectSpotify(userSlug) {
  return requestJson(`${profileApiPath(userSlug)}/spotify`, { method: "DELETE" });
}

export async function refreshAlbumMetadata(userSlug, albumId, payload = {}) {
  return requestJson(`${profileApiPath(userSlug)}/albums/${albumId}/refresh-metadata`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function createAlbum(userSlug, payload) {
  return requestJsonWithTimeout(
    `${profileApiPath(userSlug)}/albums`,
    {
      method: "POST",
      body: JSON.stringify(payload),
    },
    MANUAL_ALBUM_CREATE_TIMEOUT_MS
  );
}

export async function updateAlbum(userSlug, albumId, payload) {
  return requestJson(`${profileApiPath(userSlug)}/albums/${albumId}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}

export async function addAlbumListen(userSlug, albumId, listenedAt) {
  return requestJson(`${profileApiPath(userSlug)}/albums/${albumId}/listens`, {
    method: "POST",
    body: JSON.stringify({ listened_at: listenedAt }),
  });
}

export async function deleteAlbumListen(userSlug, albumId, listenId) {
  return requestJson(`${profileApiPath(userSlug)}/albums/${albumId}/listens/${listenId}`, {
    method: "DELETE",
  });
}

export async function updateAlbumListen(userSlug, albumId, listenId, listenedAt) {
  return requestJson(`${profileApiPath(userSlug)}/albums/${albumId}/listens/${listenId}`, {
    method: "PATCH",
    body: JSON.stringify({ listened_at: listenedAt }),
  });
}

export async function updateAlbumUserTags(userSlug, albumId, yourTags) {
  return requestJson(`${profileApiPath(userSlug)}/albums/${albumId}/your-tags`, {
    method: "PUT",
    body: JSON.stringify({ your_tags: yourTags }),
  });
}

export async function updateAlbumUserFeedback(userSlug, albumId, payload) {
  return requestJson(`${profileApiPath(userSlug)}/albums/${albumId}/your-feedback`, {
    method: "PUT",
    body: JSON.stringify(payload),
  });
}

export async function deleteAlbum(userSlug, albumId) {
  return requestJson(`${profileApiPath(userSlug)}/albums/${albumId}`, {
    method: "DELETE",
  });
}

export async function previewImport(payload, userSlug) {
  return requestJson(`${profileApiPath(userSlug)}/imports/preview`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function commitImport(payload, userSlug) {
  return requestJson(`${profileApiPath(userSlug)}/imports/commit`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function uploadSpotifyImportZip(file, userSlug) {
  const formData = new FormData();
  formData.append("file", file);
  return requestForm(`${profileApiPath(userSlug)}/imports/spotify/upload`, formData, {
    method: "POST",
  });
}

export async function fetchImportHistory(userSlug) {
  if (!userSlug) return [];
  return requestJson(`${profileApiPath(userSlug)}/imports`);
}

export async function fetchImportReview(userSlug, receiptId) {
  return requestJson(`${profileApiPath(userSlug)}/imports/${receiptId}/review`);
}

export async function dismissImportReview(userSlug, receiptId, eventId) {
  return requestJson(`${profileApiPath(userSlug)}/imports/${receiptId}/review/${eventId}/dismiss`, {
    method: "POST",
  });
}

export async function dismissLegacyImportReview(userSlug, receiptId, candidateId) {
  return requestJson(`${profileApiPath(userSlug)}/imports/${receiptId}/review/legacy/${candidateId}/dismiss`, {
    method: "POST",
  });
}
