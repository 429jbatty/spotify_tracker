import ListenDetails from "./ListenDetails";
import { formatDisplayDate } from "./utils/dateDisplay";

function AlbumListenHistory({ listenStats, listens = [] }) {
  if (!listenStats) return null;

  return (
    <div className="mt-3 space-y-2">
      <div className="flex justify-between text-xs text-muted-foreground">
        <span>First: {formatDisplayDate(listenStats.firstListen?.listened_at ?? listenStats.first, listenStats.firstListen?.precision)}</span>
        <span>Last: {formatDisplayDate(listenStats.lastListen?.listened_at ?? listenStats.last, listenStats.lastListen?.precision)}</span>
      </div>
      {listens.length > 0 && (
        <div className="divide-y divide-border/70 rounded-md border border-border/70 bg-background/70">
          {[...listens].reverse().map((listen) => (
            <div key={listen.id} className="px-3 py-2">
              <ListenDetails listen={listen} />
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export default AlbumListenHistory;
