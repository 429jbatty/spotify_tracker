/* @vitest-environment jsdom */

import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import SplashPage from "./SplashPage";
import { fetchCurrentAccount, fetchSplashData } from "@/services/albumApi";

// jsdom has no canvas context. Keep the chart's accessible output for the preview.
vi.mock("react-chartjs-2", () => ({
  Bar: (props) => (
    <canvas
      role={props.role}
      aria-label={props["aria-label"]}
      aria-description={props["aria-description"]}
    />
  ),
}));

vi.mock("@/services/albumApi", () => ({
  fetchCurrentAccount: vi.fn(),
  fetchSplashData: vi.fn(),
  signOut: vi.fn(),
}));

function renderSplash(page) {
  return render(page, { wrapper: MemoryRouter });
}

afterEach(() => cleanup());

describe("SplashPage", () => {
  it("explains the product and the ways to add listening history", async () => {
    fetchSplashData.mockResolvedValue({ featured_users: [], recent_activity: [] });
    fetchCurrentAccount.mockRejectedValue(new Error("No active session"));

    renderSplash(
      <SplashPage
        onCreateProfile={vi.fn()}
        onOpenProfile={vi.fn()}
        onLogin={vi.fn()}
      />,
    );

    expect(
      screen.getByRole("heading", { name: "Your life in albums." }),
    ).toBeInTheDocument();
    const start = await screen.findByRole("button", { name: "Start for free" });
    expect(start).toHaveAccessibleDescription("Continue with Google");
    expect(screen.queryByText(/Continue with Google/)).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Explore a real profile" })).toHaveAttribute(
      "href", "/jacob/discovery",
    );
    expect(screen.getByRole("link", { name: "Explore Connections" })).toHaveAttribute(
      "href", "/jacob/connections",
    );
    const options = screen.getByRole("heading", { name: "Choose how to start." }).closest("section");
    const cards = within(options).getAllByRole("article");
    expect(cards.map((card) => within(card).getByRole("heading").textContent)).toEqual([
      "Track Spotify automatically",
      "Import Last.fm",
      "Upload Spotify history",
      "Log an album",
    ]);
    expect(cards[0]).toHaveTextContent("Sync new album listens through a free ListenBrainz account.");
    expect(within(options).queryByText(/invite only/i)).not.toBeInTheDocument();
  });

  it("shows a year of example analytics even without public activity", async () => {
    fetchSplashData.mockResolvedValue({ featured_users: [], recent_activity: [] });
    fetchCurrentAccount.mockResolvedValue(null);
    renderSplash(<SplashPage />);

    const preview = within(await screen.findByRole("region", { name: "See how your listening evolves." }));
    const example = preview.getByRole("figure");
    expect(example).toHaveTextContent("Example");
    const metrics = within(example).getAllByRole("term").map((term) => [
      term.textContent,
      term.nextElementSibling.textContent,
    ]);
    expect(metrics).toEqual([
      ["Album listens", "487"],
      ["Discoveries", "66"],
      ["New-to-you listening", "29%"],
    ]);
    const chart = preview.getByRole("img", { name: /New-to-you listening/ });
    expect(chart).toHaveAccessibleDescription(/Jan .*Dec /);
    expect(chart.getAttribute("aria-description").split(". ")).toHaveLength(12);
    expect(preview.getByRole("link", { name: "Explore Discovery" })).toHaveAttribute(
      "href", screen.getByRole("link", { name: "Explore a real profile" }).getAttribute("href"),
    );
  });

  it("shows only the six most recent listens in the order returned by the splash API", async () => {
    const activity = Array.from({ length: 8 }, (_, index) => ({
      listen_id: 8 - index,
      album_title: `Record ${8 - index}`,
      artist_name: "Artist",
      user_display_name: "Listener",
      profile_url: "/listener",
      timestamp: `2026-12-0${8 - index}T12:00:00Z`,
    }));
    fetchSplashData.mockResolvedValue({ featured_users: [], recent_activity: activity });
    fetchCurrentAccount.mockResolvedValue(null);
    renderSplash(<SplashPage />);

    const section = screen.getByRole("heading", { name: "Recently on Albumary" }).closest("section");
    expect(await within(section).findByText("Latest 6 listens")).toBeInTheDocument();
    const rows = within(section).getAllByRole("link");
    expect(rows).toHaveLength(6);
    expect(rows[0]).toHaveTextContent("Record 8");
    expect(rows[5]).toHaveTextContent("Record 3");
  });

  it("opens and dismisses footer information without leaving the splash page", async () => {
    const user = userEvent.setup();
    fetchSplashData.mockResolvedValue({ featured_users: [], recent_activity: [] });
    fetchCurrentAccount.mockResolvedValue(null);
    renderSplash(<SplashPage />);

    const footer = within(screen.getByRole("contentinfo"));
    for (const label of ["Privacy", "Terms", "Contact", "FAQ"]) {
      const link = footer.getByRole("link", { name: label });
      await user.click(link);
      const dialog = await screen.findByRole("dialog");
      if (label === "Contact") {
        expect(within(dialog).getByRole("link")).toHaveAttribute(
          "href", "https://github.com/429jbatty/spotify_tracker/issues",
        );
      }
      await user.keyboard("{Escape}");
      await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
      await waitFor(() => expect(link).toHaveFocus());
    }
  });

  it("hides profile creation for an account that already owns a profile", async () => {
    fetchSplashData.mockResolvedValue({ featured_users: [], recent_activity: [] });
    fetchCurrentAccount.mockResolvedValue({
      email: "person@example.com",
      profiles: [{ slug: "jacob", display_name: "Jacob" }],
    });

    renderSplash(
      <SplashPage
        onCreateProfile={vi.fn()}
        onOpenProfile={vi.fn()}
        onLogin={vi.fn()}
      />
    );

    await screen.findByRole("button", { name: "Open your profile" });

    expect(screen.queryByRole("button", { name: "Create profile" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Start for free" })).not.toBeInTheDocument();
  });

  it("keeps an owned profile reachable even when it is not in public browse results", async () => {
    const user = userEvent.setup();
    const onOpenProfile = vi.fn();
    fetchSplashData.mockResolvedValue({ featured_users: [], recent_activity: [] });
    fetchCurrentAccount.mockResolvedValue({
      email: "person@example.com",
      profiles: [{ slug: "private-listener", display_name: "Private Listener" }],
    });

    renderSplash(<SplashPage onCreateProfile={vi.fn()} onOpenProfile={onOpenProfile} onLogin={vi.fn()} />);

    await user.click(await screen.findByRole("button", { name: "Open your profile" }));
    expect(onOpenProfile).toHaveBeenCalledWith("private-listener");
  });

  it.each(["Create profile", "Start for free"])("starts Google sign-in from %s for a visitor", async (name) => {
    const user = userEvent.setup();
    const onStartProfileCreation = vi.fn();
    fetchSplashData.mockResolvedValue({ featured_users: [], recent_activity: [] });
    fetchCurrentAccount.mockRejectedValue(new Error("No active session"));

    renderSplash(
      <SplashPage
        onCreateProfile={vi.fn()}
        onOpenProfile={vi.fn()}
        onLogin={vi.fn()}
        onStartProfileCreation={onStartProfileCreation}
      />
    );

    const createProfileButton = await screen.findByRole("button", { name });
    await user.click(createProfileButton);

    expect(onStartProfileCreation).toHaveBeenCalledOnce();
  });

  it("keeps a persistent setup action for a signed-in account without a profile", async () => {
    fetchSplashData.mockResolvedValue({ featured_users: [], recent_activity: [] });
    fetchCurrentAccount.mockResolvedValue({
      email: "person@example.com",
      profiles: [],
    });

    renderSplash(
      <SplashPage
        onCreateProfile={vi.fn()}
        onOpenProfile={vi.fn()}
        onLogin={vi.fn()}
      />
    );

    expect(await screen.findByRole("button", { name: "Choose profile name" })).toBeInTheDocument();
    expect(screen.queryByText(/Continue with Google/)).not.toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "Finish setting up your profile" }),
    ).toBeInTheDocument();

    const finish = screen.getByRole("button", { name: "Finish profile setup" });
    expect(finish).not.toHaveAccessibleDescription("Continue with Google");
    await userEvent.setup().click(finish);
    expect(screen.getByLabelText("Profile name")).toBeInTheDocument();
  });

  it("clears the incomplete-setup state after profile creation", async () => {
    const user = userEvent.setup();
    const onCreateProfile = vi.fn().mockResolvedValue({
      slug: "new-listener",
      display_name: "New Listener",
    });
    fetchSplashData.mockResolvedValue({ featured_users: [], recent_activity: [] });
    fetchCurrentAccount.mockResolvedValue({
      email: "person@example.com",
      profiles: [],
    });

    renderSplash(
      <SplashPage
        onCreateProfile={onCreateProfile}
        onOpenProfile={vi.fn()}
        onLogin={vi.fn()}
      />,
    );

    await user.click(await screen.findByRole("button", { name: "Choose profile name" }));
    await user.type(screen.getByLabelText("Profile name"), "New Listener");
    await user.click(screen.getByRole("button", { name: "Create profile" }));

    await waitFor(() => {
      expect(onCreateProfile).toHaveBeenCalledWith({
        slug: "new-listener",
        display_name: "New Listener",
      });
    });
    expect(
      screen.queryByRole("heading", { name: "Finish setting up your profile" }),
    ).not.toBeInTheDocument();
  });

  it("shows a retryable message when Google sign-in is cancelled", async () => {
    const user = userEvent.setup();
    const onStartProfileCreation = vi.fn();
    fetchSplashData.mockResolvedValue({ featured_users: [], recent_activity: [] });
    fetchCurrentAccount.mockRejectedValue(new Error("No active session"));

    renderSplash(
      <SplashPage
        onCreateProfile={vi.fn()}
        onOpenProfile={vi.fn()}
        onLogin={vi.fn()}
        onStartProfileCreation={onStartProfileCreation}
        authError="cancelled"
      />,
    );

    expect(await screen.findByRole("alert")).toHaveTextContent("Google sign-in was cancelled");
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(onStartProfileCreation).toHaveBeenCalledOnce();
  });

  it("explains an identity conflict without offering another sign-in attempt", async () => {
    fetchSplashData.mockResolvedValue({ featured_users: [], recent_activity: [] });
    fetchCurrentAccount.mockRejectedValue(new Error("No active session"));

    renderSplash(
      <SplashPage
        onCreateProfile={vi.fn()}
        onOpenProfile={vi.fn()}
        onLogin={vi.fn()}
        authError="identity_conflict"
      />,
    );

    expect(await screen.findByRole("alert")).toHaveTextContent("already linked to a different Google identity");
    expect(screen.queryByRole("button", { name: "Try again" })).not.toBeInTheDocument();
  });
});
