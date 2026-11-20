# Tabler

- Component styles: `@tabler/core` **1.4.0**, downloaded from https://cdn.jsdelivr.net/npm/@tabler/core@1.4.0/dist/css/tabler.min.css
- Layout reference: https://preview.tabler.io/layout-vertical.html
- Documentation: https://docs.tabler.io/ui/getting-started/installation
- License: MIT. The original 2018–2025 copyright header is preserved in the CSS. The accompanying license text was retrieved from the official repository on 2026-10-26: https://github.com/tabler/tabler/blob/dev/LICENSE
- Application styles and navigation live in `../workflow.css` and `../workflow.js`. No external CDN, web font or third-party script is requested at runtime.

The interface uses Tabler's base styles and components, adapted for the existing local Python application. The product navigation and care-workflow views are custom; only the CSS dependency is vendored.

# Leaflet

- Version: **1.9.4**, BSD-2-Clause; original license in `leaflet/LICENSE`.
- Official distribution: https://leafletjs.com/download.html
- `leaflet/leaflet.js` and `leaflet/leaflet.css` were acquired from the pinned official CDN distribution and verified against the SHA-256 integrity values published on the Leaflet download page.
- Runtime loads these local files. Maps use circle markers, so Leaflet's default PNG marker assets are not needed.
- Opening the map explicitly requests only the visible OpenStreetMap tiles. No bulk download or offline tile archive is implemented. Attribution remains visible.
