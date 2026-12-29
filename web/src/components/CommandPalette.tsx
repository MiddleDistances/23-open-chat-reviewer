import { ArrowRight, Search, X } from "lucide-react";
import { useEffect, useMemo, useRef, useState, type ComponentType, type KeyboardEvent } from "react";
import { useNavigate } from "react-router-dom";
import type { Session } from "../types";
import { projectName } from "./Common";

export interface PaletteRoute {
  to: string;
  label: string;
  group: string;
  icon: ComponentType<{ size?: number }>;
}

interface PaletteOption {
  id: string;
  label: string;
  meta: string;
  to: string;
  icon?: ComponentType<{ size?: number }>;
}

export default function CommandPalette({
  open,
  onClose,
  routes,
}: {
  open: boolean;
  onClose: () => void;
  routes: PaletteRoute[];
}) {
  const navigate = useNavigate();
  const inputRef = useRef<HTMLInputElement | null>(null);
  const [query, setQuery] = useState("");
  const [selectedIndex, setSelectedIndex] = useState(0);
  const [recentSessions, setRecentSessions] = useState<Session[]>([]);

  useEffect(() => {
    if (!open) return;
    setQuery("");
    setSelectedIndex(0);
    const frame = window.requestAnimationFrame(() => inputRef.current?.focus());
    let active = true;
    fetch("/api/sessions?limit=8")
      .then((response) => (response.ok ? response.json() : []))
      .then((payload: unknown) => {
        if (active && Array.isArray(payload)) {
          setRecentSessions(payload as Session[]);
        }
      })
      .catch(() => {
        // Ignore offline/test fetch failures; route navigation stays available.
      });
    return () => {
      active = false;
      window.cancelAnimationFrame(frame);
    };
  }, [open]);

  const options = useMemo<PaletteOption[]>(() => {
    const trimmed = query.trim();
    const lowered = trimmed.toLowerCase();
    const items: PaletteOption[] = [];

    if (trimmed) {
      items.push({
        id: "search-query",
        label: `Search archive for “${trimmed}”`,
        meta: "Search",
        to: `/search?q=${encodeURIComponent(trimmed)}`,
        icon: Search,
      });
    }

    for (const route of routes) {
      if (
        !lowered ||
        route.label.toLowerCase().includes(lowered) ||
        route.group.toLowerCase().includes(lowered) ||
        route.to.toLowerCase().includes(lowered)
      ) {
        items.push({
          id: `route:${route.to}`,
          label: route.label,
          meta: route.group,
          to: route.to,
          icon: route.icon,
        });
      }
    }

    for (const session of recentSessions) {
      const title = session.title || projectName(session.project);
      const project = projectName(session.project);
      if (
        !lowered ||
        title.toLowerCase().includes(lowered) ||
        project.toLowerCase().includes(lowered) ||
        session.provider.toLowerCase().includes(lowered)
      ) {
        items.push({
          id: `session:${session.id}`,
          label: title,
          meta: `${session.provider} · ${project}`,
          to: `/trace/${session.id}`,
        });
      }
    }

    return items.slice(0, 14);
  }, [query, routes, recentSessions]);

  useEffect(() => {
    setSelectedIndex(0);
  }, [query]);

  if (!open) return null;

  function choose(option: PaletteOption) {
    onClose();
    navigate(option.to);
  }

  function handleKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === "Escape") {
      event.preventDefault();
      onClose();
    } else if (event.key === "ArrowDown") {
      event.preventDefault();
      setSelectedIndex((current) => (options.length ? (current + 1) % options.length : 0));
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      setSelectedIndex((current) =>
        options.length ? (current - 1 + options.length) % options.length : 0,
      );
    } else if (event.key === "Enter" && options[selectedIndex]) {
      event.preventDefault();
      choose(options[selectedIndex]);
    }
  }

  return (
    <div
      className="command-palette-backdrop"
      role="presentation"
      onClick={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        className="command-palette"
        role="dialog"
        aria-modal="true"
        aria-label="Quick navigation"
      >
        <div className="command-palette-input-row">
          <Search size={17} aria-hidden="true" />
          <input
            ref={inputRef}
            type="search"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            onKeyDown={handleKeyDown}
            placeholder="Jump to a view, recent session, or search the archive…"
            aria-label="Quick navigation query"
          />
          <button
            type="button"
            className="command-palette-close"
            onClick={onClose}
            aria-label="Close quick navigation"
          >
            <X size={16} />
          </button>
        </div>
        <div className="command-palette-list" role="listbox" aria-label="Quick navigation results">
          {options.map((option, index) => {
            const Icon = option.icon ?? ArrowRight;
            const active = index === selectedIndex;
            return (
              <button
                key={option.id}
                type="button"
                role="option"
                aria-selected={active}
                className={`command-palette-item ${active ? "is-active" : ""}`}
                onMouseEnter={() => setSelectedIndex(index)}
                onClick={() => choose(option)}
              >
                <span className="command-palette-item-main">
                  <Icon size={15} />
                  <span>{option.label}</span>
                </span>
                <small>{option.meta}</small>
              </button>
            );
          })}
          {options.length === 0 && (
            <div className="command-palette-empty">No matching pages or recent sessions.</div>
          )}
        </div>
        <div className="command-palette-footer">
          <span><kbd>↑</kbd><kbd>↓</kbd> navigate</span>
          <span><kbd>Enter</kbd> open</span>
          <span><kbd>Esc</kbd> close</span>
        </div>
      </div>
    </div>
  );
}
