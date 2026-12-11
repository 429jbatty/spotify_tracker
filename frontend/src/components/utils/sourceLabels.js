const SOURCE_LABELS = {
  manual: "Manual",
  spotify_sync: "Spotify Sync",
  listenbrainz_sync: "Spotify via ListenBrainz",
  csv_upload: "CSV Upload",
  lastfm_import: "Last.fm Import",
  spotify_import: "Spotify Import",
  unknown: "Unknown",
};

export function getSourceLabel(source) {
  return SOURCE_LABELS[source] || SOURCE_LABELS.unknown;
}
