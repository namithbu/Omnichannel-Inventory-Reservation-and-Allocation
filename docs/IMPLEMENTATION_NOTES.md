# Implementation notes

A running log, written during the build. One entry per phase: what was built, what deviated from
`DESIGN.md` and why, and anything surprising. Design changes are made in `DESIGN.md` first (see its §13).

## Phase 0 — Setup (2026-11-27)
- Git repository initialised on `main`; `.gitattributes` forces LF so scripts work inside Linux containers.
- Problem-statement PDFs are git-ignored (the rules forbid sharing them).
- Project kept in its current folder; app code is copied into images at build time and Postgres data
  lives in a Docker-managed volume, so OneDrive syncing does not touch container data.

## Phase 1 — Design
- See `DESIGN.md`. Review corrections are listed in `DESIGN.md` §13.
