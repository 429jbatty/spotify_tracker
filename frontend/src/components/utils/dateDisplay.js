/** Display only known calendar parts; timestamps use the viewer's timezone. */
export function formatDisplayDate(value, precision) {
  if (!value) return "Unknown";

  const calendar = typeof value === "string"
    ? /^(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?$/.exec(value)
    : null;
  let date;
  if (calendar) {
    const [, year, month, day] = calendar;
    const y = Number(year);
    const m = Number(month ?? 1);
    const d = Number(day ?? 1);
    date = new Date(0);
    date.setFullYear(y, m - 1, d);
    date.setHours(0, 0, 0, 0);
    if (y < 1 || date.getFullYear() !== y || date.getMonth() !== m - 1 || date.getDate() !== d) {
      return "Unknown";
    }
    // Never expand a partial calendar value even if its precision is absent.
    precision = !month ? "year" : !day ? "month" : precision;
  } else {
    if (!(value instanceof Date) && (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}T/.test(value))) {
      return "Unknown";
    }
    date = value instanceof Date ? value : new Date(value);
  }
  if (Number.isNaN(date.getTime())) return "Unknown";

  return date.toLocaleDateString("en-US", {
    year: "numeric",
    ...(precision !== "year" && { month: "short" }),
    ...(!["year", "month"].includes(precision) && { day: "numeric" }),
  });
}

export function formatReleaseDate({ release_year: year, release_month: month, release_day: day }) {
  if (!/^\d{4}$/.test(String(year))) return "Unknown";
  let value = String(year);
  if (month != null && month !== "") {
    value += `-${String(month).padStart(2, "0")}`;
    if (day != null && day !== "") value += `-${String(day).padStart(2, "0")}`;
  }
  return formatDisplayDate(value);
}
