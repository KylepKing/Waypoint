import type { StyleSpecification } from "maplibre-gl";

// The basemap, kept in this one module (DECISIONS.md decision 7), with the URL and attribution set
// by VITE_MAP_TILE_URL / VITE_MAP_TILE_ATTRIBUTION so a provider is an env change. The default is
// OpenStreetMap's own tiles, for development only: CARTO's free basemaps now need an API key, and
// OSM's tile policy allows light use like this but not a public site. Before a public launch pick a
// provider (MapTiler, Protomaps, Stadia); a vector-tile one means replacing this raster style only.

const DEFAULT_TILES = ["https://tile.openstreetmap.org/{z}/{x}/{y}.png"];
const DEFAULT_ATTRIBUTION = '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors';

/** VITE_MAP_TILE_URL may list several mirrors, comma-separated. */
function tiles(): string[] {
  const configured = import.meta.env.VITE_MAP_TILE_URL as string | undefined;
  const urls = (configured ?? "").split(",").map((u) => u.trim()).filter(Boolean);
  return urls.length ? urls : DEFAULT_TILES;
}

export function basemapStyle(): StyleSpecification {
  return {
    version: 8,
    sources: {
      base: {
        type: "raster",
        tiles: tiles(),
        tileSize: 256,
        attribution: (import.meta.env.VITE_MAP_TILE_ATTRIBUTION as string | undefined) || DEFAULT_ATTRIBUTION,
      },
    },
    layers: [{ id: "base", type: "raster", source: "base", paint: { "raster-saturation": -0.25 } }],
  };
}
