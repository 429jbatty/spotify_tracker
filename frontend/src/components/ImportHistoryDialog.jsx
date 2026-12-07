import { useCallback, useEffect, useMemo, useRef, useState } from "react";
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
  fetchImportHistory,
  fetchImportReview,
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

function ImportHistoryDialog({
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
  const [history, setHistory] = useState([]);
  const [historyUserSlug, setHistoryUserSlug] = useState(null);
  const [reviewItems, setReviewItems] = useState([]);
  const [reviewUserSlug, setReviewUserSlug] = useState(null);
  const [expandedLogIds, setExpandedLogIds] = useState({});
  const [pendingPreview, setPendingPreview] = useState(false);
  const [pendingCommit, setPendingCommit] = useState(false);
  const [pendingResolveId, setPendingResolveId] = useState(null);
  const [loadingHistory, setLoadingHistory] = useState(false);
  const [error, setError] = useState(null);

  const summary = preview?.summary;
  const selectedUserSlug = selectedUser?.slug;
  const selectedUserSlugRef = useRef(selectedUserSlug);
  selectedUserSlugRef.current = selectedUserSlug;
  const visibleHistory = historyUserSlug === selectedUserSlug ? history : [];
  const visibleReviewItems = reviewUserSlug === selectedUserSlug ? reviewItems : [];
  const canCommit = Boolean(summary && (summary.total_rows > 0 || summary.new_event_rows > 0));
  const activeImport = visibleHistory.find(
    (item) => !["completed", "failed"].includes(item.status)
  );
  const activeImportId = activeImport?.id;
  const activeImportStatus = activeImport?.status;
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

  const refreshImportData = useCallback(async () => {
    if (!selectedUserSlug) return { historyPayload: [], reviewPayload: [] };
    const requestedUserSlug = selectedUserSlug;

    const historyPayload = await fetchImportHistory(requestedUserSlug);
    const reviews = await Promise.all(historyPayload.map(async (receipt) =>
      (await fetchImportReview(requestedUserSlug, receipt.id)).map((event) => ({
        ...event, receiptId: receipt.id,
      }))
    ));
    const reviewPayload = reviews.flat();
    if (selectedUserSlugRef.current === requestedUserSlug) {
      setHistory(historyPayload);
      setHistoryUserSlug(requestedUserSlug);
      setReviewItems(reviewPayload);
      setReviewUserSlug(requestedUserSlug);
    }
    return { historyPayload, reviewPayload };
  }, [selectedUserSlug]);

  useEffect(() => {
    if (!open || !selectedUserSlug) return;

    setActiveSource(initialSource);

    setLoadingHistory(true);
    refreshImportData()
      .catch((err) => setError(err.message))
      .finally(() => setLoadingHistory(false));
  }, [initialSource, open, refreshImportData, selectedUserSlug]);

  useEffect(() => {
    if (!open || !selectedUserSlug || (!pendingCommit && !activeImportId)) return undefined;

    const refresh = () => {
      fetchImportHistory(selectedUserSlug)
        .then((historyPayload) => {
          if (selectedUserSlugRef.current !== selectedUserSlug) return null;
          setHistory(historyPayload);
          setHistoryUserSlug(selectedUserSlug);
          const nextActiveImport = historyPayload.find(
            (item) => !["completed", "failed"].includes(item.status)
          );
          if (nextActiveImport) {
            onDataChanged?.();
          }
          if (activeImportId && !nextActiveImport) {
            return Promise.all([refreshImportData(), onDataChanged?.()]);
          }
          return null;
        })
        .catch((err) => setError(err.message));
    };
    refresh();
    const intervalId = window.setInterval(refresh, 2000);
    return () => window.clearInterval(intervalId);
  }, [
    activeImportId,
    activeImportStatus,
    onDataChanged,
    open,
    pendingCommit,
    selectedUserSlug,
    refreshImportData,
  ]);

  const resetImportForm = () => {
    setActiveSource("lastfm");
    setLastfmUsername("");
    setSpotifyFile(null);
    setPreview(null);
    setExpandedLogIds({});
    setError(null);
  };

  const handleDialogChange = (nextOpen) => {
    onOpenChange?.(nextOpen);
    if (!nextOpen) resetImportForm();
  };

  const handlePreview = async () => {
    setPendingPreview(true);
    setError(null);
    try {
      const nextPreview = await previewImport(payload, selectedUserSlug);
      setPreview(nextPreview);
    } catch (err) {
      setError(err.message);
    } finally {
      setPendingPreview(false);
    }
  };

  const handleSpotifyUpload = async () => {
    if (!spotifyFile) {
      setError("Choose a Spotify ZIP file first.");
      return;
    }
    setPendingCommit(true);
    setError(null);
    try {
      await uploadSpotifyImportZip(spotifyFile, selectedUserSlug);
      const { historyPayload } = await refreshImportData();
      const nextActiveImport = historyPayload.find(
        (item) => !["completed", "failed"].includes(item.status)
      );
      if (!nextActiveImport) {
        await onDataChanged?.();
      }
      setSpotifyFile(null);
    } catch (err) {
      setError(err.message);
    } finally {
      setPendingCommit(false);
    }
  };

  const handleCommit = async () => {
    setPendingCommit(true);
    setError(null);
    try {
      await commitImport(payload, selectedUserSlug);
      const { historyPayload } = await refreshImportData();
      const nextActiveImport = historyPayload.find(
        (item) => !["completed", "failed"].includes(item.status)
      );
      if (!nextActiveImport) {
        await onDataChanged?.();
      }
      setPreview(null);
    } catch (err) {
      setError(err.message);
    } finally {
      setPendingCommit(false);
    }
  };

  const toggleImportAdvanced = (itemId) => {
    const nextExpanded = !expandedLogIds[itemId];
    setExpandedLogIds((current) => ({ ...current, [itemId]: nextExpanded }));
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
      await Promise.all([refreshImportData(), onDataChanged?.()]);
    } catch (err) {
      setError(err.message);
    } finally {
      setPendingResolveId(null);
    }
  };

  const refreshHistory = () => {
    setLoadingHistory(true);
    refreshImportData()
      .catch((err) => setError(err.message))
      .finally(() => setLoadingHistory(false));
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
            error={error}
            pendingPreview={pendingPreview}
            pendingCommit={pendingCommit}
            canCommit={canCommit}
            onPreview={handlePreview}
            onCommit={handleCommit}
            onSpotifyUpload={handleSpotifyUpload}
            onClearPreview={() => setPreview(null)}
            onClearError={() => setError(null)}
          />

          <ActiveImportStatus activeImport={activeImport} pendingCommit={pendingCommit} />

          <ImportHistoryList
            history={visibleHistory}
            loadingHistory={loadingHistory}
            expandedLogIds={expandedLogIds}
            onRefresh={refreshHistory}
            onToggleAdvanced={toggleImportAdvanced}
          />

          <ReviewQueue
            reviewItems={visibleReviewItems}
            pendingResolveId={pendingResolveId}
            onResolve={handleResolve}
          />
        </div>
      </DialogContent>
    </Dialog>
  );
}

export default ImportHistoryDialog;
