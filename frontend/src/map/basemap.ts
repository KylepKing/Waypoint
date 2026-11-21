import type { StyleSpecification } from "maplibre-gl";

// The basemap, kept in this one module (DECISIONS.md decision 7), so a provider is an env change:
//
//   VITE_MAP_STYLE_URL           a vector style (style.json), e.g. CARTO Voyager GL with its key, or
//                                a self-hosted Protomaps style later. Used when set.
//   VITE_MAP_TILE_URL            otherwise, raster tiles ({z}/{x}/{y}; mirrors comma-separated)
//   VITE_MAP_TILE_ATTRIBUTION    and their attribution (a vector style carries its own)
//
// With none set: OpenStreetMap's own raster tiles, for development only (OSM's tile policy allows
// light use like this, not a public site). Before a public launch pick a provider (decision 7).

const DEFAULT_TILES = ["https://tile.openstreetmap.org/{z}/{x}/{y}.png"];
const DEFAULT_ATTRIBUTION = '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors';

/** A style URL for a vector basemap, or a raster style built from tile URLs. */
export function basemapStyle(): StyleSpecification | string {
  const styleUrl = (import.meta.env.VITE_MAP_STYLE_URL as string | undefined)?.trim();
  if (styleUrl) return styleUrl;
  const configured = import.meta.env.VITE_MAP_TILE_URL as string | undefined;
  const tiles = (configured ?? "").split(",").map((u) => u.trim()).filter(Boolean);
  return {
    version: 8,
    sources: {
      base: {
        type: "raster",
        tiles: tiles.length ? tiles : DEFAULT_TILES,
        tileSize: 256,
        attribution: (import.meta.env.VITE_MAP_TILE_ATTRIBUTION as string | undefined) || DEFAULT_ATTRIBUTION,
      },
    },
    layers: [{ id: "base", type: "raster", source: "base", paint: { "raster-saturation": -0.25 } }],
  };
}
