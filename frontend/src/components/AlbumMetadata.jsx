import AlbumInfoRow from "./AlbumInfoRow";
import { getSourceLabel } from "./utils/sourceLabels";
import { formatReleaseDate } from "./utils/dateDisplay";

function AlbumMetadata({ album }) {
  return (
    <div className="space-y-3">
      <AlbumInfoRow label="Release" value={formatReleaseDate(album)} color="primary" />
      <AlbumInfoRow label="Label" value={album.label} color="muted" />
      <AlbumInfoRow
        label="Source"
        value={getSourceLabel(album.entry_source || album.source)}
        color="accent"
      />
    </div>
  );
}

export default AlbumMetadata;
