import { formatDisplayDate } from "./utils/dateDisplay";

function AlbumListenHistory({ listenStats }) {
  if (!listenStats) return null;

  return (
    <div className="mt-3 space-y-2">
      <div className="flex justify-between text-xs text-muted-foreground">
        <span>First: {formatDisplayDate(listenStats.firstListen?.listened_at ?? listenStats.first, listenStats.firstListen?.precision)}</span>
        <span>Last: {formatDisplayDate(listenStats.lastListen?.listened_at ?? listenStats.last, listenStats.lastListen?.precision)}</span>
      </div>
    </div>
  );
}

export default AlbumListenHistory;
