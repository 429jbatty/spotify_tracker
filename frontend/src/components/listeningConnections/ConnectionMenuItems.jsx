import { DropdownMenu } from "radix-ui";
import { useEffect, useState } from "react";

export function ConnectionMenuItem({ children, ...props }) {
  return <DropdownMenu.Item {...props} className="flex cursor-default select-none items-center rounded-sm px-2 py-1.5 text-sm outline-none data-[highlighted]:bg-muted data-[disabled]:pointer-events-none data-[disabled]:opacity-50">{children}</DropdownMenu.Item>;
}

export default function ConnectionMenuItems({ connection, onConnect, onDisconnect, onSync, onRetry }) {
  const busy = Boolean(connection.pending);
  const retryTime = Date.parse(connection.retryAt);
  const [now, setNow] = useState(Date.now);
  const coolingDown = retryTime > now;
  useEffect(() => {
    if (!coolingDown) return;
    const timer = window.setTimeout(() => setNow(Date.now()), Math.min(2_147_483_647, Math.max(0, retryTime - Date.now())));
    return () => window.clearTimeout(timer);
  }, [coolingDown, retryTime, now]);

  return <>
    {!connection.known && <div className="px-2 py-1.5 text-xs text-muted-foreground" role="status">
      {connection.loading ? `Checking ${connection.label}…` : `${connection.label} status unavailable`}
    </div>}
    {connection.connected && <div className="max-w-72 break-words px-2 py-1.5 text-xs text-muted-foreground">
      {connection.label}{connection.account ? ` · ${connection.account}` : " connected"}
      {connection.checkedAt && <div>Last checked: {new Date(connection.checkedAt).toLocaleString()}</div>}
      {connection.id === "listenbrainz" && (connection.newestPlayAt
        ? <div>Latest Spotify play · <time dateTime={connection.newestPlayAt}>{new Date(connection.newestPlayAt).toLocaleString()}</time></div>
        : <div>Waiting for the first Spotify play from ListenBrainz.</div>)}
      {coolingDown && <div>Try again after <time dateTime={connection.retryAt}>{new Date(retryTime).toLocaleString()}</time>.</div>}
    </div>}
    {(connection.error || connection.issue) && <div className="max-w-72 px-2 py-1 text-xs text-muted-foreground" role="status">{connection.error || connection.issue}</div>}
    {connection.error && <ConnectionMenuItem onSelect={onRetry} disabled={busy || connection.loading}>Retry {connection.label} status</ConnectionMenuItem>}
    {connection.known && (connection.connected ? <>
      {connection.syncLabel && <ConnectionMenuItem onSelect={onSync} disabled={!connection.canSync || coolingDown}>
        {connection.pending === "sync" ? `Syncing ${connection.label}…` : connection.syncLabel}
      </ConnectionMenuItem>}
      {connection.needsVerification && <ConnectionMenuItem onSelect={onConnect} disabled={busy}>Verify ListenBrainz account</ConnectionMenuItem>}
      <ConnectionMenuItem onSelect={onDisconnect} disabled={!connection.canDisconnect}>
        {connection.pending === "disconnect" ? `Disconnecting ${connection.label}…` : `Disconnect ${connection.label}`}
      </ConnectionMenuItem>
    </> : <ConnectionMenuItem onSelect={onConnect} disabled={!connection.canConnect}>
      {connection.pending === "connect" ? `Connecting ${connection.label}…` : connection.connectLabel}
    </ConnectionMenuItem>)}
  </>;
}
