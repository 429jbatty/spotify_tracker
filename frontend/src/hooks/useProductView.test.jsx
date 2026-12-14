/* @vitest-environment jsdom */
import { StrictMode } from "react";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { beginGoogleSignIn } from "../services/albumApi";
import useProductView from "./useProductView";

afterEach(() => {
  cleanup();
  localStorage.clear();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("shares the anonymous landing ID with OAuth without sending full URLs", async () => {
  const request = vi.fn().mockResolvedValue({ ok: true, status: 204 });
  vi.stubGlobal("fetch", request);
  vi.spyOn(document, "referrer", "get").mockReturnValue("https://blog.example/path?token=secret");
  history.replaceState(null, "", "/?utm_source=launch&code=secret");
  renderHook(() => useProductView({ landing: true }), { wrapper: StrictMode });
  await beginGoogleSignIn();
  expect(request).toHaveBeenCalledTimes(2);
  const details = JSON.parse(request.mock.calls[0][1].body);
  expect(details).toEqual({
    visitor_id: expect.any(String), referrer_domain: "blog.example", utm_source: "launch",
  });
  expect(request.mock.calls[1][1].headers["X-Visitor-Id"]).toBe(details.visitor_id);
});

it("counts section changes once and skips unowned views", async () => {
  const request = vi.fn().mockRejectedValue(new Error("offline"));
  vi.stubGlobal("fetch", request);
  const { rerender } = renderHook((props) => useProductView(props), {
    wrapper: StrictMode, initialProps: { slug: null, section: "library" },
  });
  for (const section of ["library", "library", "connections", "library"]) {
    rerender({ slug: "mine", section });
  }
  await waitFor(() => expect(request).toHaveBeenCalledTimes(3));
  expect(request.mock.calls.map(([, options]) => JSON.parse(options.body).section))
    .toEqual(["library", "connections", "library"]);
});
