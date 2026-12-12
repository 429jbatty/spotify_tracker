import { useId, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";

export default function ListenBrainzConnectDialog({ open, onOpenChange, onConnect, currentAccount }) {
  const [token, setToken] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState(null);
  const tokenId = useId();
  const errorId = useId();
  const reset = () => { setToken(""); setError(null); };
  const close = (nextOpen) => {
    if (pending) return;
    if (!nextOpen) reset();
    onOpenChange(nextOpen);
  };
  const submit = async (event) => {
    event.preventDefault();
    if (pending || !token.trim()) return;
    setPending(true);
    setError(null);
    const result = await onConnect(token.trim());
    setPending(false);
    if (result.ok) { reset(); onOpenChange(false); }
    else if (!result.cancelled) setError(result.error);
  };
  return <Dialog open={open} onOpenChange={close}>
    <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto">
      <DialogHeader>
        <DialogTitle>Connect Spotify via ListenBrainz</DialogTitle>
        <DialogDescription>ListenBrainz collects your Spotify plays. Albumary checks them automatically to track completed album listens.</DialogDescription>
      </DialogHeader>
      <ol className="list-decimal space-y-2 pl-5 text-sm">
        <li>Sign in or create an account on <a className="underline" href="https://listenbrainz.org/" target="_blank" rel="noreferrer">ListenBrainz</a>.</li>
        <li>In <a className="underline" href="https://listenbrainz.org/settings/music-services/details/" target="_blank" rel="noreferrer">music service settings</a>, connect Spotify and choose <strong>Record listening history</strong>.</li>
        <li>Copy your user token from <a className="underline" href="https://listenbrainz.org/settings/" target="_blank" rel="noreferrer">ListenBrainz settings</a> to verify your account below.</li>
      </ol>
      <p className="text-xs text-muted-foreground">Only Spotify listening from connection time is collected. Automatic checks can lag. Albumary discards this token after verification. To stop collection, disconnect in Albumary; resetting the ListenBrainz token does not stop it. Your existing Albumary history is kept.</p>
      {currentAccount && <p className="text-xs text-muted-foreground">Current account: {currentAccount}. Verifying the same active account preserves progress. Choosing another account or reconnecting after disconnect starts a new collection period.</p>}
      <form onSubmit={submit} className="space-y-3" aria-busy={pending}>
        <label className="text-sm font-medium" htmlFor={tokenId}>ListenBrainz user token</label>
        <Input id={tokenId} type="password" autoComplete="off" value={token} onChange={(event) => setToken(event.target.value)} disabled={pending} aria-invalid={Boolean(error)} aria-describedby={error ? errorId : undefined} />
        {error && <p id={errorId} className="text-sm text-destructive" role="alert">{error}</p>}
        <div className="flex justify-end gap-2">
          <Button type="button" variant="outline" onClick={() => close(false)} disabled={pending}>Cancel</Button>
          <Button type="submit" disabled={pending || !token.trim()}>{pending ? "Verifying…" : "Verify and connect"}</Button>
        </div>
      </form>
    </DialogContent>
  </Dialog>;
}
