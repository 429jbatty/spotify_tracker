/* @vitest-environment jsdom */
import "@testing-library/jest-dom/vitest";
import { useState } from "react";
import { act, cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import ListenBrainzConnectDialog from "./ListenBrainzConnectDialog";

afterEach(cleanup);
function Setup({ profile = "owner", connect }) {
  const [open, setOpen] = useState(true);
  return <><button onClick={() => setOpen(true)}>Open setup</button>
    <ListenBrainzConnectDialog key={profile} open={open} onOpenChange={setOpen} onConnect={connect} />
  </>;
}
it("clears the token on close and profile changes", async () => {
  const user = userEvent.setup(); const connect = vi.fn();
  const { rerender } = render(<Setup connect={connect} />);
  await user.type(screen.getByLabelText("ListenBrainz user token"), "proof");
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  await user.click(screen.getByRole("button", { name: "Open setup" }));
  expect(screen.getByLabelText("ListenBrainz user token")).toHaveValue("");
  await user.type(screen.getByLabelText("ListenBrainz user token"), "proof");
  rerender(<Setup profile="other" connect={connect} />);
  expect(screen.getByLabelText("ListenBrainz user token")).toHaveValue("");
  expect(connect).not.toHaveBeenCalled();
});
it("shows sanitized validation errors inline and prevents duplicate/pending dismissal", async () => {
  let resolve;
  const connect = vi.fn().mockReturnValue(new Promise((done) => { resolve = done; }));
  const user = userEvent.setup(); render(<Setup connect={connect} />);
  await user.type(screen.getByLabelText("ListenBrainz user token"), "proof");
  await user.click(screen.getByRole("button", { name: "Verify and connect" }));
  expect(screen.getByRole("button", { name: "Verifying…" })).toBeDisabled();
  await user.keyboard("{Escape}");
  expect(screen.getByRole("dialog")).toBeVisible();
  expect(connect).toHaveBeenCalledTimes(1);
  await act(async () => resolve({ ok: false, error: "ListenBrainz did not accept the token." }));
  expect(screen.getByRole("alert")).toHaveTextContent("did not accept");
  expect(screen.getByLabelText("ListenBrainz user token")).toHaveAttribute("aria-invalid", "true");
});
