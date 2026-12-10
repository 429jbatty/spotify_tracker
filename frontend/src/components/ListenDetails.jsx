import { getSourceLabel } from "./utils/sourceLabels";

function formatListenDate(value, precision) {
  if (!value) return "Unknown";

  if (precision === "year" || precision === "month") return value;
  const date = /^\d{4}-\d{2}-\d{2}$/.test(value)
    ? new Date(`${value}T00:00:00`)
    : new Date(value);
  if (Number.isNaN(date.getTime())) return value;

  return date.toLocaleDateString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
  });
}

export default function ListenDetails({ listen }) {
  const origins = listen.origins?.length ? listen.origins : ["unknown"];
  return (
    <>
      <p className="text-sm text-foreground">{formatListenDate(listen.listened_at, listen.precision)}</p>
      <p className="text-xs text-muted-foreground">{origins.map(getSourceLabel).join(" · ")}</p>
    </>
  );
}
