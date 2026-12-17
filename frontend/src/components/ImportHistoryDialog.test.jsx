/* @vitest-environment jsdom */

import "@testing-library/jest-dom/vitest";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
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
  vi.useRealTimers();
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
  it("separates the Last.fm sample from the full count and invalidates a changed username", async () => {
    api.fetchImportHistory.mockResolvedValue([]);
    api.previewImport.mockResolvedValue({ summary: { reported_total: 7874, preview_rows: 1000 } });
    const user = userEvent.setup();
    render(<DialogHarness />);
    const input = screen.getByLabelText("Last.fm username");
    await user.type(input, "demo");
    await user.click(screen.getByRole("button", { name: "Preview" }));
    expect(await screen.findByText(/Preview checked 1,000 Last.fm records/)).toBeInTheDocument();
    expect(screen.getByText("7,874")).toBeInTheDocument();
    expect(screen.queryByText(/album sessions/i)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Start import" })).toBeEnabled();
    await user.type(input, "2");
    expect(screen.queryByRole("button", { name: "Start import" })).not.toBeInTheDocument();
  });

  it("does not offer an empty sample for import when Last.fm omits the total", async () => {
    api.fetchImportHistory.mockResolvedValue([]);
    api.previewImport.mockResolvedValue({ summary: { preview_rows: 0, reported_total: null } });
    const user = userEvent.setup();
    render(<DialogHarness />);
    await user.type(screen.getByLabelText("Last.fm username"), "demo");
    await user.click(screen.getByRole("button", { name: "Preview" }));
    expect(await screen.findByText("No scrobbles found")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Start import" })).toBeDisabled();
  });

  it("explains automatic retry when a saved import has delayed lookups", async () => {
    api.fetchImportHistory.mockResolvedValue([{ id: 20, source: "lastfm", status: "completed",
      summary: { new_event_rows: 7874, derived_album_listens: 0,
        matching: { ready: 2304, waiting: 5469, resolved: 101, provider_delayed: true } } }]);
    api.fetchImportReview.mockResolvedValue([]);
    render(<DialogHarness />);
    expect(await screen.findByRole("status")).toHaveTextContent("0 album listens counted so far");
    expect(screen.getByRole("status")).toHaveTextContent(/MusicBrainz.*retry automatically/);
  });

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
  it("keeps polling completed matching work and refreshes results only when they change", async () => {
    const receipt = (matching) => ({ ...activeSpotifyImport(), status: "completed", summary: {
      ...activeSpotifyImport().summary, matching,
    } });
    const pending = receipt({ resolved: 0, ready: 4, waiting: 0, parked: 0, review: 0 });
    const done = receipt({ resolved: 3, ready: 0, waiting: 0, parked: 0, review: 1 });
    api.fetchImportHistory.mockResolvedValueOnce([pending]).mockResolvedValueOnce([pending]).mockResolvedValue([done]);
    api.fetchImportReview.mockResolvedValue([]);
    const onDataChanged = vi.fn();
    vi.useFakeTimers();
    await act(async () => { render(<ImportHistoryDialog hideTrigger open onOpenChange={vi.fn()} onDataChanged={onDataChanged}
      selectedUser={{ slug: "jacob", display_name: "Jacob" }} />); });
    expect(api.fetchImportReview).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(onDataChanged).not.toHaveBeenCalled();
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(onDataChanged).toHaveBeenCalledTimes(1);
    expect(api.fetchImportReview).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(120000); });
    expect(api.fetchImportHistory).toHaveBeenCalledTimes(3);
  });

  it("retries a failed library refresh even if the final receipt no longer changes", async () => {
    const pending = activeSpotifyImport();
    const done = { ...pending, status: "completed", summary: { ...pending.summary, derived_album_listens: 1 } };
    api.fetchImportHistory.mockResolvedValueOnce([pending]).mockResolvedValue([done]);
    api.fetchImportReview.mockResolvedValue([]);
    const onDataChanged = vi.fn().mockRejectedValueOnce(new Error("Library unavailable")).mockResolvedValue(null);
    vi.useFakeTimers();
    await act(async () => { render(<ImportHistoryDialog hideTrigger open onDataChanged={onDataChanged}
      selectedUser={{ slug: "jacob", display_name: "Jacob" }} />); });
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(screen.getByText("Library unavailable")).toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(onDataChanged).toHaveBeenCalledTimes(2);
    expect(screen.queryByText("Library unavailable")).not.toBeInTheDocument();
  });

  it("ignores a late matching poll after changing profiles", async () => {
    const pending = { ...activeSpotifyImport(), status: "completed", summary: {
      ...activeSpotifyImport().summary, matching: { resolved: 0, ready: 2, waiting: 0, parked: 0, review: 0 },
    } };
    let resolvePoll;
    api.fetchImportHistory.mockImplementation((slug) => slug === "taylor" ? Promise.resolve([]) :
      api.fetchImportHistory.mock.calls.filter(([name]) => name === "jacob").length === 1
        ? Promise.resolve([pending]) : new Promise((resolve) => { resolvePoll = resolve; }));
    api.fetchImportReview.mockResolvedValue([]);
    const onDataChanged = vi.fn();
    vi.useFakeTimers();
    let rerender;
    await act(async () => { ({ rerender } = render(<ImportHistoryDialog hideTrigger open onOpenChange={vi.fn()} onDataChanged={onDataChanged}
      selectedUser={{ slug: "jacob", display_name: "Jacob" }} />)); });
    expect(api.fetchImportReview).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(resolvePoll).toBeTypeOf("function");
    rerender(<ImportHistoryDialog hideTrigger open onOpenChange={vi.fn()} onDataChanged={onDataChanged}
      selectedUser={{ slug: "taylor", display_name: "Taylor" }} />);
    await act(async () => { resolvePoll([{ ...pending, summary: { ...pending.summary,
      matching: { resolved: 2, ready: 0, waiting: 0, parked: 0, review: 0 } } }]); });
    expect(onDataChanged).not.toHaveBeenCalled();
    expect(screen.queryByText("Spotify history")).not.toBeInTheDocument();
  });

  it("loads newly reported conflicts when matching finishes", async () => {
    const pending = { ...activeSpotifyImport(), status: "completed", summary: {
      ...activeSpotifyImport().summary, matching: { resolved: 0, ready: 1, waiting: 0, parked: 0, review: 0 },
    } };
    const done = { ...pending, summary: { ...pending.summary,
      matching: { resolved: 0, ready: 0, waiting: 0, parked: 0, review: 1 } } };
    let resolveReviews;
    api.fetchImportHistory.mockResolvedValueOnce([pending]).mockResolvedValue([done]);
    api.fetchImportReview.mockResolvedValueOnce([]).mockImplementation(() => new Promise((resolve) => { resolveReviews = resolve; }));
    vi.useFakeTimers();
    await act(async () => { render(<DialogHarness />); });
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(resolveReviews).toBeTypeOf("function");
    await act(async () => { resolveReviews([{ event_id: 71, listened_at: "2025-10-09T08:53:20+00:00",
      precision: "timestamp", artist: "Artist", album: "Album", title: "Track", reason: "legacy_overlap" }]); });
    expect(screen.getByRole("button", { name: "Dismiss conflict" })).toBeInTheDocument();
  });

});
