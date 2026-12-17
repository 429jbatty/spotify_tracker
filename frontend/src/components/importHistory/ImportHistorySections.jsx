import {
  FileArchive,
  History,
  RefreshCcw,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  formatImportDate,
  importStatusText,
  importSummaryText,
  matchingActive,
  previewSummaryNote,
  sourceLabel,
  summaryCards,
  visibleImportStats,
} from "./importDialogConfig";
import { SourceGuide, SummaryStat } from "./ImportDialogFields";

function statusVariant(status) {
  if (status === "failed") return "destructive";
  if (status === "completed") return "secondary";
  return "outline";
}

export function ImportSourcePanel({
  activeSource,
  setActiveSource,
  lastfmUsername,
  setLastfmUsername,
  spotifyFile,
  setSpotifyFile,
  preview,
  summary,
  error,
  pendingPreview,
  pendingCommit,
  canCommit,
  onPreview,
  onCommit,
  onSpotifyUpload,
  onClearPreview,
  onClearError,
}) {
  const selectSource = (source) => {
    setActiveSource(source);
    onClearPreview();
    onClearError();
  };

  return (
    <section className="rounded-xl border border-border/70 bg-card p-5">
      <div className="grid grid-cols-2 gap-2 rounded-md border border-border/70 bg-background p-1">
        {[
          ["lastfm", "Last.fm"],
          ["spotify_import", "Spotify ZIP"],
        ].map(([source, label]) => (
          <button
            key={source}
            type="button"
            onClick={() => selectSource(source)}
            className={[
              "rounded-md px-3 py-2 text-sm font-medium",
              activeSource === source
                ? "bg-foreground text-background"
                : "text-muted-foreground hover:bg-muted/50 hover:text-foreground",
            ].join(" ")}
          >
            {label}
          </button>
        ))}
      </div>

      <div className="mt-5 flex flex-col gap-4">
        <SourceGuide source={activeSource} />

        {activeSource === "lastfm" ? (
          <div className="flex flex-col gap-3">
            <label className="flex flex-col gap-1">
              <span className="text-xs font-medium text-muted-foreground">Last.fm username</span>
              <Input
                value={lastfmUsername}
                disabled={pendingCommit}
                onChange={(event) => {
                  onClearPreview();
                  onClearError();
                  setLastfmUsername(event.target.value);
                }}
                placeholder="your-lastfm-name"
              />
            </label>
            <div className="flex flex-wrap items-center gap-3">
              <Button type="button" onClick={onPreview} disabled={pendingPreview || pendingCommit}>
                {pendingPreview ? "Previewing..." : "Preview"}
              </Button>
              {preview ? (
                <Button type="button" variant="outline" onClick={onCommit} disabled={!canCommit || pendingCommit}>
                  {pendingCommit ? "Starting..." : "Start import"}
                </Button>
              ) : null}
              {error ? <p className="text-sm text-destructive">{error}</p> : null}
            </div>
          </div>
        ) : (
          <div className="flex flex-col gap-3">
            <label
              onDragOver={(event) => event.preventDefault()}
              onDrop={(event) => {
                event.preventDefault();
                const file = event.dataTransfer.files?.[0];
                if (file) setSpotifyFile(file);
              }}
              className="flex min-h-32 cursor-pointer flex-col items-center justify-center gap-3 rounded-lg border border-dashed border-border bg-background p-5 text-center hover:bg-muted/30"
            >
              <FileArchive className="size-8 text-muted-foreground" />
              <span className="text-sm font-medium text-foreground">
                {spotifyFile ? spotifyFile.name : "Drop Spotify ZIP here"}
              </span>
              <span className="text-xs text-muted-foreground">
                Or choose the ZIP file from your computer.
              </span>
              <input
                type="file"
                accept=".zip,application/zip"
                className="sr-only"
                onChange={(event) => setSpotifyFile(event.target.files?.[0] || null)}
              />
            </label>
            <div className="flex flex-wrap items-center gap-3">
              <Button type="button" onClick={onSpotifyUpload} disabled={!spotifyFile || pendingCommit}>
                {pendingCommit ? "Uploading..." : "Upload and start"}
              </Button>
              {error ? <p className="text-sm text-destructive">{error}</p> : null}
            </div>
          </div>
        )}
      </div>

      {summary ? (
        <PreviewSummary canCommit={canCommit} activeSource={activeSource} summary={summary} />
      ) : null}
    </section>
  );
}

function PreviewSummary({ canCommit, activeSource, summary }) {
  return (
    <section className="mt-5 rounded-lg border border-border/70 bg-background p-4">
      <div className="flex items-start justify-between gap-3">
        <div>
          <p className="text-sm font-medium text-foreground">{canCommit ? "Ready to import" : "No scrobbles found"}</p>
          <p className="mt-1 text-xs text-muted-foreground">{previewSummaryNote(summary, activeSource)}</p>
        </div>
      </div>
      <div className="mt-4 grid gap-3">
        {summaryCards(activeSource, summary).map((card) => (
          <SummaryStat key={card.label} label={card.label} value={card.value} />
        ))}
      </div>
    </section>
  );
}

