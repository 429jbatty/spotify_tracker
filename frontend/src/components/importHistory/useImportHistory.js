import { useEffect, useRef, useState } from "react";
import { fetchImportHistory, fetchImportReview } from "../../services/albumApi";
import { matchingActive } from "./importDialogConfig";

const acquiring = (item) => !["completed", "failed"].includes(item.status);

function nextDelay(receipts) {
  if (receipts.some(acquiring)) return 2000;
  const matching = receipts.filter(matchingActive);
  if (matching.some((item) => item.summary.matching.ready > 0)) return 30000;
  return matching.length ? 60000 : null;
}

async function reviewsFor(slug, receipts) {
  const reviews = await Promise.all(receipts.map(async ({ id }) =>
    (await fetchImportReview(slug, id)).map((event) => ({ ...event, receiptId: id }))
  ));
  return reviews.flat();
}

// The parent is keyed by profile. Closing the dialog stops the timer but keeps
// the last receipt visible while a fresh snapshot loads on reopen.
export function useImportHistory(slug, open, pendingCommit, onDataChanged) {
  const [history, setHistory] = useState([]);
  const [reviews, setReviews] = useState([]);
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(false);
  const [revision, setRevision] = useState(0);
  const latest = useRef(null);
  const notify = useRef(onDataChanged);
  notify.current = onDataChanged;

  useEffect(() => {
    if (!open || !slug) return;
    let cancelled = false;
    let timer;
    let reloadReviews = true;
    setLoading(true);

    async function refresh() {
      let delay = pendingCommit ? 2000 : 30000;
      try {
        const receipts = await fetchImportHistory(slug);
        if (cancelled) return;
        const previous = latest.current;
        let changed = false;
        if (previous?.size !== receipts.length) reloadReviews = true;
        for (const item of receipts) {
          const old = previous?.get(item.id);
          if (!old || old.summary?.review_candidates !== item.summary?.review_candidates ||
              old.summary?.matching?.review !== item.summary?.matching?.review) reloadReviews = true;
          if (!previous) continue;
          if (!old) {
            if (!acquiring(item)) changed = true;
            continue;
          }
          if (
            (acquiring(old) && !acquiring(item)) ||
            old.summary?.derived_album_listens !== item.summary?.derived_album_listens ||
            old.summary?.matching?.resolved !== item.summary?.matching?.resolved
          ) changed = true;
        }
        setHistory(receipts);
        if (changed) await notify.current?.();
        if (cancelled) return;
        // Keep the old comparison point until the album refresh succeeds.
        latest.current = new Map(receipts.map((item) => [item.id, item]));
        if (reloadReviews) {
          const rows = await reviewsFor(slug, receipts);
          if (cancelled) return;
          setReviews(rows);
          reloadReviews = false;
        }
        setError(null);
        delay = pendingCommit ? 2000 : nextDelay(receipts);
      } catch (err) {
        if (!cancelled) setError(err.message);
      } finally {
        if (!cancelled) {
          setLoading(false);
          if (delay != null) timer = window.setTimeout(refresh, delay);
        }
      }
    }

    refresh();
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [slug, open, pendingCommit, revision]);

  const activeImport = history.find(acquiring) || history.find(matchingActive);
  return { history, reviews, activeImport, loading, error, refreshHistory: () => setRevision((n) => n + 1) };
}
