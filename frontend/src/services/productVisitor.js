const key = "albumary_visitor";
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

export function visitorId() {
  try {
    const existing = localStorage.getItem(key);
    if (uuid.test(existing)) return existing;
    const id = crypto.randomUUID();
    localStorage.setItem(key, id);
    return id;
  } catch {
    // Sign-in must work even when browser storage is unavailable.
    return null;
  }
}

export function landingDetails() {
  const source = new URLSearchParams(location.search).get("utm_source")?.trim();
  const referrer = document.referrer && new URL(document.referrer);
  return {
    visitor_id: visitorId(),
    utm_source: /^[a-z0-9._ -]{1,64}$/i.test(source) ? source : null,
    referrer_domain: referrer && referrer.origin !== location.origin ? referrer.hostname : null,
  };
}
