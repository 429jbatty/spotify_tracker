import { useEffect, useRef } from "react";
import { recordLanding, recordSection } from "../services/albumApi";

export default function useProductView({ landing, slug, section }) {
  const previous = useRef(null);
  useEffect(() => {
    const key = landing ? "/" : slug && `${slug}/${section}`;
    if (key === previous.current) return;
    if (!key) previous.current = null;
    if (!key) return;
    const send = () => {
      if (document.visibilityState !== "visible") return;
      previous.current = key;
      document.removeEventListener("visibilitychange", send);
      const pending = landing ? recordLanding() : recordSection(slug, section);
      pending.catch(() => {}); // Optional telemetry must never interrupt navigation.
    };
    if (document.visibilityState === "visible") return send();
    document.addEventListener("visibilitychange", send);
    return () => document.removeEventListener("visibilitychange", send);
  }, [landing, slug, section]);
}
