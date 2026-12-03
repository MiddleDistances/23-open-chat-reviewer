import { Check, ClipboardCopy } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import type { EpisodeDetail, EventRecord, ResumeSurface, Session } from "../types";
import { projectName } from "./Common";

async function copyToClipboard(text: string): Promise<void> {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.opacity = "0";
  document.body.appendChild(textarea);
  textarea.select();
  const ok = document.execCommand("copy");
  document.body.removeChild(textarea);
  if (!ok) {
    throw new Error("clipboard copy is unavailable");
  }
}

function clipText(value: string, maxChars: number): string {
  const cleaned = value.trim();
  if (cleaned.length <= maxChars) return cleaned;
  return `${cleaned.slice(0, maxChars).trimEnd()}…`;
}

export function buildResumeHandoffPrompt(surface: ResumeSurface): string {
  const location = surface.locations[0];
  const project = projectName(location?.project_name ?? surface.project_name);
  const lines: string[] = [
    `Pick up this prior work thread: ${surface.concept}`,
    "",
    `Project: ${project}`,
  ];
  if (location?.cwd) lines.push(`Workspace: ${location.cwd}`);
  if (location?.machine_name) lines.push(`Last machine: ${location.machine_name}`);
  if (surface.providers.length > 0) lines.push(`Prior agents: ${surface.providers.join(", ")}`);
  lines.push(`Last activity: ${surface.last_activity_at}`);
  lines.push(`Current state (model summary — verify against archive): ${surface.current_state}`);
  lines.push("", `Long-term goal: ${surface.long_term_goal}`);
  lines.push(`Where it stopped: ${surface.summary}`);
  if (surface.next_decision) {
    lines.push("", `Pending decision: ${surface.next_decision}`);
  }
  if (surface.next_moves.length > 0) {
    lines.push("", "Suggested next moves:");
    surface.next_moves.forEach((move, idx) => lines.push(`${idx + 1}. ${move}`));
  }
  if (surface.open_loops.length > 0) {
    lines.push("", "Open loops:");
    surface.open_loops.forEach((loop) => lines.push(`- ${loop}`));
  }
  if (surface.research_directions.length > 0) {
    lines.push("", "Research directions:");
    surface.research_directions.forEach((item) => lines.push(`- ${item}`));
  }
  lines.push(
    "",
    `Archive recall: verify exact evidence using MCP get_conversation_trace(session_id=${surface.root_session_id}) or find_prior_work(project="${project}") before acting on summary claims.`,
  );
  return lines.join("\n");
}

export function buildSessionHandoffPrompt(
  session: Session,
  events?: EventRecord[] | null,
): string {
  const project = projectName(session.project);
  const lines: string[] = [
    `Continue from archived ${session.provider} session #${session.id}: ${session.title || project}`,
    "",
    `Project: ${project}`,
  ];
  if (session.cwd) lines.push(`Workspace: ${session.cwd}`);
  lines.push(`Session ID: ${session.id} (${session.external_id})`);
  if (session.started_at || session.ended_at) {
    lines.push(`Time span: ${session.started_at ?? "unknown"} — ${session.ended_at ?? "unknown"}`);
  }
  if (events && events.length > 0) {
    const firstUser = events.find(
      (event) => event.role === "user" && event.units.some((unit) => unit.text.trim()),
    );
    const lastText = [...events]
      .reverse()
      .find((event) => event.units.some((unit) => unit.text.trim()));
    if (firstUser) {
      const text = firstUser.units.map((u) => u.text).join("\n");
      lines.push("", `Initial request excerpt:\n${clipText(text, 400)}`);
    }
    if (lastText && lastText.id !== firstUser?.id) {
      const text = lastText.units.map((u) => u.text).join("\n");
      lines.push("", `Latest activity excerpt (${lastText.role ?? lastText.event_type}):\n${clipText(text, 500)}`);
    }
  }
  lines.push(
    "",
    `Archive recall: inspect exact evidence with MCP get_conversation_trace(session_id=${session.id}) or read_prior_work before making assumptions.`,
  );
  return lines.join("\n");
}

export function buildEpisodeHandoffPrompt(episode: EpisodeDetail): string {
  const project = projectName(episode.project);
  const lines: string[] = [
    `Continue from archived ${episode.provider} episode: ${episode.goal || "Inferred episode"}`,
    "",
    `Project: ${project}`,
    `Evidence state: ${episode.evidence_state} (${episode.attempt_count} attempts, ${episode.error_count} errors)`,
    `Session ID: ${episode.session_id} (events ${episode.first_event_id}–${episode.last_event_id})`,
    "",
    "Episode evidence excerpt:",
    clipText(episode.document, 1200),
    "",
    `Archive recall: inspect original surrounding events with MCP read_prior_work(session_id=${episode.session_id}, anchor_event_id=${episode.first_event_id}).`,
  ];
  return lines.join("\n");
}

export function CopyHandoffButton({
  getPrompt,
  label = "Copy handoff",
  className = "button",
}: {
  getPrompt: () => string;
  label?: string;
  className?: string;
}) {
  const [status, setStatus] = useState<"idle" | "copied" | "error">("idle");
  const timerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    };
  }, []);

  async function handleCopy() {
    try {
      await copyToClipboard(getPrompt());
      setStatus("copied");
    } catch {
      setStatus("error");
    }
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => setStatus("idle"), 2000);
  }

  return (
    <button
      type="button"
      className={className}
      onClick={() => void handleCopy()}
      aria-live="polite"
    >
      {status === "copied" ? <Check size={15} /> : <ClipboardCopy size={15} />}
      <span>
        {status === "copied" ? "Handoff copied" : status === "error" ? "Copy failed" : label}
      </span>
    </button>
  );
}
