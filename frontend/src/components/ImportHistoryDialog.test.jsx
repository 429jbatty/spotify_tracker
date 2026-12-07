/* @vitest-environment jsdom */

import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({
  commitImport: vi.fn(),
  fetchImportHistory: vi.fn(),
  fetchImportReview: vi.fn(),
  previewImport: vi.fn(),
  dismissImportReview: vi.fn(),
  dismissLegacyImportReview: vi.fn(),
  uploadSpotifyImportZip: vi.fn(),
}));

vi.mock("../services/albumApi", () => api);

import ImportHistoryDialog from "./ImportHistoryDialog";

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function activeSpotifyImport() {
  return {
    id: 19,
    source: "spotify_import",
    status: "storing_streaming_events",
    session_name: "Spotify history",
    started_at: "2026-07-12T20:00:00Z",
    completed_at: null,
    summary: {
      total_rows: 10,
      new_event_rows: 7,
      derived_album_listens: 0,
      review_candidates: 0,
      progress_current: 7,
      progress_total: 10,
    },
    steps: [
      {
        key: "store_source",
        label: "Store source data",
        status: "current",
        current: 7,
        total: 10,
      },
    ],
    current_step_key: "store_source",
    current_step_label: "Store source data",
    current_step_detail: "7 of 10 Spotify plays stored.",
  };
}

function DialogHarness() {
  const [open, setOpen] = useState(true);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        Reopen import history
      </button>
      <ImportHistoryDialog
        hideTrigger
        open={open}
        onOpenChange={setOpen}
        selectedUser={{ slug: "jacob", display_name: "Jacob" }}
      />
    </>
  );
}

function importFor(id, detail) {
  return {
    ...activeSpotifyImport(),
    id,
    current_step_detail: detail,
  };
}

describe("ImportHistoryDialog", () => {
  it("loads conflicts per receipt and dismisses the selected event", async () => {
    const receipt = { ...activeSpotifyImport(), status: "completed" };
    api.fetchImportHistory.mockResolvedValue([receipt]);
    api.fetchImportReview.mockResolvedValueOnce([{ event_id: 71, listened_at: "2025-10-09T08:53:20+00:00", precision: "timestamp", artist: "Artist", album: "Album", title: "Track", reason: "legacy_overlap" }]).mockResolvedValue([]);
    api.dismissImportReview.mockResolvedValue(null);
    const user = userEvent.setup();
    render(<DialogHarness />);
    expect(await screen.findByText(/additional album listen/)).toBeInTheDocument();
    expect(api.fetchImportReview).toHaveBeenCalledWith("jacob", 19);
    await user.click(screen.getByRole("button", { name: "Dismiss conflict" }));
    await waitFor(() => expect(api.dismissImportReview).toHaveBeenCalledWith("jacob", 19, 71));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Dismiss conflict" })).not.toBeInTheDocument());
  });

  it("distinguishes same-album migrated candidates by their retained dates and dismisses the selected reference", async () => {
    const receipt = { ...activeSpotifyImport(), status: "completed" };
    api.fetchImportHistory.mockResolvedValue([receipt]);
    api.fetchImportReview.mockResolvedValueOnce([
      { event_id: null, review_ref: "legacy:19:41", listened_at: "2024-08-01", precision: "date", artist: "Artist", album: "Album", title: "Track", reason: "legacy_candidate_review" },
      { event_id: null, review_ref: "legacy:19:42", listened_at: "2024-09", precision: "month", artist: "Artist", album: "Album", title: "Track", reason: "legacy_candidate_review", diagnostic: "Album tracks were unavailable." },
    ]).mockResolvedValue([]);
    api.dismissLegacyImportReview.mockResolvedValue(null);
    const user = userEvent.setup();
    render(<DialogHarness />);
    expect(await screen.findByText("2024-08-01")).toBeInTheDocument();
    expect(screen.getByText("2024-09")).toBeInTheDocument();
    expect(screen.getByText("Album tracks were unavailable.")).toBeInTheDocument();
    await user.click(screen.getAllByRole("button", { name: "Dismiss conflict" })[1]);
    await waitFor(() => expect(api.dismissLegacyImportReview).toHaveBeenCalledWith("jacob", 19, "42"));
    expect(api.dismissImportReview).not.toHaveBeenCalled();
  });

  it("shows source-specific instructions, including the Spotify privacy link", async () => {
    api.fetchImportHistory.mockResolvedValue([]);
    api.fetchImportReview.mockResolvedValue([]);
    const user = userEvent.setup();

    render(<DialogHarness />);

    expect(await screen.findByText(/All you need is a public Last\.fm username/i)).toBeInTheDocument();
    expect(screen.getByText(/Find the username in your Last\.fm profile URL/i)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Spotify ZIP" }));

    expect(screen.getByText(/Request Extended Streaming History/i)).toBeInTheDocument();
    expect(screen.getByText(/without extracting or changing it/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Open Spotify Account Privacy/i })).toHaveAttribute(
      "href",
      "https://www.spotify.com/account/privacy/"
    );
  });

  it("keeps persisted active-import status visible while reopening refreshes", async () => {
    const user = userEvent.setup();
    const activeImport = activeSpotifyImport();
    let resolveNextHistory;
    const nextHistory = new Promise((resolve) => {
      resolveNextHistory = resolve;
    });

    api.fetchImportHistory
      .mockResolvedValueOnce([activeImport])
      .mockImplementation(() => nextHistory);
    api.fetchImportReview.mockResolvedValue([]);

    render(<DialogHarness />);

    expect(
      (await screen.findAllByText("7 of 10 Spotify plays stored.")).length
    ).toBeGreaterThan(0);

    await user.click(screen.getByRole("button", { name: "Close" }));
    await user.click(screen.getByRole("button", { name: "Reopen import history" }));

    expect(screen.getAllByText("7 of 10 Spotify plays stored.").length).toBeGreaterThan(0);

    resolveNextHistory([activeImport]);
    await waitFor(() => {
      expect(api.fetchImportHistory).toHaveBeenCalled();
    });
  });

  it("hides prior-profile data and ignores its late refresh response", async () => {
    const jacobImport = importFor(19, "Jacob import is active.");
    const taylorImport = importFor(20, "Taylor import is active.");
    let resolveJacobRefresh;
    const jacobRefresh = new Promise((resolve) => {
      resolveJacobRefresh = resolve;
    });

    api.fetchImportHistory.mockImplementation((slug) =>
      slug === "jacob" ? jacobRefresh : Promise.resolve([taylorImport])
    );
    api.fetchImportReview.mockResolvedValue([]);

    const { rerender } = render(
      <ImportHistoryDialog
        hideTrigger
        open
        onOpenChange={vi.fn()}
        selectedUser={{ slug: "jacob", display_name: "Jacob" }}
      />
    );

    rerender(
      <ImportHistoryDialog
        hideTrigger
        open
        onOpenChange={vi.fn()}
        selectedUser={{ slug: "taylor", display_name: "Taylor" }}
      />
    );

    expect(
      (await screen.findAllByText("Taylor import is active.")).length
    ).toBeGreaterThan(0);

    resolveJacobRefresh([jacobImport]);
    await waitFor(() => {
      expect(api.fetchImportHistory).toHaveBeenCalledWith("jacob");
    });
    expect(screen.queryByText("Jacob import is active.")).not.toBeInTheDocument();
    expect(screen.getAllByText("Taylor import is active.").length).toBeGreaterThan(0);
  });
});
