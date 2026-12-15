import { useEffect, useState } from "react";
import { Disc3 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { fetchCurrentAccount, fetchSplashData, signOut } from "@/services/albumApi";
import AlbumaryLogo from "@/components/AlbumaryLogo";
import CreateProfileDialog from "@/components/CreateProfileDialog";
import LoginDialog from "@/components/LoginDialog";
import ResponsiveAlbumImage from "@/components/ResponsiveAlbumImage";
import { accountProfileLabel } from "@/components/utils/accountProfileLabel";
import SplashConnectionsPreview from "@/components/splash/SplashConnectionsPreview";
import SplashDiscoveryPreview from "@/components/splash/SplashDiscoveryPreview";
import SplashFooter from "./SplashFooter";
import SplashProductStory from "@/components/splash/SplashProductStory";

const SAMPLE_COVERS = [
  "linear-gradient(135deg, oklch(0.78 0.14 70), oklch(0.45 0.11 35))",
  "linear-gradient(135deg, oklch(0.72 0.09 210), oklch(0.36 0.06 250))",
  "linear-gradient(135deg, oklch(0.74 0.11 150), oklch(0.42 0.08 170))",
  "linear-gradient(135deg, oklch(0.82 0.08 20), oklch(0.52 0.14 5))",
  "linear-gradient(135deg, oklch(0.8 0.1 95), oklch(0.58 0.13 80))",
  "linear-gradient(135deg, oklch(0.68 0.07 290), oklch(0.35 0.08 315))",
];

const RECENT_ACTIVITY_LIMIT = 6;
const EMPTY_ARRAY = [];

function SplashPage({
  onCreateProfile,
  onOpenProfile,
  onLogin,
  onStartProfileCreation,
  openCreateProfileAfterSignIn = false,
  onCreateProfileIntentHandled,
  authError = null,
  onAuthErrorHandled,
}) {
  const [payload, setPayload] = useState(null);
  const [status, setStatus] = useState("loading");
  const [createProfileOpen, setCreateProfileOpen] = useState(false);
  const [loginOpen, setLoginOpen] = useState(false);
  const [authenticatedAccount, setAuthenticatedAccount] = useState(null);
  const [authLoaded, setAuthLoaded] = useState(false);

  useEffect(() => {
    let cancelled = false;
    const controller = new AbortController();

    fetchSplashData({ signal: controller.signal })
      .then((data) => {
        if (cancelled) return;
        setPayload(data);
        setStatus("ready");
      })
      .catch((error) => {
        if (cancelled || controller.signal.aborted) return;
        if (error?.name !== "TypeError") {
          console.error(error);
        }
        setStatus("error");
      });

    return () => {
      cancelled = true;
      controller.abort();
    };
  }, []);

  useEffect(() => {
    fetchCurrentAccount()
      .then(setAuthenticatedAccount)
      .catch(() => setAuthenticatedAccount(null))
      .finally(() => setAuthLoaded(true));
  }, []);

  const featuredUsers = payload?.featured_users || EMPTY_ARRAY;
  const recentActivity = payload?.recent_activity?.slice(0, RECENT_ACTIVITY_LIMIT) || EMPTY_ARRAY;
  const hasOwnedProfile = (authenticatedAccount?.profiles?.length ?? 0) > 0;
  const canCreateProfile = authLoaded && !hasOwnedProfile;
  const profileSetupIncomplete = canCreateProfile && Boolean(authenticatedAccount);
  const opensAfterSignIn = openCreateProfileAfterSignIn && profileSetupIncomplete;
  const profileDialogOpen = createProfileOpen || opensAfterSignIn;

  const handleExplore = () => {
    const target = document.getElementById("profiles");
    target?.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  const handleAbout = () => {
    const target = document.getElementById("how-it-works");
    target?.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  const handleSignOut = async () => {
    try {
      await signOut();
    } catch {
      // Local auth state is cleared by signOut even when the request fails.
    }
    setAuthenticatedAccount(null);
  };

  const handleCreateProfile = () => {
    if (authenticatedAccount) {
      setCreateProfileOpen(true);
      return;
    }
    onStartProfileCreation?.();
  };

  const handleCreateProfileOpenChange = (nextOpen) => {
    setCreateProfileOpen(nextOpen);
    if (!nextOpen && opensAfterSignIn) {
      onCreateProfileIntentHandled?.();
    }
  };

  const handleProfileCreated = async (profile) => {
    const user = await onCreateProfile(profile);
    setAuthenticatedAccount((currentAccount) => {
      if (!currentAccount) return currentAccount;

      return {
        ...currentAccount,
        profiles: [{ slug: user.slug, display_name: user.display_name }],
      };
    });
    return user;
  };

  return (
    <div id="top" className="min-h-screen bg-background text-foreground">
      <SplashHeader
        onBrowse={handleExplore}
        onAbout={handleAbout}
        onCreateProfile={canCreateProfile ? handleCreateProfile : undefined}
        onLogin={() => setLoginOpen(true)}
        authenticatedAccount={authenticatedAccount}
        onSignOut={handleSignOut}
        onOpenProfile={onOpenProfile}
      />
      <main className="mx-auto flex max-w-7xl flex-col gap-14 px-5 pb-14 pt-4 sm:px-6 lg:px-8">
        {authError && (
          <GoogleSignInNotice
            errorCode={authError}
            onRetry={onStartProfileCreation}
            onDismiss={onAuthErrorHandled}
          />
        )}
        {profileSetupIncomplete && (
          <ProfileSetupPrompt onFinishSetup={handleCreateProfile} />
        )}
        <SplashProductStory
          onCreateProfile={canCreateProfile ? handleCreateProfile : undefined}
          profileSetupIncomplete={profileSetupIncomplete}
        />

        <SplashDiscoveryPreview />

        <SplashConnectionsPreview />

        <FeaturedProfiles
          users={featuredUsers}
          totalUsers={featuredUsers.length}
          status={status}
          onBrowse={handleExplore}
          onOpenProfile={onOpenProfile}
        />

        <RecentActivity
          activity={recentActivity}
          status={status}
          onOpenProfile={onOpenProfile}
        />
      </main>
      <SplashFooter />
      {canCreateProfile && (
        <CreateProfileDialog
          open={profileDialogOpen}
          onOpenChange={handleCreateProfileOpenChange}
          onCreateProfile={handleProfileCreated}
        />
      )}
      <LoginDialog open={loginOpen} onOpenChange={setLoginOpen} onLogin={onLogin} />
    </div>
  );
}

function SplashHeader({ onBrowse, onAbout, onCreateProfile, onLogin, authenticatedAccount, onSignOut, onOpenProfile }) {
  const profileLabel = accountProfileLabel(authenticatedAccount);
  return (
    <header className="sticky top-0 z-20 border-b border-border/70 bg-background/95 backdrop-blur">
      <div className="mx-auto flex max-w-7xl items-center justify-between gap-2 px-5 py-4 sm:gap-4 sm:px-6 lg:px-8">
        <div className="flex h-10 min-w-0 items-center" role="img" aria-label="Albumary home">
          <AlbumaryLogo />
        </div>
        <nav className="flex shrink-0 items-center gap-2 text-sm font-medium text-muted-foreground sm:gap-4">
          <button
            type="button"
            onClick={onBrowse}
            className="hidden transition-colors hover:text-foreground md:inline-flex"
          >
            Browse Profiles
          </button>
          <button
            type="button"
            onClick={onAbout}
            className="hidden transition-colors hover:text-foreground md:inline-flex"
          >
            How it works
          </button>
          {authenticatedAccount ? (
            <div className="flex items-center gap-2">
              <div className="hidden rounded-full border border-primary/20 bg-primary/5 px-2.5 py-1.5 text-foreground lg:block" title={`Signed in as ${profileLabel}`}>
                <span className="text-xs">Signed in as {profileLabel}</span>
              </div>
              {authenticatedAccount.profiles?.[0] && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  aria-label="Open your profile"
                  onClick={() => onOpenProfile(authenticatedAccount.profiles[0].slug)}
                >
                  <span className="sm:hidden">Profile</span>
                  <span className="hidden sm:inline">Open your profile</span>
                </Button>
              )}
              <Button type="button" size="sm" variant="ghost" onClick={onSignOut}>
                Sign out
              </Button>
            </div>
          ) : <button type="button" onClick={onLogin} className="transition-colors hover:text-foreground">Sign in</button>}
          {onCreateProfile && (
            <Button type="button" size="sm" onClick={onCreateProfile}>
              {authenticatedAccount ? "Finish setup" : "Create profile"}
            </Button>
          )}
        </nav>
      </div>
    </header>
  );
}

function ProfileSetupPrompt({ onFinishSetup }) {
  return (
    <section className="flex flex-col gap-4 rounded-lg border border-primary/30 bg-primary/5 p-5 sm:flex-row sm:items-center sm:justify-between">
      <div>
        <h2 className="font-semibold text-foreground">Finish setting up your profile</h2>
        <p className="mt-1 text-sm text-muted-foreground">
          You’re signed in. Choose a profile name to start tracking your album listens.
        </p>
      </div>
      <Button type="button" onClick={onFinishSetup}>Choose profile name</Button>
    </section>
  );
}

const GOOGLE_SIGN_IN_MESSAGES = {
  cancelled: "Google sign-in was cancelled. You can try again whenever you’re ready.",
  invalid_request: "That sign-in link is incomplete. Please start again from here.",
  invalid_or_expired: "That sign-in request expired or is no longer valid. Please try again.",
  unavailable: "Google sign-in is temporarily unavailable. Please try again shortly.",
  identity_conflict: "This email is already linked to a different Google identity. Contact the app owner for help.",
  sign_in_failed: "We couldn’t finish signing you in. Please try again.",
};

function GoogleSignInNotice({ errorCode, onRetry, onDismiss }) {
  const message = GOOGLE_SIGN_IN_MESSAGES[errorCode] || GOOGLE_SIGN_IN_MESSAGES.sign_in_failed;
  const canRetry = errorCode !== "identity_conflict";

  return (
    <section
      role="alert"
      className="flex flex-col gap-4 rounded-lg border border-destructive/30 bg-destructive/5 p-5 sm:flex-row sm:items-center sm:justify-between"
    >
      <div>
        <h2 className="font-semibold text-foreground">Couldn’t sign in with Google</h2>
        <p className="mt-1 text-sm text-muted-foreground">{message}</p>
      </div>
      <div className="flex shrink-0 gap-2">
        {canRetry && onRetry && (
          <Button type="button" onClick={onRetry}>
            Try again
          </Button>
        )}
        {onDismiss && (
          <Button type="button" variant="outline" onClick={onDismiss}>
            Dismiss
          </Button>
        )}
      </div>
    </section>
  );
}

function FeaturedProfiles({ users, totalUsers, status, onBrowse, onOpenProfile }) {
  return (
    <section id="profiles" className="scroll-mt-24">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <SectionHeading title="Explore listening profiles" />
        {totalUsers > 0 && (
          <button
            type="button"
            onClick={onBrowse}
            className="text-left text-sm font-medium text-muted-foreground transition-colors hover:text-foreground sm:text-right"
          >
            Showing {totalUsers} {totalUsers === 1 ? "profile" : "profiles"}
          </button>
        )}
      </div>
      {status === "loading" ? (
        <div className="mt-5 grid gap-3">
          {Array.from({ length: 3 }).map((_, index) => (
            <ProfileSkeleton key={index} />
          ))}
        </div>
      ) : users.length > 0 ? (
        <div className="mt-5 grid gap-3">
          {users.map((user) => (
            <ProfileRow
              key={user.slug}
              user={user}
              onOpenProfile={onOpenProfile}
            />
          ))}
        </div>
      ) : (
        <EmptyPanel message="Profiles will appear here after listeners are added." />
      )}
    </section>
  );
}

function ProfileRow({ user, onOpenProfile }) {
  const [isExpanded, setIsExpanded] = useState(false);
  const expandedStateClass = isExpanded
    ? "md:mt-2 md:max-h-[164px] md:opacity-100"
    : "md:max-h-0 md:opacity-0";

  return (
    <button
      type="button"
      data-testid="profile-row"
      onFocus={() => setIsExpanded(true)}
      onBlur={() => setIsExpanded(false)}
      onMouseEnter={() => setIsExpanded(true)}
      onMouseLeave={() => setIsExpanded(false)}
      onClick={() => onOpenProfile(user.slug)}
      className="group cursor-pointer rounded-lg border border-border/80 bg-card p-3 text-left shadow-sm transition duration-200 hover:-translate-y-0.5 hover:border-primary/35 hover:bg-primary/5 hover:shadow-md focus:-translate-y-0.5 focus:border-primary/35 focus:bg-primary/5 focus:shadow-md focus:outline-none focus-visible:ring-2 focus-visible:ring-primary/25"
    >
      <div className="grid gap-3 md:grid-cols-[112px_minmax(140px,1fr)_minmax(260px,auto)_auto_auto] md:items-center">
        <CoverStack covers={user.recent_album_covers} variant="compact" />
        <div className="min-w-0 md:pr-2">
          <h3 className="truncate text-lg font-semibold tracking-tight text-foreground">
            {profileDisplayName(user)}
          </h3>
          <p className="mt-1 text-sm text-muted-foreground md:hidden">
            {formatAlbumListenSummary(user)}
          </p>
        </div>
        <p className="hidden text-sm text-muted-foreground md:block">
          {formatAlbumListenSummary(user)}
        </p>
        <span className="hidden text-sm text-muted-foreground md:block">
          {formatUpdated(user.last_updated)}
        </span>
        <span className="rounded-md border border-border/70 px-2 py-1 text-xs font-medium text-muted-foreground transition group-hover:border-primary/25 group-hover:text-foreground group-focus-visible:border-primary/25 group-focus-visible:text-foreground">
          Open →
        </span>
      </div>
      <div
        data-testid="profile-row-expanded"
        className={`grid overflow-hidden transition-all duration-200 ${expandedStateClass}`}
      >
        <div className="mt-2 grid gap-2 border-t border-border/70 pt-2 md:mt-0 md:grid-cols-[minmax(0,1fr)_auto] md:items-start">
          <div className="grid min-w-0 gap-x-4 gap-y-2 text-sm sm:grid-cols-2 md:grid-cols-3">
            <ProfileMetric
              label="Top artist"
              value={user.top_artist || "Not enough data"}
              secondary={formatListenCount(user.top_artist_listen_count)}
            />
            <ProfileMetric
              label="Top album"
              value={user.top_album?.title || "Not enough data"}
              secondary={user.top_album?.artist}
            />
            <ProfileMetric
              label="Most-listened era"
              value={user.most_listened_era?.label || "Not enough data"}
              secondary={formatListenCount(user.most_listened_era?.listen_count)}
            />
            <ProfileMetric
              label="Most replayed recently"
              value={user.most_replayed_recently?.title || "No recent replays"}
              secondary={formatRecentReplay(user.most_replayed_recently)}
            />
          </div>
          <span className="hidden rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground md:inline-flex">
            Open profile →
          </span>
        </div>
      </div>
    </button>
  );
}

function ProfileMetric({ label, value, secondary }) {
  return (
    <p className="grid min-w-0 gap-0.5">
      <span className="text-xs font-medium uppercase tracking-[0.08em] text-muted-foreground">
        {label}
      </span>
      <span className="truncate font-medium text-foreground">{value}</span>
      {secondary && (
        <span className="truncate text-xs text-muted-foreground">{secondary}</span>
      )}
    </p>
  );
}

function CoverStack({ covers, variant = "expanded" }) {
  const realCovers = covers.filter(Boolean);
  const maxVisible = variant === "compact" ? 3 : 4;
  const visibleCovers = realCovers.slice(0, maxVisible);
  const containerClass =
    variant === "compact"
      ? "h-14 w-28 p-2"
      : "h-24 w-full p-3 md:w-36";
  const tileClass = variant === "compact" ? "size-11" : "";

  if (realCovers.length === 0) {
    return (
      <div className={`flex items-end overflow-hidden rounded-md border border-border/70 bg-muted ${containerClass}`}>
        <CoverTile index={0} className={`opacity-70 ${tileClass}`} small />
      </div>
    );
  }

  return (
    <div className={`flex items-end overflow-hidden rounded-md border border-border/70 bg-muted ${containerClass}`}>
      {visibleCovers.map((cover, index) => (
        <CoverTile
          key={index}
          src={cover}
          index={index}
          className={`-ml-3 first:ml-0 ${tileClass}`}
          small
        />
      ))}
    </div>
  );
}

function RecentActivity({ activity, status, onOpenProfile }) {
  return (
    <section>
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <SectionHeading title="Recently on Albumary" />
        {activity.length > 0 && (
          <span className="text-sm font-medium text-muted-foreground">
            Latest {activity.length} {activity.length === 1 ? "listen" : "listens"}
          </span>
        )}
      </div>
      <div className="mt-5 overflow-hidden rounded-lg border border-border/80 bg-card shadow-sm">
        {status === "loading" ? (
          <div className="grid">
            {Array.from({ length: RECENT_ACTIVITY_LIMIT }).map((_, index) => (
              <div
                key={index}
                className="h-16 border-b border-border/70 bg-muted last:border-b-0"
              />
            ))}
          </div>
        ) : activity.length > 0 ? (
          <div className="divide-y divide-border/70">
            {activity.map((item) => (
              <ActivityItem
                key={item.listen_id}
                item={item}
                onOpenProfile={onOpenProfile}
              />
            ))}
          </div>
        ) : (
          <EmptyPanel message="Recent album activity will appear here." compact />
        )}
      </div>
    </section>
  );
}

function ActivityItem({ item, onOpenProfile }) {
  const userSlug = item.profile_url?.split("/").filter(Boolean)[0];

  const handleClick = (event) => {
    if (!userSlug) return;
    event.preventDefault();
    onOpenProfile(userSlug);
  };

  return (
    <a
      href={item.profile_url}
      onClick={handleClick}
      className="grid grid-cols-[48px_minmax(0,1fr)] items-center gap-3 px-4 py-2.5 transition-colors hover:bg-muted/50"
    >
      <CoverTile src={item.album_cover_url} index={0} small square />
      <div className="min-w-0">
        <p className="line-clamp-2 text-sm leading-6 text-foreground">
          <span className="font-semibold">{activityDisplayName(item)}</span>{" "}
          {activityActionText(item)}
        </p>
        <p className="mt-1 text-xs text-muted-foreground">
          {formatActivityTimestamp(item.timestamp)}
        </p>
      </div>
    </a>
  );
}

function SectionHeading({ title }) {
  return <h2 className="text-2xl font-semibold tracking-tight text-foreground">{title}</h2>;
}

function ProfileSkeleton() {
  return (
    <div className="rounded-lg border border-border/80 bg-card p-4 shadow-sm">
      <div className="h-28 rounded-md bg-muted" />
      <div className="mt-4 h-6 w-32 rounded bg-muted" />
      <div className="mt-3 h-4 w-48 rounded bg-muted" />
      <div className="mt-5 grid gap-2">
        <div className="h-4 rounded bg-muted" />
        <div className="h-4 rounded bg-muted" />
        <div className="h-4 w-28 rounded bg-muted" />
      </div>
    </div>
  );
}

function EmptyPanel({ message, compact = false }) {
  return (
    <div
      className={`mt-5 rounded-lg border border-dashed border-border/80 bg-card text-sm text-muted-foreground ${
        compact ? "p-4" : "p-6"
      }`}
    >
      {message}
    </div>
  );
}

function CoverTile({ src, index, className = "", loading = false, small = false, square = false }) {
  const sizeClass = square ? "size-12" : small ? "size-16 sm:size-20" : "aspect-square w-full";
  const content = src ? (
    <ResponsiveAlbumImage
      src={src}
      alt=""
      sizes={square ? "48px" : small ? "80px" : "240px"}
      className="h-full w-full object-cover"
      hideOnError
    />
  ) : (
    <div
      className="h-full w-full"
      style={{ background: SAMPLE_COVERS[index % SAMPLE_COVERS.length] }}
    >
      <div className="flex h-full items-end p-2">
        <Disc3 className="size-5 text-white/80" />
      </div>
    </div>
  );

  return (
    <div
      className={`overflow-hidden rounded-md border border-white/70 bg-muted shadow-sm ${sizeClass} ${loading ? "animate-pulse" : ""} ${className}`}
    >
      {content}
    </div>
  );
}

function formatNumber(value) {
  return new Intl.NumberFormat().format(value || 0);
}

function formatListenCount(value) {
  if (typeof value !== "number") return null;
  return `${formatNumber(value)} ${value === 1 ? "listen" : "listens"}`;
}

function formatRecentReplay(replay) {
  if (!replay) return null;
  const replayCount = `${formatNumber(replay.replay_count)} ${
    replay.replay_count === 1 ? "replay" : "replays"
  }`;
  return `${replay.artist} · ${replayCount}, ${replay.window_days} days`;
}

function formatAlbumListenSummary(user) {
  return `${formatNumber(user.total_albums)} albums tracked · ${formatNumber(user.total_listens)} listening sessions`;
}

function formatUpdated(value) {
  if (!value) return "No listens yet";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "Updated recently";

  const today = startOfLocalDay(new Date());
  const target = startOfLocalDay(date);
  const dayDifference = Math.round((today - target) / 86400000);

  if (dayDifference === 0) return "Updated today";
  if (dayDifference === 1) return "Updated yesterday";
  if (dayDifference > 1 && dayDifference < 7) {
    return `Updated ${dayDifference} days ago`;
  }

  return `Last updated ${new Intl.DateTimeFormat(undefined, {
    month: "short",
    day: "numeric",
  }).format(date)}`;
}

function formatActivityTimestamp(value) {
  if (!value) return "Recently";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "Recently";

  const today = startOfLocalDay(new Date());
  const target = startOfLocalDay(date);
  const dayDifference = Math.round((today - target) / 86400000);

  if (dayDifference === 0) return "Today";
  if (dayDifference === 1) return "Yesterday";
  if (dayDifference > 1 && dayDifference < 7) return `${dayDifference} days ago`;

  return new Intl.DateTimeFormat(undefined, {
    month: "short",
    day: "numeric",
  }).format(date);
}

function activityActionText(item) {
  const albumText = (
    <>
      <span className="font-medium">“{item.album_title}”</span>
      <span className="text-muted-foreground"> by {item.artist_name}</span>
    </>
  );

  return <>listened to {albumText}</>;
}

function profileDisplayName(user) {
  return user?.public_display_name || user?.display_name || "";
}

function activityDisplayName(item) {
  return item.public_user_display_name || item.user_display_name;
}

function startOfLocalDay(date) {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate());
}

export default SplashPage;
