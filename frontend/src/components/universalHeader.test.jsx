/* @vitest-environment jsdom */

import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import UniversalHeader from "./universalHeader";

const { syncSpotifyNow, toast } = vi.hoisted(() => ({ syncSpotifyNow: vi.fn(), toast: vi.fn() }));
vi.mock("../services/albumApi", () => ({
  disconnectSpotify: vi.fn(),
  spotifyConnectUrl: vi.fn(),
  syncSpotifyNow,
}));
vi.mock("./AlbumCreateDialog", () => ({ default: () => null }));
vi.mock("@/hooks/use-toast", () => ({ useToast: () => ({ toast }) }));

afterEach(cleanup);

describe("UniversalHeader", () => {
  it("reports pending album matches and refreshes the profile after sync", async () => {
    const user = userEvent.setup();
    const onDataChanged = vi.fn();
    syncSpotifyNow.mockResolvedValue({ deferred_completions: 1 });

    render(
      <MemoryRouter>
        <UniversalHeader
          view="discovery"
          albums={[]}
          onDataChanged={onDataChanged}
          selectedUser={{ slug: "listener", display_name: "Listener" }}
          isOwner
          spotifyStatus={{ connected: true, spotify_sync_eligible: true }}
        />
      </MemoryRouter>
    );

    await user.click(screen.getByRole("button", { name: "Open profile tools" }));
    await user.click(await screen.findByText("Sync Spotify"));

    await waitFor(() => expect(toast).toHaveBeenCalledWith({
      title: "Sync Complete",
      description: "1 album listen is waiting for a match and will be retried on the next sync.",
    }));
    expect(onDataChanged).toHaveBeenCalledOnce();
    expect(syncSpotifyNow).toHaveBeenCalledWith("listener");
  });

  it("disables sync and keeps disconnect available for an ineligible connection", async () => {
    const user = userEvent.setup();

    render(
      <MemoryRouter>
        <UniversalHeader
          view="discovery"
          albums={[]}
          selectedUser={{ slug: "listener", display_name: "Listener" }}
          isOwner
          spotifyStatus={{ connected: true, spotify_sync_eligible: false }}
        />
      </MemoryRouter>
    );

    await user.click(screen.getByRole("button", { name: "Open profile tools" }));

    expect(await screen.findByText("Sync Spotify")).toHaveAttribute("data-disabled");
    expect(screen.getByText("Disconnect Spotify")).not.toHaveAttribute("data-disabled");
  });

  it("keeps Connect Spotify visible but disabled without sync access", async () => {
    const user = userEvent.setup();

    render(
      <MemoryRouter>
        <UniversalHeader
          view="discovery"
          albums={[]}
          onDataChanged={vi.fn()}
          selectedUser={{ slug: "listener", display_name: "Listener" }}
          isOwner
          spotifyStatus={{ connected: false, spotify_sync_eligible: false }}
          onSwitchUser={vi.fn()}
        />
      </MemoryRouter>
    );

    await user.click(screen.getByRole("button", { name: "Open profile tools" }));

    expect(await screen.findByText("Connect Spotify")).toHaveAttribute(
      "data-disabled"
    );
  });
});
