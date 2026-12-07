// Date-only legacy records denote a calendar date, not midnight UTC.
export function parseListenDate(value) {
  if (typeof value === "string" && /^\d{4}(?:-\d{2})?(?:-\d{2})?$/.test(value)) {
    const [year, month = 1, day = 1] = value.split("-").map(Number);
    return new Date(year, month - 1, day);
  }
  return new Date(value);
}

export function getListenStats(history = []) {
  if (!history.length) return null;

  const dates = history.map(parseListenDate).sort((a, b) => a - b);

  return {
    count: dates.length,
    first: dates[0],
    last: dates[dates.length - 1],
  };
}

export function formatDate(date) {
  if (!date) return null;

  return date.toLocaleDateString("en-US", {
    month: "short",
    year: "numeric",
  });
}

export function buildSparkline(history = [], buckets = 12) {
  if (history.length < 3) return Array(buckets).fill(0);

  const dates = history.map(parseListenDate).sort((a, b) => a - b);
  const start = dates[0].getTime();
  const end = dates[dates.length - 1].getTime();
  const span = end - start || 1;

  const counts = Array(buckets).fill(0);

  for (const date of dates) {
    const position = Math.floor(
      ((date.getTime() - start) / span) * (buckets - 1)
    );
    counts[position]++;
  }

  return counts;
}