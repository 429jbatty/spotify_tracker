import { useEffect, useMemo, useRef, useState } from "react";
import { Upload } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import {
  commitImport,
  previewImport,
  dismissImportReview,
  dismissLegacyImportReview,
  uploadSpotifyImportZip,
} from "../services/albumApi";
import {
  ActiveImportStatus,
  ImportHistoryList,
  ImportSourcePanel,
  ReviewQueue,
} from "./importHistory/ImportHistorySections";
import { useImportHistory } from "./importHistory/useImportHistory";

function ImportHistoryDialog(props) {
  return <ProfileImportDialog key={props.selectedUser?.slug} {...props} />;
}

function ProfileImportDialog({
  selectedUser,
  onDataChanged,
  open,
  onOpenChange,
  triggerClassName,
  triggerVariant = "outline",
  hideTrigger = false,
  initialSource = "lastfm",
}) {
  const [activeSource, setActiveSource] = useState("lastfm");
  const [lastfmUsername, setLastfmUsername] = useState("");
  const [spotifyFile, setSpotifyFile] = useState(null);
  const [preview, setPreview] = useState(null);
  const [pendingPreview, setPendingPreview] = useState(false);
  const [pendingCommit, setPendingCommit] = useState(false);
  const [pendingResolveId, setPendingResolveId] = useState(null);
  const [error, setError] = useState(null);

  const summary = preview?.summary;
  const selectedUserSlug = selectedUser?.slug;
  const { history, reviews, activeImport, loading, error: historyError, refreshHistory } =
    useImportHistory(selectedUserSlug, open, pendingCommit, onDataChanged);
  const canCommit = Boolean(summary && (summary.reported_total ?? summary.preview_rows ?? summary.total_rows) > 0);
  const previewRequest = useRef(0);
  const payload = useMemo(
    () => ({
      source: "lastfm",
      lastfm_username: lastfmUsername || null,
      session_name: lastfmUsername
        ? `Last.fm import for ${lastfmUsername.trim()} - ${new Date().toLocaleDateString()}`
        : null,
    }),
    [lastfmUsername]
  );

  useEffect(() => {
    if (open) setActiveSource(initialSource);
  }, [initialSource, open]);

  const clearPreview = () => {
    previewRequest.current += 1;
    setPreview(null);
    setPendingPreview(false);
  };

  const resetImportForm = () => {
    setActiveSource("lastfm");
    setLastfmUsername("");
    setSpotifyFile(null);
    clearPreview();
    setError(null);
  };

  const handleDialogChange = (nextOpen) => {
    onOpenChange?.(nextOpen);
    if (!nextOpen) resetImportForm();
  };

  const handlePreview = async () => {
    setPreview(null);
    const request = ++previewRequest.current;
    setPendingPreview(true);
    setError(null);
    try {
      const nextPreview = await previewImport(payload, selectedUserSlug);
      if (request === previewRequest.current) setPreview(nextPreview);
    } catch (err) {
      if (request === previewRequest.current) setError(err.message);
    } finally {
      if (request === previewRequest.current) setPendingPreview(false);
    }
  };

  const startImport = async () => {
    if (activeSource === "spotify_import" && !spotifyFile) return;
    setPendingCommit(true);
    setError(null);
    try {
      if (activeSource === "spotify_import") {
        await uploadSpotifyImportZip(spotifyFile, selectedUserSlug);
        setSpotifyFile(null);
      } else {
        await commitImport(payload, selectedUserSlug);
        clearPreview();
      }
      refreshHistory();
    } catch (err) {
      setError(err.message);
    } finally {
      setPendingCommit(false);
    }
  };

  const handleResolve = async (item) => {
    const reviewId = item.review_ref || `event:${item.event_id}`;
    setPendingResolveId(reviewId);
    setError(null);
    try {
      if (item.event_id != null) {
        await dismissImportReview(selectedUserSlug, item.receiptId, item.event_id);
      } else {
        const match = /^legacy:(\d+):(\d+)$/.exec(item.review_ref || "");
        if (!match || match[1] !== String(item.receiptId)) throw new Error("Invalid review reference.");
        await dismissLegacyImportReview(selectedUserSlug, item.receiptId, match[2]);
      }
      refreshHistory();
      await onDataChanged?.();
    } catch (err) {
      setError(err.message);
    } finally {
      setPendingResolveId(null);
    }
  };

  return (
    <Dialog open={open} onOpenChange={handleDialogChange}>
      {!hideTrigger && (
        <DialogTrigger asChild>
          <Button variant={triggerVariant} className={triggerClassName}>
            <Upload className="size-4" />
            Import History
          </Button>
        </DialogTrigger>
      )}
      <DialogContent className="max-h-[92vh] overflow-y-auto sm:max-w-4xl">
        <DialogHeader>
          <DialogTitle>Import listening history</DialogTitle>
          <DialogDescription>
            Add Last.fm or Spotify listening history for {selectedUser?.display_name}.
          </DialogDescription>
        </DialogHeader>

        <div className="flex flex-col gap-5">
          <ImportSourcePanel
            activeSource={activeSource}
            setActiveSource={setActiveSource}
            lastfmUsername={lastfmUsername}
            setLastfmUsername={setLastfmUsername}
            spotifyFile={spotifyFile}
            setSpotifyFile={setSpotifyFile}
            preview={preview}
            summary={summary}
            error={error || historyError}
            pendingPreview={pendingPreview}
            pendingCommit={pendingCommit}
            canCommit={canCommit}
            onPreview={handlePreview}
            onCommit={startImport}
            onSpotifyUpload={startImport}
            onClearPreview={clearPreview}
            onClearError={() => setError(null)}
          />

          <ActiveImportStatus activeImport={activeImport} pendingCommit={pendingCommit} />

          <ImportHistoryList
            history={history}
            loadingHistory={loading}
            onRefresh={refreshHistory}
          />

          <ReviewQueue
            reviewItems={reviews}
            pendingResolveId={pendingResolveId}
            onResolve={handleResolve}
          />
        </div>
      </DialogContent>
    </Dialog>
  );
}

export default ImportHistoryDialog;