export function ActiveImportStatus({ activeImport, pendingCommit }) {
  if (!pendingCommit && !activeImport) return null;

  const matching = matchingActive(activeImport);
  const stats = matching ? visibleImportStats(activeImport.summary) : [];
  const title = activeImport
    ? `${sourceLabel(activeImport.source)} · ${importStatusText(activeImport)}`
    : "Starting import...";
  const detail = matching
    ? importSummaryText(activeImport.summary, activeImport.status)
    : activeImport?.current_step_detail || importSummaryText(activeImport?.summary, activeImport?.status);

  return (
    <section role="status" className="rounded-xl border border-border/70 bg-card p-5">
      <p className="text-sm font-medium text-foreground">{title}</p>
      {detail && <p className="mt-1 text-sm text-muted-foreground">{detail}</p>}
      {matching && (
        <>
          <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-3">
            {stats.map((stat) => (
              <SummaryStat key={stat.label} label={stat.label} value={stat.value} />
            ))}
          </div>
          <p className="mt-3 text-sm text-muted-foreground">
            {activeImport.summary.matching.provider_delayed
              ? "Some MusicBrainz lookups were delayed. We’ll retry automatically."
              : "Album matching continues in the background."} You can close this window.
          </p>
        </>
      )}
    </section>
  );
}

export function ImportHistoryList({
  history,
  loadingHistory,
  onRefresh,
}) {
  return (
    <section className="rounded-xl border border-border/70 bg-card p-5">
      <div className="flex items-center justify-between gap-3">
        <div>
          <p className="text-sm font-medium text-foreground">Recent imports</p>
          <p className="text-xs text-muted-foreground">Completed runs and current status.</p>
        </div>
        <Button type="button" variant="ghost" size="sm" onClick={onRefresh}>
          <RefreshCcw className="size-4" />
        </Button>
      </div>

      {loadingHistory ? (
        <p className="mt-4 text-sm text-muted-foreground">Loading imports...</p>
      ) : history.length ? (
        <div className="mt-4 flex flex-col gap-3">
          {history.map((item) => (
            <ImportHistoryRow
              key={item.id}
              item={item}
            />
          ))}
        </div>
      ) : (
        <p className="mt-4 text-sm text-muted-foreground">No imports yet.</p>
      )}
    </section>
  );
}

function ImportHistoryRow({
  item,
}) {
  const stats = visibleImportStats(item.summary);

  return (
    <article className="rounded-lg border border-border/70 bg-background p-4">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <p className="truncate text-sm font-medium text-foreground">
              {item.session_name || sourceLabel(item.source)}
            </p>
            <Badge variant={statusVariant(item.status)}>{importStatusText(item)}</Badge>
          </div>
          <p className="mt-1 text-xs text-muted-foreground">
            {sourceLabel(item.source)}
            {item.source_user_id ? ` - ${item.source_user_id}` : ""}
          </p>
        </div>
        <div className="flex items-center gap-2 text-xs text-muted-foreground">
          <History className="size-3.5" />
          <span>{formatImportDate(item.completed_at || item.started_at)}</span>
        </div>
      </div>

      <div className="mt-3 flex flex-col gap-3">
        <p className="text-sm text-muted-foreground">
          {item.status === "completed" ? importSummaryText(item.summary, item.status) : item.current_step_detail || importSummaryText(item.summary, item.status)}
        </p>
        {stats.length ? (
          <div className="flex flex-wrap gap-2 text-xs text-muted-foreground">
            {stats.map((stat) => (
              <span key={stat.label} className="rounded-md bg-muted px-2 py-1">
                {stat.label}: {Number(stat.value || 0).toLocaleString()}
              </span>
            ))}
          </div>
        ) : null}
      </div>

      {item.summary?.matching?.parked > 0 ? (
        <p className="mt-3 text-xs text-muted-foreground">
          Unmatched plays are saved. Matching will resume if new identifying information becomes available.
        </p>
      ) : null}
    </article>
  );
}

function reviewDate(item) {
  if (!item.listened_at) return null;
  if (item.review_ref || item.precision !== "timestamp") return item.listened_at;
  return new Date(item.listened_at).toLocaleString();
}

function reviewReason(item) {
  if (item.diagnostic) return item.diagnostic;
  if (item.reason === "legacy_overlap") {
    return "This event may already be represented in your existing listen history.";
  }
  if (item.reason === "legacy_candidate_review") return "This migrated candidate needs review.";
  return item.reason.replaceAll("_", " ");
}

export function ReviewQueue({ reviewItems, pendingResolveId, onResolve }) {
  return (
    <section className="rounded-xl border border-border/70 bg-card p-5">
      <p className="text-sm font-medium text-foreground">Listening conflicts</p>
      <p className="text-xs text-muted-foreground">
        {reviewItems.length ? `${reviewItems.length.toLocaleString()} items need attention.` : "No conflicts need review."}
      </p>
      {reviewItems.map((item) => {
        const selection = item.review_ref || `event:${item.event_id}`;
        const date = reviewDate(item);
        const dismissing = pendingResolveId === selection;
        return (
          <article key={`${item.receiptId}:${selection}`} className="mt-3 rounded-lg border border-border/70 bg-background p-4">
            <p className="text-sm font-medium">{item.artist} - {item.album || item.title}</p>
            <p className="mt-1 text-xs text-muted-foreground">
              {item.title}{date && <> · <time dateTime={item.listened_at}>{date}</time></>}
            </p>
            <p className="mt-2 text-xs text-muted-foreground">{reviewReason(item)}</p>
            {item.reason.includes("legacy") && (
              <p className="mt-2 text-xs text-muted-foreground">If this is an additional album listen, add it manually from your library.</p>
            )}
            <Button className="mt-3" type="button" size="sm" variant="outline" onClick={() => onResolve(item)} disabled={dismissing}>
              {dismissing ? "Dismissing..." : "Dismiss conflict"}
            </Button>
            <p className="mt-1 text-xs text-muted-foreground">
              {item.event_id == null ? "Dismissal excludes associated unpublished events from album completion." : "Dismissal excludes this event from album completion."}
            </p>
          </article>
        );
      })}
    </section>
  );
}
