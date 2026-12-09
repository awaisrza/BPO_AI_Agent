/**
 * Calling-hours parsing for the GPU scheduler.
 *
 * Org settings store free text (Settings → Organization):
 *   timezone:      "US Eastern (ET)", "Pacific", "America/Chicago", "UTC", ...
 *   calling_hours: "9:00 AM – 8:00 PM", "Mon–Fri 9am-5pm", "Mon-Sat 08:00-21:00", "24/7"
 *
 * Pure functions only (no I/O) so they are easy to test.
 */

export type CallingWindow = {
  /** Days the window applies to, 0 = Sunday … 6 = Saturday. */
  days: number[];
  /** Minutes after local midnight. */
  startMin: number;
  /** Minutes after local midnight; may be < startMin for overnight windows. */
  endMin: number;
  allDay: boolean;
};

const ALL_DAYS = [0, 1, 2, 3, 4, 5, 6];

const TZ_ALIASES: [RegExp, string][] = [
  [/\b(eastern|et|est|edt)\b/i, "America/New_York"],
  [/\b(central|ct|cst|cdt)\b/i, "America/Chicago"],
  [/\b(mountain|mt|mst|mdt)\b/i, "America/Denver"],
  [/\barizona\b/i, "America/Phoenix"],
  [/\b(pacific|pt|pst|pdt)\b/i, "America/Los_Angeles"],
  [/\b(alaska|akst|akdt)\b/i, "America/Anchorage"],
  [/\b(hawaii|hst)\b/i, "Pacific/Honolulu"],
  [/\b(pakistan|pkt)\b/i, "Asia/Karachi"],
  [/\b(india|ist)\b/i, "Asia/Kolkata"],
  [/\b(philippines|pht)\b/i, "Asia/Manila"],
  [/\b(uk|gmt|bst|london)\b/i, "Europe/London"],
  [/\b(utc)\b/i, "UTC"],
];

function isValidTimeZone(tz: string): boolean {
  try {
    new Intl.DateTimeFormat("en-US", { timeZone: tz });
    return true;
  } catch {
    return false;
  }
}

/** Map the org's free-text timezone to an IANA zone (default US Eastern). */
export function resolveTimeZone(raw: string | null | undefined): string {
  const text = (raw ?? "").trim();
  if (!text) return "America/New_York";
  if (text.includes("/") && isValidTimeZone(text)) return text;
  for (const [pattern, zone] of TZ_ALIASES) {
    if (pattern.test(text)) return zone;
  }
  return isValidTimeZone(text) ? text : "America/New_York";
}

const DAY_NAMES: Record<string, number> = {
  sun: 0, sunday: 0,
  mon: 1, monday: 1,
  tue: 2, tues: 2, tuesday: 2,
  wed: 3, wednesday: 3,
  thu: 4, thur: 4, thurs: 4, thursday: 4,
  fri: 5, friday: 5,
  sat: 6, saturday: 6,
};

function dayRange(from: number, to: number): number[] {
  const out: number[] = [];
  let d = from;
  for (let i = 0; i < 7; i++) {
    out.push(d);
    if (d === to) break;
    d = (d + 1) % 7;
  }
  return out;
}

function parseDays(text: string): number[] | null {
  const lower = text.toLowerCase();
  if (/\bweekdays?\b/.test(lower)) return [1, 2, 3, 4, 5];
  if (/\bweekends?\b/.test(lower)) return [0, 6];
  if (/\b(daily|every ?day|7 days)\b/.test(lower)) return ALL_DAYS;

  const name = "(sun(?:day)?|mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:r(?:s(?:day)?)?)?|fri(?:day)?|sat(?:urday)?)";
  const range = new RegExp(`\\b${name}\\s*(?:-|–|—|to|thru|through)\\s*${name}\\b`, "i");
  const m = lower.match(range);
  if (m) {
    const a = DAY_NAMES[m[1]];
    const b = DAY_NAMES[m[2]];
    if (a !== undefined && b !== undefined) return dayRange(a, b);
  }

  const singles = [...lower.matchAll(new RegExp(`\\b${name}\\b`, "gi"))]
    .map((x) => DAY_NAMES[x[1].toLowerCase()])
    .filter((d): d is number => d !== undefined);
  if (singles.length) return [...new Set(singles)].sort();
  return null;
}

/** "9", "9:30", "9am", "9:30 PM", "21:00", "noon", "midnight" → minutes after midnight. */
function parseTime(token: string, fallbackMeridiem?: "am" | "pm"): number | null {
  const t = token.trim().toLowerCase().replace(/\./g, "");
  if (t === "noon") return 12 * 60;
  if (t === "midnight") return 0;
  const m = t.match(/^(\d{1,2})(?::(\d{2}))?\s*(am|pm|a|p)?$/);
  if (!m) return null;
  let hour = Number(m[1]);
  const minute = m[2] ? Number(m[2]) : 0;
  if (minute > 59) return null;
  let meridiem = m[3] ? (m[3].startsWith("a") ? "am" : "pm") : undefined;
  if (!meridiem && !m[2] && fallbackMeridiem) meridiem = fallbackMeridiem;
  if (meridiem) {
    if (hour < 1 || hour > 12) return null;
    if (hour === 12) hour = 0;
    if (meridiem === "pm") hour += 12;
  } else if (hour > 24) {
    return null;
  }
  return (hour % 24) * 60 + minute + (hour === 24 ? 24 * 60 : 0);
}

