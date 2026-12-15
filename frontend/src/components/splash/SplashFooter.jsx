import { ArrowUp } from "lucide-react";
import { Link, useLocation, useNavigate } from "react-router-dom";

import { Dialog, DialogContent, DialogTitle, DialogTrigger } from "@/components/ui/dialog";

const FOOTER_TOPICS = [
  {
    label: "Privacy",
    title: "Privacy overview",
    sections: [
      ["Your account", "Albumary uses your Google account ID and email to sign you in and connect you to your profile."],
      ["Your library", "Your profile name, album listens, dates, ratings, tags and notes can appear publicly. Recent listens may also appear on the home page."],
      ["Listening history", "When you import history or connect a listening service, Albumary stores listening events to identify completed albums and build your library."],
      [
        "Usage analytics",
        "Albumary stores a random ID in your browser to measure landing page visits and how people find the site, such as through a campaign or referring website. If you sign up, Albumary can link those visits to your account. Albumary also records usage events such as profile creation, visits to your own profile sections, imports, service connections, and listens added to your library to understand how people use the app.",
      ],
    ],
  },
  {
    label: "Terms",
    title: "Using Albumary",
    sections: [
      ["Your profile", "Use your own account and only import listening history you have permission to use."],
      ["Shared content", "Keep personal details out of public notes and tags. Respect other listeners and the rights of artists and contributors."],
      ["Listening records", "Albumary matches listening activity to albums using music metadata. You can review your library and correct mistakes."],
    ],
  },
  {
    label: "Contact",
    title: "Contact Albumary",
    sections: [
      ["Questions, feedback or bugs", "You can reach the project on GitHub. Issues are public, so leave out your email address, sign-in details and listening history files."],
    ],
    link: { href: "https://github.com/429jbatty/spotify_tracker/issues", text: "Visit GitHub Issues" },
  },
  {
    label: "FAQ",
    title: "Frequently asked questions",
    sections: [
      ["Do I need Spotify?", "No. You can log an album and its listening date yourself or import public Last.fm scrobbles."],
      ["What counts as a discovery?", "An album is a discovery the first time you listen to it in full. Each album counts once, even if you play it again."],
      ["What does new-to-you listening mean?", "It’s the share of listens that went to albums you first heard during the selected period. Replays of those albums count too."],
    ],
  },
];

function FooterLink({ topic }) {
  const { pathname, search, hash, state } = useLocation();
  const navigate = useNavigate();
  const target = `#${topic.label.toLowerCase()}`;

  return (
    <Dialog
      open={hash === target}
      onOpenChange={(open) => {
        if (open) return;
        if (state?.fromFooter) navigate(-1);
        else navigate({ pathname, search }, { replace: true });
      }}
    >
      <DialogTrigger asChild>
        <Link
          to={{ pathname, search, hash: target }}
          state={{ fromFooter: true }}
          className="inline-flex min-h-11 items-center rounded-sm hover:text-foreground focus-visible:ring-2"
        >
          {topic.label}
        </Link>
      </DialogTrigger>
      <DialogContent aria-describedby={undefined} className="max-h-[85dvh] overflow-y-auto">
        <DialogTitle className="pr-7 text-xl font-semibold tracking-tight">{topic.title}</DialogTitle>
        {topic.sections.map(([heading, copy]) => (
          <div key={heading}>
            <h3 className="font-semibold">{heading}</h3>
            <p className="mt-1 leading-relaxed text-foreground/75">{copy}</p>
          </div>
        ))}
        {topic.link && (
          <a className="font-medium text-primary underline underline-offset-4" href={topic.link.href}>
            {topic.link.text}
          </a>
        )}
      </DialogContent>
    </Dialog>
  );
}

export default function SplashFooter() {
  return (
    <footer className="mx-auto max-w-7xl px-5 sm:px-6 lg:px-8">
      <div className="flex flex-col items-center justify-between border-t py-4 text-sm text-muted-foreground sm:flex-row">
        <nav aria-label="Footer" className="flex flex-wrap justify-center gap-x-5 sm:gap-x-7">
          {FOOTER_TOPICS.map((topic) => <FooterLink key={topic.label} topic={topic} />)}
        </nav>
        <a href="#top" className="inline-flex min-h-11 items-center gap-1.5 rounded-sm hover:text-foreground focus-visible:ring-2">
          Back to top
          <ArrowUp aria-hidden="true" className="size-4" />
        </a>
      </div>
    </footer>
  );
}
