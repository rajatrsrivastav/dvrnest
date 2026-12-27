// Playback follows the viewer's local day. Tomorrow can be 23 or 25 hours away.
export function localStamp(seconds) {
  const instant = new Date(seconds * 1000);
  return new Date(instant - instant.getTimezoneOffset() * 60000).toISOString().slice(0, 19);
}

export function dayBounds(date) {
  const midnight = new Date(date + "T00:00:00");
  const start = midnight.getTime() / 1000;
  const end = midnight.setDate(midnight.getDate() + 1) / 1000;
  return { start, end };
}

export function segmentAt(segments, at) {
  return segments.find(s => s.start <= at && at < s.end);
}

export function markers(alerts, sightings) {
  const events = [
    ...alerts.map(a => ({ time: a.created_at, label: a.title, type: "alert" })),
    ...sightings.map(s => ({ time: s.started_at, label: s.object_type + " #" + s.track_id, type: "sighting", object: s.object_type })),
  ];
  return events.sort((a, b) => a.time - b.time);
}

// Three paths keep DOM work independent of the number of recordings.
export function chart(start, end, segments, events) {
  const x = t => Math.round(10000 * Math.max(0, Math.min(1, (t - start) / (end - start))));
  let alerts = "", sightings = "", ranges = "";
  for (const s of segments) {
    ranges += "M" + x(s.start) + " 20H" + Math.max(x(s.start) + 2, x(s.end));
  }
  for (const e of events) {
    if (e.time < start || e.time >= end) continue;
    if (e.type === "alert") alerts += "M" + x(e.time) + " 4v10";
    else sightings += "M" + x(e.time) + " 26v10";
  }
  return { ranges, alerts, sightings };
}
