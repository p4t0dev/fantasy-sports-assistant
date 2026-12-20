import type { PlayoffStanding } from "@/lib/types";

// Where the user stands in a league's playoffs, as the backend works it out
// from Sleeper's brackets (functions/playoffs.py). One tone per kind of race,
// so a title run and a toilet bowl never look alike at a glance.

function tone(p: PlayoffStanding): string {
  // Colour only where it says something: still in the race reads in ink,
  // a finished season fades back like an archived league.
  if (!p.alive) return "bg-raised text-muted border-line";
  if (p.stakes === "title") return "bg-highlight text-on-highlight border-transparent";
  return "bg-raised text-ink border-line";
}

function icon(p: PlayoffStanding): string {
  if (!p.alive) return p.final_place === 1 ? "" : "✕";
  if (p.stakes === "title") return "🏆";
  if (p.stakes === "toilet") return "🚽";
  return "◆";
}

/** A small tag: "🏆 Titelrennen · Halbfinale". */
export function PlayoffBadge({ playoff }: { playoff?: PlayoffStanding | null }) {
  if (!playoff) return null;
  return (
    <span
      className={`inline-flex items-center gap-1 px-1.5 py-0.5 text-[11px] font-bold border ${tone(playoff)}`}
    >
      {icon(playoff)} {playoff.label}
    </span>
  );
}

/** What the playoffs mean for the page below, in one or two lines. */
export function PlayoffBanner({
  playoff,
  page,
}: {
  playoff?: PlayoffStanding | null;
  page: "lineup" | "waivers";
}) {
  if (!playoff) return null;
  const weeks = playoff.weeks.length
    ? `W${playoff.weeks[0]}${playoff.weeks.length > 1 ? `–W${playoff.weeks[playoff.weeks.length - 1]}` : ""}`
    : null;
  let text: string;
  if (!playoff.alive) {
    text =
      page === "lineup"
        ? "Für dich ist die Saison in dieser Liga vorbei — die Aufstellung zählt nicht mehr."
        : "Für dich ist die Saison in dieser Liga vorbei. Die Wochenprognose zählt hier nicht mehr; ein Move lohnt nur noch für die nächste Saison.";
  } else if (!playoff.playing) {
    text =
      page === "lineup"
        ? `Freilos diese Woche — die Aufstellung zählt erst wieder in W${playoff.next_week}.`
        : `Freilos diese Woche: Waiver-Punkte zählen nur ${weeks}, die Wochen, die du noch spielst.`;
  } else if (playoff.stakes === "toilet") {
    text =
      "Toilet Bowl: wer weniger Punkte holt, kommt weiter Richtung letzter Platz — also wie immer auf maximale Punkte aufstellen.";
  } else {
    text =
      page === "waivers"
        ? `Waiver-Punkte zählen nur ${weeks}, die Wochen, die du noch spielst.`
        : playoff.stakes === "title"
        ? "Playoff-Spiel diese Woche: verlieren heißt raus aus dem Titelrennen."
        : "Platzierungsspiel diese Woche.";
  }
  return (
    <div className="panel px-3 py-2.5 flex flex-wrap items-center gap-x-3 gap-y-1.5">
      <PlayoffBadge playoff={playoff} />
      <span className="text-sm text-ink-soft">{text}</span>
    </div>
  );
}
