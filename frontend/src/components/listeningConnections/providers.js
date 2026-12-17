import * as api from "@/services/albumApi";

export function listenBrainzIssue(status) {
  const messages = {
    account_not_found: "Account not found. Verify your ListenBrainz account again.",
    rate_limited: "Waiting for ListenBrainz's request limit to reset.",
    provider_unavailable: "ListenBrainz is temporarily unavailable.",
    invalid_response: "ListenBrainz returned an unreadable response.",
    incomplete_history: "Some listening history could not be acquired yet.",
  };
  return messages[status.last_error] || (status.catch_up_remaining ? "Catching up on listening history." : null);
}

export const connectionProviders = {
  spotify: {
    label: "Spotify",
    connectLabel: "Connect Spotify",
    syncLabel: "Sync Spotify",
    read: (slug, options) => api.fetchSpotifyStatus(slug, options),
    connect: (slug) => api.spotifyConnectUrl(slug),
    disconnect: (slug) => api.disconnectSpotify(slug),
    sync: (slug) => api.syncSpotifyNow(slug),
    details: (status) => ({
      account: status.connected ? status.spotify_user_id : null,
      checkedAt: status.last_successful_sync_at,
      issue: status.last_sync_error,
      canConnect: Boolean(status.spotify_sync_eligible),
      canSync: Boolean(status.spotify_sync_eligible),
    }),
  },
  listenbrainz: {
    label: "ListenBrainz",
    connectLabel: "Connect Spotify via ListenBrainz",
    syncLabel: "Sync ListenBrainz now",
    read: (slug, options) => api.fetchListenBrainzStatus(slug, options),
    connect: (slug, token) => api.connectListenBrainz(slug, token),
    disconnect: (slug) => api.disconnectListenBrainz(slug),
    sync: (slug) => api.syncListenBrainzNow(slug),
    details: (status) => ({
      account: status.connected ? status.username : null,
      checkedAt: status.last_success_at,
      newestPlayAt: status.newest_accepted_at,
      retryAt: status.retry_at,
      issue: listenBrainzIssue(status),
      needsVerification: status.last_error === "account_not_found",
      canConnect: true,
      canSync: status.last_error !== "account_not_found",
    }),
  },
};

export function connectionView(id, entry) {
  const provider = connectionProviders[id];
  const details = entry.data ? provider.details(entry.data) : {};
  return {
    id, label: provider.label, connectLabel: provider.connectLabel, syncLabel: provider.syncLabel,
    known: Boolean(entry.data), connected: entry.data?.connected,
    loading: Boolean(entry.read), pending: entry.pending,
    error: entry.error, ...details,
    canConnect: Boolean(entry.data && details.canConnect && !entry.pending),
    canDisconnect: Boolean(entry.data?.connected && !entry.pending),
    canSync: Boolean(entry.data?.connected && details.canSync && !entry.pending),
  };
}
