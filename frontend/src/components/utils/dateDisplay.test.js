import { describe, expect, it } from "vitest";
import { formatDisplayDate, formatReleaseDate } from "./dateDisplay";
import { getListenStats } from "./albumHelpers";

describe("precision-aware date display", () => {
  it.each([
    ["2026", "year", "2026"],
    ["2026-12", "month", "Dec 2026"],
    ["2026-12-09", "date", "Dec 9, 2026"],
    ["2026-12-09", "year", "2026"],
    ["2026-12", undefined, "Dec 2026"],
    [null, undefined, "Unknown"],
    ["bad", undefined, "Unknown"],
    ["2026-02-30", "date", "Unknown"],
    ["2026-13", "month", "Unknown"],
  ])("formats %s at %s precision", (value, precision, expected) => {
    expect(formatDisplayDate(value, precision)).toBe(expected);
  });

  it("renders an instant using the viewer's local date without time", () => {
    const value = "2026-12-09T01:30:00Z";
    expect(formatDisplayDate(value, "timestamp")).toBe(new Date(value).toLocaleDateString("en-US", {
      year: "numeric", month: "short", day: "numeric",
    }));
  });

  it.each([
    [{ release_year: 1997 }, "1997"],
    [{ release_year: 1997, release_month: 6 }, "Jun 1997"],
    [{ release_year: 1997, release_month: 6, release_day: 16 }, "Jun 16, 1997"],
    [{ release_year: 1997, release_day: 16 }, "1997"],
    [{ release_date: "1997-01-01" }, "Unknown"],
    [{ release_year: 1997, release_month: 14 }, "Unknown"],
  ])("preserves known release parts in %j", (album, expected) => {
    expect(formatReleaseDate(album)).toBe(expected);
  });

  it("keeps precision with the first and last listens after sorting", () => {
    const stats = getListenStats([
      { listened_at: "2026-12", precision: "month" },
      { listened_at: "1997", precision: "year" },
    ]);
    expect(formatDisplayDate(stats.firstListen.listened_at, stats.firstListen.precision)).toBe("1997");
    expect(formatDisplayDate(stats.lastListen.listened_at, stats.lastListen.precision)).toBe("Dec 2026");
    expect(stats.count).toBe(2);
  });
});
