import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

/** Fixed-locale, UTC formatting keeps server and client output identical. */
export function formatDate(iso: string, opts: Intl.DateTimeFormatOptions = { day: "numeric", month: "short", year: "numeric" }) {
  return new Intl.DateTimeFormat("en-GB", { timeZone: "UTC", ...opts }).format(new Date(iso + (iso.length === 10 ? "T00:00:00Z" : "")));
}

export function formatDuration(totalSeconds: number) {
  const h = Math.floor(totalSeconds / 3600);
  const m = Math.floor((totalSeconds % 3600) / 60);
  const s = totalSeconds % 60;
  const pad = (n: number) => n.toString().padStart(2, "0");
  return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}

export function formatMinutes(totalSeconds: number) {
  const m = Math.max(1, Math.round(totalSeconds / 60));
  return `${m} min`;
}

export const todayISO = () => {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
};

export type TimeBasedGreeting = "Good Morning" | "Good Afternoon" | "Good Evening";

/** Computes a time-of-day greeting using the browser's local clock (`getHours()`). */
export function getTimeBasedGreeting(date: Date = new Date()): TimeBasedGreeting {
  const rawHour = date.getHours();
  const hour = Number.isFinite(rawHour) ? rawHour : new Date().getHours();
  if (hour < 12) return "Good Morning";
  if (hour < 17) return "Good Afternoon";
  return "Good Evening";
}

/** Formats the current browser-local calendar date shown under the dashboard greeting. */
export function formatDashboardDate(date: Date = new Date()): string {
  const validDate = Number.isFinite(date.getTime()) ? date : new Date();
  return new Intl.DateTimeFormat("en-GB", {
    weekday: "long",
    day: "numeric",
    month: "long",
    year: "numeric",
  }).format(validDate);
}

/** Builds a hydration-safe Church Admin greeting title preserving the church-name format. */
export function formatGreetingTitle(greeting: string, churchName?: string | null): string {
  const trimmedChurch = (churchName ?? "").trim();
  if (!greeting) {
    return trimmedChurch ? `${trimmedChurch}.` : "\u00A0";
  }
  return `${greeting}${trimmedChurch ? `, ${trimmedChurch}` : ""}.`;
}
