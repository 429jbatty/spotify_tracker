import "@fontsource-variable/fraunces/standard.css";
import { PROFILE_ROUTES, profilePath } from "@/routing";

const FEATURED_PROFILE = "jacob";
export const FEATURED_DISCOVERY_PATH = profilePath(FEATURED_PROFILE, PROFILE_ROUTES.discovery);
export const FEATURED_CONNECTIONS_PATH = profilePath(FEATURED_PROFILE, PROFILE_ROUTES.connections);
export const DISPLAY_FONT = "font-['Fraunces_Variable',Georgia,serif] [font-variation-settings:'opsz'_48]";
