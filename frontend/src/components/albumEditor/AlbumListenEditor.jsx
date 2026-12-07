import { useState } from "react";
import { useParams } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { addAlbumListen, deleteAlbumListen, updateAlbumListen } from "../../services/albumApi";
import { inputClass } from "./formUtils";
import { StatusMessage } from "./FormBits";

function formatListenDate(value, precision) {
  if (!value) return "Unknown";

  if (precision === "year" || precision === "month") return value;
  const date = /^\d{4}-\d{2}-\d{2}$/.test(value)
    ? new Date(`${value}T00:00:00`)
    : new Date(value);
  if (Number.isNaN(date.getTime())) return value;

  return date.toLocaleDateString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
  });
}

function AlbumListenEditor({ album, onAlbumUpdated, onDataChanged }) {
  const { userSlug } = useParams();
  const [listenDate, setListenDate] = useState("");
  const [pendingAction, setPendingAction] = useState(null);
  const [editingId, setEditingId] = useState(null);
  const [editDate, setEditDate] = useState("");
  const [error, setError] = useState(null);
  const [message, setMessage] = useState(null);
  const listens = [...(album?.listens || [])].reverse();
  const hasWritableId = Boolean(album?.id);

  const handleAddListen = async () => {
    if (!hasWritableId || !listenDate) return;

    setPendingAction("add");
    setError(null);
    setMessage(null);
    try {
      const updated = await addAlbumListen(userSlug, album.id, listenDate);
      onAlbumUpdated(updated);
      await onDataChanged?.();
      setListenDate("");
      setMessage("Listen added.");
    } catch (err) {
      setError(err.message);
    } finally {
      setPendingAction(null);
    }
  };

  const handleDeleteListen = async (listenId) => {
    if (!hasWritableId || !listenId) return;

    setPendingAction(`delete:${listenId}`);
    setError(null);
    setMessage(null);
    try {
      const updated = await deleteAlbumListen(userSlug, album.id, listenId);
      onAlbumUpdated(updated);
      await onDataChanged?.();
      setMessage("Listen removed.");
    } catch (err) {
      setError(err.message);
    } finally {
      setPendingAction(null);
    }
  };

  const handleEditListen = async (listenId) => {
    if (!hasWritableId || !editDate) return;
    setPendingAction(`edit:${listenId}`);
    setError(null);
    setMessage(null);
    try {
      const updated = await updateAlbumListen(userSlug, album.id, listenId, editDate);
      onAlbumUpdated(updated);
      await onDataChanged?.();
      setEditingId(null);
      setMessage("Listen updated.");
    } catch (err) {
      setError(err.message);
    } finally {
      setPendingAction(null);
    }
  };

  return (
    <section className="space-y-3 rounded-md border border-border/70 bg-muted/20 p-3">
      <div>
        <h3 className="text-sm font-semibold text-foreground">Listens</h3>
        <p className="mt-1 text-xs text-muted-foreground">
          Add a new listen or remove one that was logged by mistake.
        </p>
      </div>

      <div className="grid gap-2 sm:grid-cols-[1fr_auto]">
        <input
          className={inputClass}
          type="date"
          value={listenDate}
          onChange={(event) => setListenDate(event.target.value)}
        />
        <Button
          type="button"
          variant="outline"
          disabled={!hasWritableId || !listenDate || pendingAction === "add"}
          onClick={handleAddListen}
        >
          {pendingAction === "add" ? "Adding..." : "Add listen"}
        </Button>
      </div>

      {listens.length > 0 ? (
        <div className="divide-y divide-border/70 rounded-md border border-border/70 bg-background/70">
          {listens.map((listen) => (
            <div key={listen.id} className="flex items-center justify-between gap-3 px-3 py-2">
              <div className="min-w-0">
                {editingId === listen.id ? (
                  <input aria-label="Listen date" className={inputClass} type="date" value={editDate} onChange={(event) => setEditDate(event.target.value)} />
                ) : (
                  <>
                    <p className="text-sm text-foreground">{formatListenDate(listen.listened_at, listen.precision)}</p>
                    <p className="truncate text-xs text-muted-foreground">{listen.listened_at}</p>
                  </>
                )}
              </div>
              <div className="flex gap-1">
                {editingId === listen.id ? (
                  <>
                    <Button type="button" variant="ghost" size="sm" disabled={!editDate || Boolean(pendingAction)} onClick={() => handleEditListen(listen.id)}>Save</Button>
                    <Button type="button" variant="ghost" size="sm" disabled={Boolean(pendingAction)} onClick={() => setEditingId(null)}>Cancel</Button>
                  </>
                ) : listen.source !== "automatic" ? (
                  <Button type="button" variant="ghost" size="sm" disabled={Boolean(pendingAction)} onClick={() => { setEditingId(listen.id); setEditDate(listen.listened_at.slice(0, 10)); }}>Edit</Button>
                ) : null}
                <Button type="button" variant="ghost" size="sm" disabled={Boolean(pendingAction)} onClick={() => handleDeleteListen(listen.id)}>
                  {pendingAction === `delete:${listen.id}` ? "Removing..." : "Remove"}
                </Button>
              </div>
            </div>
          ))}
        </div>
      ) : (
        <p className="text-sm text-muted-foreground">No listens logged.</p>
      )}

      <StatusMessage error={error} message={message} />
    </section>
  );
}

export default AlbumListenEditor;
