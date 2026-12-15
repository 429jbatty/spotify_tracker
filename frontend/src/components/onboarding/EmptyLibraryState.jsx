import { useId } from "react";
import { Archive, Disc3, Radio } from "lucide-react";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

export default function EmptyLibraryState({
  view = "library",
  onAddAlbum,
  onImport,
  onConnectListenBrainz,
}) {
  const historyHeadingId = useId();
  const isDiscovery = view === "discovery";

  return (
    <section className="mx-4 rounded-xl border border-dashed border-primary/35 bg-primary/5 p-4 sm:mx-6 sm:p-8">
      <h1 className="text-2xl font-semibold tracking-tight text-foreground">
        {isDiscovery ? "Turn album listens into a map of your taste." : "Your library is ready for its first album."}
      </h1>

      <div className="mt-6 grid gap-3 sm:grid-cols-2">
        <ActionCard
          icon={Disc3}
          title="Add an album now"
          label="Add your first album"
          description="Manually log an album and the date you listened."
          onClick={onAddAlbum}
          variant="default"
        />
        <ActionCard
          icon={Radio}
          title="Track future listens"
          label="Connect Spotify via ListenBrainz"
          description="Automatically log completed Spotify album listens from the time you connect."
          onClick={onConnectListenBrainz}
          className="border-primary/30 bg-primary/5"
        />
      </div>

      <section aria-labelledby={historyHeadingId} className="mt-5 rounded-lg border border-border/80 bg-muted/60 p-3 sm:p-4">
        <div className="flex items-center gap-2">
          <Archive className="size-4 text-muted-foreground" aria-hidden="true" />
          <h2 id={historyHeadingId} className="font-semibold text-foreground">Import listening history</h2>
        </div>
        <p className="mt-1 text-sm text-muted-foreground">Bring past listens into your library with a one-time import.</p>
        <div className="mt-3 grid gap-3 sm:grid-cols-2">
          <ActionCard
            label="Import Last.fm"
            description="Import album listens from your Last.fm scrobbles."
            onClick={() => onImport?.("lastfm")}
          />
          <ActionCard
            label="Upload Spotify ZIP"
            description="Import your Spotify Extended Streaming History file."
            onClick={() => onImport?.("spotify_import")}
          />
        </div>
      </section>
    </section>
  );
}

function ActionCard({ icon: Icon, title, label, description, onClick, variant = "outline", className }) {
  return (
    <div className={cn("flex min-w-0 flex-col gap-3 rounded-lg border border-border/80 bg-card p-4", className)}>
      {title && (
        <h2 className="flex items-center gap-2 font-semibold text-foreground">
          {Icon && <Icon className="size-5 shrink-0 text-primary" aria-hidden="true" />}
          {title}
        </h2>
      )}
      <p className="flex-1 text-sm leading-5 text-muted-foreground">{description}</p>
      <Button type="button" className="h-auto min-h-9 self-start whitespace-normal py-2 text-left" variant={variant} onClick={onClick}>
        {label}
      </Button>
    </div>
  );
}