/**
 * Parse calling hours. Returns null when the text can't be understood — the
 * scheduler then treats it as "always on while a campaign is running" so a typo
 * never stops live calling.
 */
export function parseCallingHours(raw: string | null | undefined): CallingWindow | null {
  const text = (raw ?? "").trim();
  if (!text) return null;
  const days = parseDays(text) ?? ALL_DAYS;
  if (/\b(24\s*\/\s*7|24 ?hours?|all day|anytime|always)\b/i.test(text)) {
    return { days, startMin: 0, endMin: 24 * 60, allDay: true };
  }

  const timeTok = "(noon|midnight|\\d{1,2}(?::\\d{2})?\\s*(?:a\\.?m\\.?|p\\.?m\\.?|a|p)?)";
  const range = new RegExp(`${timeTok}\\s*(?:-|–|—|to|until|till)\\s*${timeTok}`, "i");
  const m = text.match(range);
  if (!m) return null;

  // "9-5" → 9 AM – 5 PM; "9am-5" → 5 PM.
  let end = parseTime(m[2]);
  let start = parseTime(m[1]);
  const endHasMeridiem = /[ap]/i.test(m[2]) || /noon|midnight/i.test(m[2]);
  const startHasMeridiem = /[ap]/i.test(m[1]) || /noon|midnight/i.test(m[1]);
  if (!startHasMeridiem && endHasMeridiem && start !== null && end !== null) {
    const asAm = parseTime(m[1], "am");
    const asPm = parseTime(m[1], "pm");
    start = asAm !== null && asAm < end ? asAm : asPm ?? start;
  }
  if (!endHasMeridiem && !/:/.test(m[2]) && start !== null && end !== null && end <= start) {
    end = parseTime(m[2], "pm");
  }
  if (start === null || end === null || start === end) return null;
  return { days, startMin: start, endMin: end, allDay: false };
}

/** Local weekday (0–6) and minutes after midnight for `now` in `timeZone`. */
export function localClock(now: Date, timeZone: string): { day: number; minute: number } {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone,
    weekday: "short",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).formatToParts(now);
  const get = (type: string) => parts.find((p) => p.type === type)?.value ?? "";
  const day = DAY_NAMES[get("weekday").toLowerCase()] ?? 0;
  const minute = (Number(get("hour")) % 24) * 60 + Number(get("minute"));
  return { day, minute };
}

function inWindowAt(window: CallingWindow, day: number, minute: number): boolean {
  if (window.allDay) return window.days.includes(day);
  if (window.startMin < window.endMin) {
    return window.days.includes(day) && minute >= window.startMin && minute < window.endMin;
  }
  // Overnight window, e.g. 6 PM – 2 AM: the late part belongs to the previous day.
  if (minute >= window.startMin) return window.days.includes(day);
  if (minute < window.endMin) return window.days.includes((day + 6) % 7);
  return false;
}

/**
 * True when calling is allowed at `now`, or will be within `leadMinutes`
 * (so the GPU is warm before the first dial).
 */
export function isWithinCallingHours(
  callingHours: string | null | undefined,
  timezone: string | null | undefined,
  now: Date,
  leadMinutes = 0,
): boolean {
  const window = parseCallingHours(callingHours);
  if (!window) return true;
  const zone = resolveTimeZone(timezone);
  const { day, minute } = localClock(now, zone);
  if (inWindowAt(window, day, minute)) return true;
  if (leadMinutes > 0) {
    const later = localClock(new Date(now.getTime() + leadMinutes * 60_000), zone);
    return inWindowAt(window, later.day, later.minute);
  }
  return false;
}

export function describeCallingWindow(callingHours: string | null | undefined): string {
  const w = parseCallingHours(callingHours);
  if (!w) return "not understood — GPU stays on while a campaign runs";
  const names = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  const days = w.days.length === 7 ? "every day" : w.days.map((d) => names[d]).join(", ");
  if (w.allDay) return `all day, ${days}`;
  const fmt = (m: number) => {
    const h = Math.floor(m / 60) % 24;
    const mm = String(m % 60).padStart(2, "0");
    const ap = h < 12 ? "AM" : "PM";
    return `${h % 12 === 0 ? 12 : h % 12}:${mm} ${ap}`;
  };
  return `${fmt(w.startMin)} – ${fmt(w.endMin)}, ${days}`;
}
