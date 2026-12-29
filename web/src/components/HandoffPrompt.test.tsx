import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ResumeSurface } from "../types";
import { CopyHandoffButton, buildResumeHandoffPrompt } from "./HandoffPrompt";

afterEach(() => cleanup());

const sampleSurface: ResumeSurface = {
  id: 1,
  root_session_id: 42,
  concept: "Upgrade MCP recall tools",
  long_term_goal: "Give coding agents fast, accurate archive recall.",
  summary: "Added list_projects and date filters; UI handoff remains.",
  current_state: "ready",
  next_decision: null,
  next_moves: ["Add Copy handoff button", "Run bun test"],
  research_directions: [],
  open_loops: ["Restart MCP service"],
  confidence: "high",
  last_activity_at: "2026-12-03T04:00:00Z",
  generated_at: "2026-12-03T04:05:00Z",
  project_name: "open-chat-reviewer",
  repository_url: null,
  providers: ["codex", "claude"],
  locations: [
    {
      session_id: 42,
      provider: "codex",
      cwd: "/workspace/open-chat-reviewer",
      active_at: "2026-12-03T04:00:00Z",
      machine_name: "workstation",
      project_name: "open-chat-reviewer",
      repository_url: null,
    },
  ],
};

describe("HandoffPrompt", () => {
  it("formats a grounded resume handoff prompt with MCP recall guidance", () => {
    const prompt = buildResumeHandoffPrompt(sampleSurface);
    expect(prompt).toContain("Upgrade MCP recall tools");
    expect(prompt).toContain("Project: open-chat-reviewer");
    expect(prompt).toContain("session_id=42");
    expect(prompt).toContain("1. Add Copy handoff button");
    expect(prompt).toContain("- Restart MCP service");
  });

  it("copies the prompt to clipboard and shows confirmation", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    render(<CopyHandoffButton getPrompt={() => buildResumeHandoffPrompt(sampleSurface)} />);
    fireEvent.click(screen.getByRole("button", { name: "Copy handoff" }));

    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    expect(writeText.mock.calls[0][0]).toContain("session_id=42");
    expect(await screen.findByText("Handoff copied")).toBeInTheDocument();
  });
});
