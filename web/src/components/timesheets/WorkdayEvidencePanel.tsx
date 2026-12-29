import { Clock3, FileCode2, GitCommitHorizontal, MessageSquareText, Sparkles } from "lucide-react";
import { queryString, useApi } from "../../api";
import AnnotationPanel from "../AnnotationPanel";
import { Badge, ErrorNotice, Loading, formatDate, formatDuration, formatHours, formatNumber } from "../Common";

interface HumanBlockProject {
  project: string;
  seconds: number;
  anchor_count: number;
}

interface HumanBlock {
  started_at: string;
  ended_at: string;
  exact_seconds: number;
  prompt_count: number;
  commit_count: number;
  projects: HumanBlockProject[];
}

interface UnrecordedGap {
  started_at: string;
  ended_at: string;
  gap_seconds: number;
  following_prompts: number;
  following_projects: string[];
}

export interface DayWorkEvidence {
  date: string;
  timezone: string;
  algorithm_version: number;
  parameters: {
    steer_gap_minutes: number;
    monitor_gap_minutes: number;
    touch_pad_minutes: number;
    tail_cap_minutes: number;
  };
  total_seconds: number;
  blocks: HumanBlock[];
  project_totals: Array<{ project: string; seconds: number }>;
  deliverables: {
    human_prompts: number;
    git_commits: number;
    episodes_count: number;
    error_episodes: number;
    files_touched_count: number;
    sample_files: string[];
  };
  unrecorded_gaps: UnrecordedGap[];
}

function formatClockRange(startedAt: string, endedAt: string): string {
  const fmt = new Intl.DateTimeFormat("en-AU", { hour: "2-digit", minute: "2-digit", hour12: false });
  const start = new Date(startedAt);
  const end = new Date(endedAt);
  if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime())) return `${startedAt}–${endedAt}`;
  return `${fmt.format(start)}–${fmt.format(end)}`;
}

export default function WorkdayEvidencePanel({ date }: { date: string }) {
  const { data, loading, error } = useApi<DayWorkEvidence>(
    `/api/timesheets/day-evidence?${queryString({ day: date })}`,
  );

  return (
    <section className="panel workday-evidence-panel" aria-label={`Workday evidence for ${date}`}>
      <div className="timesheet-section-heading compact">
        <div>
          <span className="eyebrow">3-layer workday evidence (v4 human-anchored)</span>
          <h2>{formatDate(date)} · {data ? formatHours(data.total_seconds) : "…"}</h2>
          <p>
            Layer 1 records hard human-anchored blocks (20m steering / 60m monitored run / 15m tail,
            additive across parallel projects). Layer 2 shows deliverables and daytime gaps. Layer 3
            stores optional human-attested off-chat notes separately from archive time.
          </p>
        </div>
      </div>

      {loading ? <Loading label="Calculating human-anchored day evidence" /> : null}
      {error ? <ErrorNotice message={error} /> : null}

      {data ? (
        <div className="workday-evidence-grid">
          <div className="workday-evidence-main">
            <div className="workday-deliverables-strip">
              <div>
                <MessageSquareText size={15} />
                <strong>{formatNumber(data.deliverables.human_prompts)}</strong>
                <span>root human prompts</span>
              </div>
              <div>
                <GitCommitHorizontal size={15} />
                <strong>{formatNumber(data.deliverables.git_commits)}</strong>
                <span>git commits</span>
              </div>
              <div>
                <Sparkles size={15} />
                <strong>{formatNumber(data.deliverables.episodes_count)}</strong>
                <span>work episodes ({formatNumber(data.deliverables.error_episodes)} with errors)</span>
              </div>
              <div>
                <FileCode2 size={15} />
                <strong>{formatNumber(data.deliverables.files_touched_count)}</strong>
                <span>files touched</span>
              </div>
            </div>

            <div className="workday-blocks">
              <h3>Recorded human-anchored blocks</h3>
              {data.blocks.length === 0 ? (
                <p className="muted-note">No root human prompts or commits recorded on this day.</p>
              ) : (
                <ul className="workday-block-list">
                  {data.blocks.map((block) => (
                    <li key={`${block.started_at}-${block.ended_at}`} className="workday-block-item">
                      <div className="workday-block-header">
                        <strong>
                          <Clock3 size={14} /> {formatClockRange(block.started_at, block.ended_at)}
                        </strong>
                        <Badge>{formatHours(block.exact_seconds)}</Badge>
                        <small>
                          {formatNumber(block.prompt_count)} prompts
                          {block.commit_count > 0 ? ` · ${formatNumber(block.commit_count)} commits` : ""}
                        </small>
                      </div>
                      <div className="workday-block-projects">
                        {block.projects.map((item) => (
                          <span key={item.project} className="workday-project-pill">
                            {item.project} · {formatDuration(item.seconds)}
                          </span>
                        ))}
                      </div>
                    </li>
                  ))}
                </ul>
              )}
            </div>

            {data.unrecorded_gaps.length > 0 ? (
              <div className="workday-gaps">
                <h3>Daytime gaps between recorded blocks</h3>
                <p className="muted-note">
                  Unrecorded intervals where off-chat prep, testing, reading, or meetings may have
                  led into the next targeted block. Log context on the right without altering archive time.
                </p>
                <ul>
                  {data.unrecorded_gaps.map((gap) => (
                    <li key={`${gap.started_at}-${gap.ended_at}`}>
                      <strong>{formatClockRange(gap.started_at, gap.ended_at)}</strong>
                      {" "}({formatDuration(gap.gap_seconds)}) before {formatNumber(gap.following_prompts)} prompts
                      {gap.following_projects.length > 0 ? ` on ${gap.following_projects.join(", ")}` : ""}
                    </li>
                  ))}
                </ul>
              </div>
            ) : null}
          </div>

          <aside className="workday-evidence-notes">
            <h3>Human-attested off-chat work</h3>
            <p className="muted-note">
              Saved separately from archive-derived hours (e.g. off-chat testing, design, meetings).
            </p>
            <AnnotationPanel targetType="workday" targetKey={date} />
          </aside>
        </div>
      ) : null}
    </section>
  );
}
