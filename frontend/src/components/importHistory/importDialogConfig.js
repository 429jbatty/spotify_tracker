export const IMPORT_GUIDES = {
  lastfm: {
    title: "Last.fm import",
    intro: "All you need is a public Last.fm username—no download or account connection required.",
    steps: [
      "Find the username in your Last.fm profile URL (last.fm/user/your-username).",
      "Enter it below, preview a sample of scrobbles, then start the import.",
    ],
  },
  spotify_import: {
    title: "Spotify ZIP import",
    intro: "Request Spotify's Extended Streaming History once, then upload the ZIP they send you.",
    steps: [
      "Open Spotify Account Privacy and select Download your data.",
      "Request Extended Streaming History (not the standard Streaming History download).",
      "When Spotify emails your download, save the ZIP without extracting or changing it.",
      "Return here, choose that ZIP, and start the import.",
    ],
    link: {
      href: "https://www.spotify.com/account/privacy/",
      label: "Open Spotify Account Privacy",
    },
    note: "The extended export includes your full account history; Spotify's standard history download only covers a limited period.",
  },
};

export function summaryCards(source, summary) {
  if (!summary) return [];
  if (source === "lastfm") {
    if (summary.reported_total != null) return [{ label: "Scrobbles reported", value: summary.reported_total }];
    return summary.preview_rows == null ? [] : [{ label: "Records sampled", value: summary.preview_rows }];
  }
  return summary.total_rows == null ? [] : [{ label: "Plays found", value: summary.total_rows }];
}

export function previewSummaryNote(summary, source = "lastfm") {
  if (!summary) return null;
  if (source !== "lastfm") return "Album listens will be counted after matching.";
  const sampled = summary.preview_rows;
  const total = summary.reported_total;
  if (total === 0) return "Last.fm reported no scrobbles in the requested period.";
  if (total == null && sampled === 0) return "The preview returned no records in the requested period.";
  const scope = sampled == null ? "This preview is a sample."
    : `Preview checked ${Number(sampled).toLocaleString()} Last.fm ${sampled === 1 ? "record" : "records"}.${total == null ? " Your full history may be larger." : ""}`;
  return `${scope} Album listens are counted after matching.`;
}

export function matchingActive(item) {
  const matching = item?.summary?.matching;
  return item?.status === "completed" && Boolean(matching && (matching.ready > 0 || matching.waiting > 0));
}

export function importStatusText(item) {
  if (item.status === "failed") return "Failed";
  if (item.status !== "completed") return item.summary?.progress_label || item.current_step_label || "Fetching plays";
  const matching = item.summary?.matching;
  if (matching?.ready > 0) return "Saved · matching";
  if (matching?.waiting > 0) return "Waiting for retry";
  if ((matching?.review ?? item.summary?.review_candidates) > 0) return "Needs review";
  if (matching?.parked > 0) return "Unmatched";
  if (item.summary?.new_event_rows === 0) {
    return item.summary?.duplicate_rows > 0 ? "Already imported" : "No plays found";
  }
  return "Complete";
}

export function importSummaryText(summary, status) {
  if (status === "failed") return "Import failed.";
  if (!summary) return "";
  if (status !== "completed") {
    const current = summary.progress_current;
    return current > 0 ? `${Number(current).toLocaleString()} source ${current === 1 ? "record" : "records"} processed so far.` : "";
  }
  const count = (n, noun) => `${Number(n).toLocaleString()} ${noun}${n === 1 ? "" : "s"}`;
  const parts = [];
  if (summary.new_event_rows != null) parts.push(`${count(summary.new_event_rows, "play")} saved`);
  if (summary.duplicate_rows > 0) parts.push(count(summary.duplicate_rows, "duplicate"));
  if (summary.derived_album_listens != null) {
    const ongoing = matchingActive({ status, summary });
    parts.push(`${count(summary.derived_album_listens, "album listen")} counted${ongoing ? " so far" : ""}`);
  }
  return parts.length ? `${parts.join(" · ")}.` : "";
}

export function visibleImportStats(summary) {
  const matching = summary?.matching ?? { review: summary?.review_candidates };
  return [
    { label: "Checked", value: matching.resolved },
    { label: "Ready to match", value: matching.ready },
    { label: "Waiting for retry", value: matching.waiting },
    { label: "Unmatched", value: matching.parked },
    { label: "Needs review", value: matching.review },
  ].filter((entry) => Number(entry.value) > 0);
}

export function formatImportDate(value) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString([], {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

export function sourceLabel(source) {
  if (source === "lastfm" || source === "lastfm_import") return "Last.fm";
  if (source === "spotify_import" || source === "spotify_export_upload") return "Spotify ZIP";
  return source || "Import";
}
