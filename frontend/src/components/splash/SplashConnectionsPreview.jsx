import { ArrowRight } from "lucide-react";
import ExploreLink from "./ExploreLink";
import { DISPLAY_FONT, FEATURED_CONNECTIONS_PATH } from "./splashPresentation";

const CONNECTION_ALBUMS = [
  {
    artist: "Taylor Swift",
    name: "Midnights",
    cover: "/splash-artwork/midnights.jpg",
  },
  {
    artist: "Kendrick Lamar",
    name: "To Pimp a Butterfly",
    cover: "/splash-artwork/to-pimp-a-butterfly.jpg",
  },
  {
    artist: "Nas",
    name: "Illmatic",
    cover: "/splash-artwork/illmatic.jpg",
  },
];

export default function SplashConnectionsPreview() {
  return (
    <section
      id="connections"
      aria-labelledby="connections-heading"
      className="grid scroll-mt-24 items-center gap-6 rounded-2xl border border-primary/20 bg-[linear-gradient(110deg,rgba(236,201,75,0.12),transparent_50%)] px-4 py-6 sm:p-8 lg:grid-cols-[0.78fr_1fr] lg:gap-9 xl:gap-12 xl:pl-12"
    >
      <div className="text-center lg:text-left">
        <h2
          id="connections-heading"
          className={`${DISPLAY_FONT} text-3xl leading-[1.05] font-bold tracking-tight text-balance sm:text-4xl xl:text-[2.625rem]`}
        >
          Explore hidden connections
        </h2>
        <p className="mt-3 text-pretty text-foreground/75 sm:text-lg sm:leading-7">
          Follow the people linking albums across your library.
        </p>
        <ExploreLink to={FEATURED_CONNECTIONS_PATH}>Explore Connections</ExploreLink>
      </div>

      <div className="grid grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)_auto_minmax(0,1fr)] items-start gap-1 sm:gap-3">
        <ConnectionAlbum album={CONNECTION_ALBUMS[0]} />
        <ConnectionContributor name="Sounwave" role="writer · producer" />
        <ConnectionAlbum album={CONNECTION_ALBUMS[1]} featured />
        <ConnectionContributor name="Pete Rock" role="performer · producer" />
        <ConnectionAlbum album={CONNECTION_ALBUMS[2]} />
      </div>
    </section>
  );
}

function ConnectionAlbum({ album, featured = false }) {
  return (
    <div className="min-w-0 text-center">
      <img
        src={album.cover}
        alt={`${album.name} by ${album.artist}`}
        className={`mx-auto aspect-square w-full max-w-16 rounded-md border object-cover shadow-sm sm:max-w-24 xl:max-w-28 ${
          featured ? "border-primary/50 ring-2 ring-primary/10" : "border-border/80"
        }`}
      />
      <p className="mt-2 -mx-3 text-[11px] leading-tight font-semibold text-balance text-foreground sm:-mx-2 sm:text-sm">
        {album.name}
      </p>
      <p className="mt-0.5 -mx-3 text-[10px] leading-tight text-muted-foreground sm:-mx-2 sm:text-xs">
        {album.artist}
      </p>
    </div>
  );
}

function ConnectionContributor({ name, role }) {
  return (
    <div className="flex h-14 max-[360px]:h-11 flex-col items-center justify-center sm:h-24 xl:h-28">
      <ArrowRight
        aria-hidden="true"
        className="size-5 text-primary/75 sm:size-6"
        strokeWidth={1.5}
      />
      <span className="my-1 whitespace-nowrap rounded-full border border-primary/25 bg-primary/10 px-1 py-0.5 text-[9px] font-semibold text-primary sm:px-2 sm:text-xs">
        {name}
      </span>
      <span className="hidden text-[11px] text-muted-foreground sm:block">{role}</span>
    </div>
  );
}
