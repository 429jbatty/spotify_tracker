import AlbumInfoRow from "./AlbumInfoRow";
import { formatReleaseDate } from "./utils/dateDisplay";

function AlbumMetadata({ album }) {
  return (
    <div className="space-y-3">
      <AlbumInfoRow label="Release" value={formatReleaseDate(album)} color="primary" />
      <AlbumInfoRow label="Label" value={album.label} color="muted" />
    </div>
  );
}

export default AlbumMetadata;
