import NewToYouTrend from "@/components/discovery/NewToYouTrend";
import { Badge } from "@/components/ui/badge";
import ExploreLink from "./ExploreLink";
import { DISPLAY_FONT, FEATURED_DISCOVERY_PATH } from "./splashPresentation";

// Discoveries count distinct albums. New-to-you listens include their replays.
const MONTHS = [
  { label: "Jan", newToYou: 9, catalog: 23, discoveries: 5 },
  { label: "Feb", newToYou: 7, catalog: 18, discoveries: 4 },
  { label: "Mar", newToYou: 10, catalog: 28, discoveries: 6 },
  { label: "Apr", newToYou: 14, catalog: 32, discoveries: 7 },
  { label: "May", newToYou: 17, catalog: 39, discoveries: 8 },
  { label: "Jun", newToYou: 12, catalog: 35, discoveries: 6 },
  { label: "Jul", newToYou: 8, catalog: 21, discoveries: 4 },
  { label: "Aug", newToYou: 11, catalog: 24, discoveries: 5 },
  { label: "Sep", newToYou: 12, catalog: 29, discoveries: 4 },
  { label: "Oct", newToYou: 14, catalog: 35, discoveries: 7 },
  { label: "Nov", newToYou: 14, catalog: 33, discoveries: 6 },
  { label: "Dec", newToYou: 13, catalog: 29, discoveries: 4 },
];

const totalListens = MONTHS.reduce((sum, month) => sum + month.newToYou + month.catalog, 0);
const discoveries = MONTHS.reduce((sum, month) => sum + month.discoveries, 0);
const newListens = MONTHS.reduce((sum, month) => sum + month.newToYou, 0);

function Metric({ label, value }) {
  return (
    <div className="flex flex-col-reverse justify-end gap-1 px-2 first:pl-0 last:pr-0 max-[360px]:px-1 sm:px-4 xl:px-6">
      <dt className="text-xs leading-tight text-foreground/75 sm:text-sm">{label}</dt>
      <dd className="text-2xl font-bold tracking-tight sm:text-3xl">{value}</dd>
    </div>
  );
}

function ExampleChart() {
  return (
    <figure className="min-w-0 rounded-xl border bg-card p-3 shadow-md sm:px-6 sm:py-4">
      <figcaption className="flex items-center justify-between gap-2 border-b pb-3">
        <span className="font-bold tracking-tight sm:text-xl">A year of listening</span>
        <Badge className="h-auto border-primary/15 bg-primary/10 text-primary">Example</Badge>
      </figcaption>
      <dl className="my-4 grid grid-cols-[1fr_1fr_1.3fr] divide-x sm:my-5">
        <Metric label="Album listens" value={totalListens} />
        <Metric label="Discoveries" value={discoveries} />
        <Metric label="New-to-you listening" value={`${Math.round(100 * newListens / totalListens)}%`} />
      </dl>
      <NewToYouTrend series={MONTHS} compact />
    </figure>
  );
}

export default function SplashDiscoveryPreview() {
  return (
    <section
      id="tracks"
      aria-labelledby="discovery-preview-heading"
      className="grid scroll-mt-24 items-center gap-6 rounded-2xl bg-[#f9f2e9] px-4 py-6 sm:p-8 lg:grid-cols-[0.78fr_1fr] lg:gap-9 xl:gap-12 xl:pl-12 dark:bg-primary/10"
    >
      <div className="mx-auto max-w-xl text-center lg:text-left">
        <p className="text-xs font-semibold uppercase tracking-[0.14em] text-primary sm:text-sm">Discovery</p>
        <h2
          id="discovery-preview-heading"
          className={`${DISPLAY_FONT} mt-3 text-[clamp(1.875rem,9vw,3.25rem)] leading-[1.02] font-bold tracking-tight text-balance lg:text-[clamp(2.75rem,4.4vw,3.5rem)]`}
        >
          See how your listening evolves.
        </h2>
        <p className="mt-4 text-pretty text-foreground/75 sm:text-lg sm:leading-7">
          Discover how much of your listening goes to new albums, how often you
          revisit favorites, and how those habits change over time.
        </p>
        <ExploreLink to={FEATURED_DISCOVERY_PATH}>Explore Discovery</ExploreLink>
      </div>
      <ExampleChart />
    </section>
  );
}
