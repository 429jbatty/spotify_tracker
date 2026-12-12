import * as api from "@/services/albumApi";

export const connectionProviders = {
  spotify: {
    label: "Spotify",
    connectLabel: "Connect Spotify",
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
    read: (slug, options) => api.fetchListenBrainzStatus(slug, options),
    connect: (slug, token) => api.connectListenBrainz(slug, token),
    disconnect: (slug) => api.disconnectListenBrainz(slug),
    details: (status) => ({
      account: status.connected ? status.username : null,
      checkedAt: status.last_success_at,
      issue: {
        account_not_found: "Account not found. Verify your ListenBrainz account again.",
        rate_limited: "Waiting for ListenBrainz's request limit to reset.",
        provider_unavailable: "ListenBrainz is temporarily unavailable.",
        invalid_response: "ListenBrainz returned an unreadable response.",
        incomplete_history: "Some listening history could not be acquired yet.",
      }[status.last_error] || (status.catch_up_remaining ? "Catching up on listening history." : null),
      needsVerification: status.last_error === "account_not_found",
      canConnect: true,
      canSync: false,
    }),
  },
};

export function connectionView(id, entry) {
  const provider = connectionProviders[id];
  const details = entry.data ? provider.details(entry.data) : {};
  return {
    id, label: provider.label, connectLabel: provider.connectLabel,
    known: Boolean(entry.data), connected: entry.data?.connected,
    loading: Boolean(entry.read), pending: entry.pending,
    error: entry.error, ...details,
    canConnect: Boolean(entry.data && details.canConnect && !entry.pending),
    canDisconnect: Boolean(entry.data?.connected && !entry.pending),
    canSync: Boolean(entry.data?.connected && details.canSync && !entry.pending),
  };
}
