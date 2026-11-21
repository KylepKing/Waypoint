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

function styleUrl(): string | undefined {
  return (import.meta.env.VITE_MAP_STYLE_URL as string | undefined)?.trim() || undefined;
}

function tileUrls(): string[] {
  const configured = import.meta.env.VITE_MAP_TILE_URL as string | undefined;
  return (configured ?? "").split(",").map((u) => u.trim()).filter(Boolean);
}

/** The URL the configured basemap is fetched from first: its style, or a tile template. */
export function basemapUrl(): string {
  return styleUrl() ?? tileUrls()[0] ?? DEFAULT_TILES[0];
}

/** No basemap: the paper background alone, for when the month's tile allowance is used up. The
 * trip's own layers (pins, route, ring) still draw on it. */
export function blankStyle(): StyleSpecification {
  return {
    version: 8,
    sources: {},
    layers: [{ id: "paper", type: "background", paint: { "background-color": "#ECE4D3" } }],
  };
}

/** A style URL for a vector basemap, or a raster style built from tile URLs. */
export function basemapStyle(): StyleSpecification | string {
  const url = styleUrl();
  if (url) return url;
  const tiles = tileUrls();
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
