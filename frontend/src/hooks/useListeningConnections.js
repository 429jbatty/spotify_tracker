import { useCallback, useLayoutEffect, useMemo, useState } from "react";
import { useToast } from "@/hooks/use-toast";
import { connectionProviders, connectionView, listenBrainzIssue } from "@/components/listeningConnections/providers";

const FRESH_FOR_MS = 60_000;
const initialEntry = () => ({ data: null, error: null, pending: null, read: null, sequence: 0, mutation: 0, checkedAt: 0 });

// Request identity belongs to one mounted owner/profile scope. Provider reads and
// writes share a sequence so a late GET cannot undo a completed mutation.
export default function useListeningConnections({ userSlug, ownerKey, isOwner, onDataChanged }) {
  const { toast } = useToast();
  const scope = useMemo(() => ({
    active: false, slug: userSlug, ownerKey, isOwner,
    entries: { spotify: initialEntry(), listenbrainz: initialEntry() },
  }), [userSlug, ownerKey, isOwner]);
  const [snapshot, setSnapshot] = useState(null);
  const publish = useCallback(() => {
    if (scope.active) setSnapshot({ scope, entries: { ...scope.entries } });
  }, [scope]);

  const refresh = useCallback((id, { force = false, afterMutation = false } = {}) => {
    const entry = scope.entries[id];
    if (!scope.active || (entry.pending && !afterMutation)) return Promise.resolve(null);
    if (entry.read) return entry.read.promise;
    if (!force && entry.data && Date.now() - entry.checkedAt < FRESH_FOR_MS) return Promise.resolve(entry.data);
    const controller = new AbortController();
    const sequence = ++entry.sequence;
    const current = () => scope.active && entry.sequence === sequence;
    // Defer invocation so the read record is installed even if a client fails synchronously.
    const promise = Promise.resolve().then(() => connectionProviders[id].read(scope.slug, { signal: controller.signal }))
      .then((data) => {
        if (current()) Object.assign(entry, { data, error: null, checkedAt: Date.now() });
        return data;
      }).catch((error) => {
        if (current() && error.name !== "AbortError") entry.error = error.message || "Could not load connection status.";
        return null;
      }).finally(() => {
        if (current()) { entry.read = null; publish(); }
      });
    entry.read = { controller, promise };
    publish();
    return promise;
  }, [scope, publish]);

  useLayoutEffect(() => {
    scope.active = Boolean(userSlug && isOwner);
    if (scope.active) refresh("spotify");
    return () => {
      scope.active = false;
      Object.values(scope.entries).forEach((entry) => {
        entry.read?.controller.abort();
        entry.sequence += 1;
        entry.mutation += 1;
        entry.read = null;
      });
    };
  }, [scope, userSlug, isOwner, refresh]);

  const perform = useCallback(async (id, action, task) => {
    const entry = scope.entries[id];
    if (!scope.active || entry.pending) return { ok: false, cancelled: true };
    entry.read?.controller.abort();
    ++entry.sequence;
    const mutation = ++entry.mutation;
    Object.assign(entry, { read: null, pending: action, error: null });
    publish();
    const current = () => scope.active && entry.mutation === mutation;
    try {
      const value = await task();
      if (!current()) return { ok: false, cancelled: true };
      return { ok: true, value, current };
    } catch (error) {
      if (!current()) return { ok: false, cancelled: true };
      const ambiguous = !error.status || error.status === 409 || error.status >= 500;
      const listenBrainzSync = id === "listenbrainz" && action === "sync";
      entry.error = error.message;
      if (listenBrainzSync && !error.status) entry.error = "Could not confirm the ListenBrainz sync. Check the latest play before trying again.";
      if (!listenBrainzSync && ambiguous) entry.error = "The result could not be confirmed. Check the current account before trying again; verification may still finish.";
      const message = entry.error;
      if (ambiguous || listenBrainzSync) await refresh(id, { force: true, afterMutation: true });
      if (!current()) return { ok: false, cancelled: true };
      entry.error = message;
      return { ok: false, error: message };
    } finally {
      if (current()) { entry.pending = null; publish(); }
    }
  }, [scope, publish, refresh]);

  const connect = useCallback(async (id, token) => {
    const result = await perform(id, "connect", () => connectionProviders[id].connect(scope.slug, token));
    if (!result.ok || !scope.active) {
      if (id === "spotify" && result.error && scope.active) toast({ title: "Could not connect Spotify", description: result.error, variant: "destructive" });
      return result;
    }
    if (id === "spotify") {
      if (result.value) window.location.assign(result.value);
    } else {
      Object.assign(scope.entries[id], { data: result.value, checkedAt: Date.now(), error: null });
      publish();
      toast({ title: "ListenBrainz connected", description: `Albumary will check ${result.value.username}'s Spotify listening history automatically.` });
    }
    return result;
  }, [scope, perform, publish, toast]);

  const disconnect = useCallback(async (id) => {
    const result = await perform(id, "disconnect", () => connectionProviders[id].disconnect(scope.slug));
    if (!scope.active || result.cancelled) return result;
    if (result.ok) {
      const entry = scope.entries[id];
      const data = id === "spotify" ? { ...entry.data, connected: false } : { connected: false };
      Object.assign(entry, { data, checkedAt: Date.now(), error: null });
      publish();
    }
    toast({ title: result.ok ? `${connectionProviders[id].label} disconnected` : "Could not confirm disconnect",
      ...(result.ok ? {} : { description: result.error, variant: "destructive" }) });
    return result;
  }, [scope, perform, publish, toast]);

  const sync = useCallback(async (id = "spotify") => {
    const provider = connectionProviders[id];
    if (id === "listenbrainz") {
      const entry = scope.entries[id];
      if (!connectionView(id, entry).canSync || Date.parse(entry.data?.retry_at) > Date.now()) return;
    }
    const result = await perform(id, "sync", async () => {
      const acquired = await provider.sync(scope.slug);
      if (!scope.active) return null;
      const refreshed = await Promise.allSettled([
        refresh(id, { force: true, afterMutation: true }), Promise.resolve().then(() => onDataChanged?.()),
      ]);
      return { acquired, refreshFailed: refreshed.some((item) => item.status === "rejected") || !refreshed[0].value };
    });
    if (!scope.active || result.cancelled) return;
    if (!result.ok) { toast({ title: "Sync failed", description: result.error, variant: "destructive" }); return; }
    const { acquired, refreshFailed } = result.value;
    const count = acquired.accepted_plays ?? 0;
    let title = `${provider.label} sync finished`;
    let description = `${count} new plays acquired. Album matching continues automatically.`;
    if (id === "listenbrainz") {
      description = count === 0 ? "No new Spotify plays were received." : `Received ${count} new Spotify ${count === 1 ? "play" : "plays"}.`;
      const issue = listenBrainzIssue(acquired);
      if (issue) description += ` ${issue}`;
      if (acquired.resolution_failed) description += " Album matching will retry automatically.";
      if (acquired.last_error || acquired.resolution_failed) title = "ListenBrainz sync partially completed";
    }
    if (refreshFailed) {
      toast({ title: "Sync finished; could not refresh",
        description: `${description} Reopen the profile to refresh its status and library.` });
      return;
    }
    toast({ title, description });
  }, [scope, perform, refresh, onDataChanged, toast]);

  const entries = snapshot?.scope === scope ? snapshot.entries : scope.entries;
  return {
    providers: Object.keys(connectionProviders).map((id) => connectionView(id, entries[id])),
    refresh, connect, disconnect, sync,
    onMenuOpen: (open) => { if (open) Object.keys(connectionProviders).forEach((id) => refresh(id)); },
  };
}
