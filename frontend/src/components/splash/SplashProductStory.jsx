import { ArrowUpRight } from "lucide-react";
import { Link } from "react-router-dom";

import googleIcon from "@/assets/google-g.png";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { DISPLAY_FONT, FEATURED_DISCOVERY_PATH } from "./splashPresentation";

const HISTORY_SOURCES = [
  {
    title: "Track Spotify automatically",
    description: "Sync new album listens through a free ListenBrainz account.",
  },
  {
    title: "Import Last.fm",
    description: "Turn public scrobbles into album listens.",
  },
  {
    title: "Upload Spotify history",
    description: "Import your Extended Streaming History ZIP.",
  },
  {
    title: "Log an album",
    description: "Add an album and the date you listened.",
  },
];

const BACKGROUND_COVERS = [
  { file: "titanic-rising", tilt: "-rotate-6 translate-y-[6%]" },
  { file: "bitches-brew", tilt: "-rotate-2" },
  { file: "madvillainy", tilt: "rotate-3" },
  { file: "blonde", tilt: "rotate-6 translate-y-[6%]" },
];

export default function SplashProductStory({
  onCreateProfile,
  profileSetupIncomplete = false,
}) {
  return (
    <div className="flex flex-col gap-10">
      <section className="relative overflow-hidden rounded-2xl bg-[linear-gradient(125deg,rgba(236,201,75,0.09),transparent_42%,rgba(114,160,193,0.12))]">
        <div className="absolute -left-24 -top-36 size-80 rounded-full bg-primary/5 blur-3xl" />
        <div className="absolute -bottom-40 right-0 size-96 rounded-full bg-[oklch(0.72_0.09_210/0.13)] blur-3xl" />
        <div className="relative grid items-center gap-7 px-4 py-6 sm:gap-9 sm:px-10 sm:py-12 lg:grid-cols-[0.9fr_1fr] lg:px-8 xl:gap-12 xl:px-12 xl:py-14">
          <SplashHeroCopy
            onCreateProfile={onCreateProfile}
            profileSetupIncomplete={profileSetupIncomplete}
          />
          <ListeningJournalPreview />
        </div>
      </section>

      <HistorySources />
    </div>
  );
}

function SplashHeroCopy({ onCreateProfile, profileSetupIncomplete }) {
  return (
    <div className="mx-auto flex w-full max-w-xl flex-col gap-4 text-center sm:gap-6 lg:text-left">
      <h1 className={`${DISPLAY_FONT} text-[clamp(2.5rem,13.5vw,4.75rem)] leading-[0.93] font-bold tracking-tight lg:text-[clamp(4rem,7vw,5.625rem)]`}>
        Your life in <span className="block text-primary">albums.</span>
      </h1>
      <p className="text-base leading-6 text-pretty text-foreground/75 sm:text-lg sm:leading-7 xl:text-xl xl:leading-8">
        Track the albums you finish, rediscover forgotten favorites, and see how
        your listening habits evolve over time.
      </p>

      <div className="flex flex-col justify-center gap-2 sm:flex-row sm:flex-wrap sm:gap-3 lg:justify-start xl:mt-1 xl:gap-4">
        {onCreateProfile && (
          <Button
            type="button"
            size="lg"
            aria-description={profileSetupIncomplete ? undefined : "Continue with Google"}
            className="h-11 gap-2 rounded-lg px-4 text-base font-semibold sm:h-12 xl:px-5 xl:text-lg"
            onClick={onCreateProfile}
          >
            {profileSetupIncomplete ? "Finish profile setup" : (
              <>
                <img src={googleIcon} alt="" className="size-6 rounded-full bg-white object-contain p-1" />
                Start for free
              </>
            )}
          </Button>
        )}
        <Button
          asChild
          size="lg"
          variant="outline"
          className="h-11 rounded-lg border-input px-4 text-base sm:h-12 xl:px-5 xl:text-lg"
        >
          <Link to={FEATURED_DISCOVERY_PATH}>
            Explore a real profile
            <ArrowUpRight aria-hidden="true" className="size-4" />
          </Link>
        </Button>
      </div>
    </div>
  );
}

function ListeningJournalPreview() {
  return (
    <div className="@container mx-auto w-full max-w-xl">
      <div aria-hidden="true" className="flex justify-center">
        {BACKGROUND_COVERS.map(({ file, tilt }) => (
          <img
            key={file}
            src={`/splash-artwork/${file}.jpg`}
            alt=""
            className={`aspect-square w-[24%] -ml-[2%] rounded-md border border-white/70 object-cover shadow-md first:ml-0 ${tilt}`}
          />
        ))}
      </div>

      <article className="relative -mt-[4%] rounded-xl border border-border bg-card p-3.5 shadow-lg @md:p-5">
        <div className="flex items-center justify-between border-b pb-3">
          <p className="text-base font-semibold tracking-tight text-primary @md:text-xl">Album record</p>
          <Badge className="h-auto border-primary/15 bg-primary/10 text-primary">Example</Badge>
        </div>

        <div className="my-4 grid grid-cols-[32%_1fr] items-center gap-3 @md:my-5 @md:grid-cols-[29%_1fr] @md:gap-x-5">
          <img
            src="/splash-artwork/homogenic.jpg"
            alt="Homogenic by Björk"
            className="aspect-square w-full rounded-lg object-cover shadow-md @md:row-span-2"
          />
          <div className="@md:self-end">
            <h2 className="text-xl font-bold tracking-tight @md:text-3xl">Homogenic</h2>
            <p className="text-foreground/75 @md:text-lg">Björk</p>
            <p className="mt-1 text-xs text-foreground/80 @min-[18rem]:text-sm @md:mt-2 @md:text-base">
              3 listens <span className="mx-1">·</span> 9/10 rating
            </p>
          </div>
          <div className="col-span-full flex flex-wrap justify-between gap-1 text-xs text-foreground/75 @min-[18rem]:text-sm @md:col-span-1 @md:justify-start @md:gap-x-4 @md:self-start @lg:text-base">
            <span>First <time dateTime="2024-06-08">Jun 8, 2024</time></span>
            <span>Last <time dateTime="2026-08-15">Aug 15, 2026</time></span>
          </div>
        </div>

        <blockquote className="rounded-lg border bg-muted/70 px-3 py-2.5 text-sm leading-relaxed text-pretty text-foreground/80 @md:px-4 @md:py-3 @lg:text-lg">
          The production opens up more every time I return.
        </blockquote>
      </article>
    </div>
  );
}

function HistorySources() {
  return (
    <section id="how-it-works" className="scroll-mt-24">
      <p className="text-xs font-semibold uppercase tracking-[0.14em] text-primary">How it works</p>
      <h2 className="mt-2 text-[clamp(1.625rem,8vw,1.875rem)] font-bold tracking-tight sm:text-4xl">
        Choose how to start.
      </h2>
      <div className="mt-6 grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        {HISTORY_SOURCES.map(({ title, description }) => (
          <article key={title} className="rounded-lg border border-input bg-card p-4 shadow-xs lg:px-3 xl:p-5">
            <h3 className="font-bold tracking-tight lg:max-xl:tracking-[-0.04em] xl:text-lg">{title}</h3>
            <p className="mt-1 text-sm text-pretty text-foreground/75 xl:text-base">{description}</p>
          </article>
        ))}
      </div>
    </section>
  );
}
