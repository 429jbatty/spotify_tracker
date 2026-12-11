import { DropdownMenu } from "radix-ui";

export function ConnectionMenuItem({ children, ...props }) {
  return <DropdownMenu.Item {...props} className="flex cursor-default select-none items-center rounded-sm px-2 py-1.5 text-sm outline-none data-[highlighted]:bg-muted data-[disabled]:pointer-events-none data-[disabled]:opacity-50">{children}</DropdownMenu.Item>;
}

export default function ConnectionMenuItems({ connection, onConnect, onDisconnect, onSync, onRetry }) {
  const busy = Boolean(connection.pending);
  return <>
    {!connection.known && <div className="px-2 py-1.5 text-xs text-muted-foreground" role="status">
      {connection.loading ? `Checking ${connection.label}…` : `${connection.label} status unavailable`}
    </div>}
    {connection.connected && <div className="max-w-72 break-words px-2 py-1.5 text-xs text-muted-foreground">
      {connection.label}{connection.account ? ` · ${connection.account}` : " connected"}
      {connection.checkedAt && <div>Last checked: {new Date(connection.checkedAt).toLocaleString()}</div>}
    </div>}
    {(connection.error || connection.issue) && <div className="max-w-72 px-2 py-1 text-xs text-muted-foreground" role="status">{connection.error || connection.issue}</div>}
    {connection.error && <ConnectionMenuItem onSelect={onRetry} disabled={busy || connection.loading}>Retry {connection.label} status</ConnectionMenuItem>}
    {connection.known && (connection.connected ? <>
      {connection.id === "spotify" && <ConnectionMenuItem onSelect={onSync} disabled={!connection.canSync}>
        {connection.pending === "sync" ? "Syncing Spotify…" : "Sync Spotify"}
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
