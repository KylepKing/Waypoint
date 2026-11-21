import "maplibre-gl/dist/maplibre-gl.css";

import maplibregl, { type GeoJSONSource } from "maplibre-gl";
import { useEffect, useRef, useState } from "react";

import type { Day } from "../api";
import { basemapStyle, basemapUrl, blankStyle } from "./basemap";
import { cartoAllowed, countRequest, flush, isMetered } from "./usage";

const BASE_WALK_KM = 0.8; // about ten minutes on foot: the ring drawn around the hotel

interface Props {
  day: Day;
  hot: number | null; // the stop (sequence) hovered in the list
  onHot: (sequence: number | null) => void;
}

/** The day on a map: the hotel, numbered stops, the order they're visited in, and a ten-minute
 * walk around the hotel. Pin and popup code lifted from the prototype (decision 6). */
export function TripMap({ day, hot, onHot }: Props) {
  const container = useRef<HTMLDivElement>(null);
  const map = useRef<maplibregl.Map | null>(null);
  const markers = useRef<maplibregl.Marker[]>([]);
  const [ready, setReady] = useState(false);
  const [failed, setFailed] = useState(false);
  // The basemap, once we know whether CARTO's monthly allowance has room (backend/api/map.py).
  const [style, setStyle] = useState<maplibregl.StyleSpecification | string | null>(null);
  const [paused, setPaused] = useState(false);

  useEffect(() => {
    if (!isMetered(basemapUrl())) {
      setStyle(basemapStyle());
      return;
    }
    let live = true;
    void cartoAllowed().then((allowed) => {
      if (!live) return;
      setPaused(!allowed);
      setStyle(allowed ? basemapStyle() : blankStyle());
    });
    return () => {
      live = false;
    };
  }, []);

  useEffect(() => {
    if (!container.current || style === null) return;
    const m = new maplibregl.Map({
      container: container.current,
      style,
      transformRequest: (url) => {
        countRequest(url); // only counts; the request goes out unchanged
        return { url };
      },
      center: [day.hotel?.lon ?? 0, day.hotel?.lat ?? 0],
      zoom: 13,
      attributionControl: { compact: true },
    });
    m.addControl(new maplibregl.NavigationControl({ showCompass: false }), "bottom-right");
    m.on("load", () => {
      m.addSource("base-walk", { type: "geojson", data: emptyCollection() });
      m.addLayer({ id: "base-walk-fill", type: "fill", source: "base-walk", paint: { "fill-color": "#E0592A", "fill-opacity": 0.1 } });
      m.addLayer({
        id: "base-walk-line",
        type: "line",
        source: "base-walk",
        paint: { "line-color": "#E0592A", "line-width": 2, "line-dasharray": [2, 2] },
      });
      m.addSource("route", { type: "geojson", data: emptyCollection() });
      m.addLayer({
        id: "route-casing",
        type: "line",
        source: "route",
        layout: { "line-cap": "round", "line-join": "round" },
        paint: { "line-color": "#FFFCF6", "line-width": 7 },
      });
      m.addLayer({
        id: "route-line",
        type: "line",
        source: "route",
        layout: { "line-cap": "round", "line-join": "round" },
        paint: { "line-color": "#13213C", "line-width": 3, "line-dasharray": [1.5, 1.8] },
      });
      setReady(true);
    });
    m.on("error", () => setFailed((f) => f || !m.loaded()));
    map.current = m;
    return () => {
      m.remove();
      flush();
    };
    // Made once its style is known; the day is drawn by the effect below.
  }, [style]);

  useEffect(() => {
    const m = map.current;
    if (!m || !ready) return;
    markers.current.forEach((marker) => marker.remove());
    markers.current = [];
    const bounds = new maplibregl.LngLatBounds();

    if (day.hotel) {
      const el = document.createElement("div");
      el.className = "wp-hotel";
      el.innerHTML = "<span>H</span>";
      markers.current.push(
        new maplibregl.Marker({ element: el })
          .setLngLat([day.hotel.lon, day.hotel.lat])
          .setPopup(popup(day.hotel.name, "Your base"))
          .addTo(m),
      );
      bounds.extend([day.hotel.lon, day.hotel.lat]);
    }
    for (const stop of day.stops) {
      const el = document.createElement("div");
      el.className = "wp-pin";
      el.dataset.sequence = String(stop.sequence);
      el.textContent = String(stop.sequence);
      el.addEventListener("mouseenter", () => onHot(stop.sequence));
      el.addEventListener("mouseleave", () => onHot(null));
      markers.current.push(
        new maplibregl.Marker({ element: el })
          .setLngLat([stop.place.lon, stop.place.lat])
          .setPopup(popup(stop.place.name, `${stop.arrival.slice(0, 5)}–${stop.departure.slice(0, 5)} · ${stop.meal ?? stop.place.category}`))
          .addTo(m),
      );
      bounds.extend([stop.place.lon, stop.place.lat]);
    }

    const hotel = day.hotel ? [[day.hotel.lon, day.hotel.lat]] : [];
    const path = [...hotel, ...day.stops.map((s) => [s.place.lon, s.place.lat]), ...hotel];
    (m.getSource("route") as GeoJSONSource).setData(
      path.length > 1
        ? { type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: path } }
        : emptyCollection(),
    );
    (m.getSource("base-walk") as GeoJSONSource).setData(
      day.hotel ? circle([day.hotel.lon, day.hotel.lat], BASE_WALK_KM) : emptyCollection(),
    );
    if (!bounds.isEmpty()) {
      m.fitBounds(bounds, { padding: 70, maxZoom: 15.5, duration: 600 });
    }
  }, [day, ready, onHot]);

  useEffect(() => {
    for (const marker of markers.current) {
      const el = marker.getElement();
      el.classList.toggle("is-hot", el.dataset.sequence === String(hot));
    }
  }, [hot]);

  return (
    <div className="relative h-full w-full">
      <div ref={container} className="h-full w-full" />
      <div className="pointer-events-none absolute left-3 top-3 flex items-center gap-1.5 rounded-full bg-card/90 px-2.5 py-1 text-[11px] text-ink-2 shadow">
        <span className="h-3 w-3 rounded-full border-2 border-dashed border-coral bg-coral/15" />
        ten-minute walk from your base
      </div>
      {paused && (
        <div className="pointer-events-none absolute bottom-3 left-3 rounded-full bg-card/90 px-2.5 py-1 text-[11px] text-muted shadow">
          Street map paused for the rest of the month
        </div>
      )}
      {failed && (
        <div className="absolute inset-0 grid place-items-center bg-paper/80 text-sm text-muted">
          The map couldn't load.
        </div>
      )}
    </div>
  );
}

function popup(title: string, detail: string): maplibregl.Popup {
  const el = document.createElement("div");
  const b = document.createElement("b");
  b.textContent = title; // place names come from OSM: set as text, never as HTML
  const span = document.createElement("span");
  span.style.cssText = "display:block;color:#7A7263;font-size:12px";
  span.textContent = detail;
  el.append(b, span);
  return new maplibregl.Popup({ offset: 18, closeButton: false }).setDOMContent(el);
}

function emptyCollection(): GeoJSON.FeatureCollection {
  return { type: "FeatureCollection", features: [] };
}

/** A circle of `km` around a point, as a polygon (good enough at city scale). */
function circle([lon, lat]: [number, number], km: number): GeoJSON.Feature {
  const points: [number, number][] = [];
  for (let i = 0; i <= 64; i++) {
    const a = (i / 64) * 2 * Math.PI;
    points.push([lon + (km / (111.32 * Math.cos((lat * Math.PI) / 180))) * Math.cos(a), lat + (km / 110.57) * Math.sin(a)]);
  }
  return { type: "Feature", properties: {}, geometry: { type: "Polygon", coordinates: [points] } };
}
