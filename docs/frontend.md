# Frontend

The frontend is a React/Vite app using shadcn/Radix-style UI primitives,
Tailwind CSS, and focused components for album views and editing workflows.

## Structure

- `frontend/src/App.jsx`: top-level user selection, data loading, view state,
  search/filter state, and page routing.
- `frontend/src/services/albumApi.js`: all backend API calls and selected-user
  local storage helpers.
- `frontend/src/services/albumNormalizer.jsx`: normalizes backend album state
  before components consume it.
- `frontend/src/components/`: page and feature components.
- `frontend/src/components/connections/`: contributor and album connection views.
- `frontend/src/components/discovery/`: discovery metrics, trends, and quality
  cards used by the discovery page.
- `frontend/src/components/albumEditor/`: metadata and ID-addressed listen editors.
  Album identity collisions are rejected; there is no merge flow.
- `frontend/src/components/importHistory/`: import dialog fields, status
  sections, and import-source UI configuration.
- `frontend/src/components/search/`: search-result rendering and album match
  surfaces.
- `frontend/src/components/splash/`: public/profile landing experience.
- `frontend/src/components/timeline/`: album timeline visualizations.
- `frontend/src/components/ui/`: shared UI primitives.
- `frontend/src/components/utils/`: album filters, chart helpers, user tag
  helpers, and other frontend utilities.
- `frontend/src/hooks/`: shared React hooks.
- `frontend/vite.config.js`: Vite config and `/api` proxy.

## Data Flow

The app provides a public splash page and profile routes. On a profile route, `App.jsx` loads the
user-scoped album state through `albumApi.js`, normalizes it, computes display
fields such as total listens and latest listen, then passes data into page
components.

Active profile views should prefer user-scoped API routes such as
`/api/users/{user_slug}/album-state`. Profile requests receive their slug from
the current route. Album-state dictionary keys and links use album IDs, so
same-name albums remain independent. Structured `listens` carry stable listen
IDs, dates, internal source classification, display `origins` and precision; the normalizer derives date-only analytics
arrays without changing those identities. Manual and migrated listens can be
edited by ID; automatic listens retain their detected completion time.

Album Listen history shows individual dates and source labels to all viewers who
can access that album. Owners retain add/edit/remove controls. Shared listen
presentation preserves partial date precision and renders multiple origins
without combining listens; unknown origins are shown as Unknown. Library tables,
mobile cards and Album metadata have no Source field. Album search does not match
source attribution or listen origins; source filters and sorting are removed.
Old source-sort URLs fall back to recent listens.

Mutation flows should call a function in `albumApi.js`, then refresh album
state through the page-level `onDataChanged` callback. This keeps derived
display state consistent.

## UI Standards

- Prefer existing UI primitives in `components/ui/`.
- Keep reusable feature components small. Move repeated logic to
  `components/utils/` or a feature-specific folder.
- Use icons from the existing frontend icon stack when adding toolbar or action
  buttons.
- Keep page components focused on layout and orchestration. Move complex form,
  table, chart, and album-card behavior into child components.
- Do not build API URLs directly in components; use `albumApi.js`.
- Keep display components tolerant of sparse metadata, because albums can be
  manually created or have failed metadata refreshes.

## Local Commands

```bash
cd frontend
npm run dev
npm run build
npm run lint
```

The project uses Vite 7, so use Node `20.19+` or `22.12+`.
