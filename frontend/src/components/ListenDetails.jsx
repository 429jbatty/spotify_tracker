import { getSourceLabel } from "./utils/sourceLabels";
import { formatDisplayDate } from "./utils/dateDisplay";

export default function ListenDetails({ listen }) {
  const origins = listen.origins?.length ? listen.origins : ["unknown"];
  return (
    <>
      <p className="text-sm text-foreground">{formatDisplayDate(listen.listened_at, listen.precision)}</p>
      <p className="text-xs text-muted-foreground">{origins.map(getSourceLabel).join(" · ")}</p>
    </>
  );
}
