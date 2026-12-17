import { describe, expect, it } from "vitest";
import { importStatusText, importSummaryText, matchingActive, previewSummaryNote, summaryCards, visibleImportStats } from "./importDialogConfig";

const completed = (summary) => ({ status: "completed", summary });

describe("import progress", () => {
  it("distinguishes matching, waiting, parked, review, and unknown counts", () => {
    expect(matchingActive(completed({ matching: { ready: 1 } }))).toBe(true);
    expect(matchingActive(completed({ matching: { waiting: 2 } }))).toBe(true);
    expect(matchingActive(completed({ matching: { parked: 2, review: 1 } }))).toBe(false);
    expect(matchingActive(completed({ matching: null }))).toBe(false);
    expect(matchingActive({ status: "failed", summary: { matching: { ready: 1 } } })).toBe(false);
    expect(importStatusText(completed({ matching: { ready: 1 } }))).toBe("Saved · matching");
    expect(importStatusText(completed({ matching: { waiting: 1 } }))).toBe("Waiting for retry");
    expect(importStatusText(completed({ matching: { review: 1 } }))).toBe("Needs review");
    expect(importStatusText(completed({ matching: { parked: 1 } }))).toBe("Unmatched");
    expect(importStatusText({ status: "running" })).toBe("Fetching plays");
    expect(importStatusText({ status: "failed" })).toBe("Failed");
    expect(importStatusText(completed({ new_event_rows: 0, duplicate_rows: 5 }))).toBe("Already imported");
    expect(importStatusText(completed({ new_event_rows: 0, duplicate_rows: 0 }))).toBe("No plays found");
    expect(importStatusText(completed({ new_event_rows: 3, matching: null }))).toBe("Complete");
  });

  it("retains the review count for migrated imports", () => {
    const legacy = { matching: null, review_candidates: 2 };
    expect(importStatusText(completed(legacy))).toBe("Needs review");
    expect(visibleImportStats(legacy)).toEqual([{ label: "Needs review", value: 2 }]);
  });

  it("shows measured matching counts and listens counted so far", () => {
    expect(importSummaryText({ progress_current: 7, progress_total: 7 }, "running")).toBe("7 source records processed so far.");
    expect(visibleImportStats({ matching: null })).toEqual([]);
    expect(visibleImportStats({ matching: { resolved: 2, ready: 1, waiting: 0, parked: 3, review: 1 } }).map((stat) => stat.label)).toEqual(["Checked", "Ready to match", "Unmatched", "Needs review"]);
    expect(importSummaryText({ new_event_rows: 3, matching: { ready: 1 }, derived_album_listens: 1 }, "completed")).toContain("1 album listen counted so far");
  });

  it("labels Last.fm sample scope without invented album sessions", () => {
    const summary = { preview_rows: 50, reported_total: 1000, total_rows: 1000, distinct_album_candidates: 0 };
    expect(summaryCards("lastfm", summary)).toEqual([{ label: "Scrobbles reported", value: 1000 }]);
    expect(previewSummaryNote(summary)).toContain("50 Last.fm records");
    expect(summaryCards("lastfm", { total_rows: 12 })).toEqual([]);
    expect(previewSummaryNote({ preview_rows: 12 })).toContain("full history may be larger");
  });
});
