# Windows and fresh search implementation plan

> Execute the independent collector and desktop packaging domains in parallel. Integrate shared runtime changes in the primary worker. Review the resulting branch before publication.

**Goal** Deliver authenticated latest-first collection and a working Windows release.

**Architecture** Structured HTTP search feeds the existing staged pipeline. The Windows controller starts an isolated server process from the same frozen application runtime.

**Spec** `docs/superpowers/specs/2026-11-08-windows-fresh-search-design.md`

## Task 1. HTTP collection and publication timestamps

- [ ] Add an independently testable Mtop search client with bounded pages, create/desc sorting, timeout handling, one token-renewal retry and explicit auth/verification errors.
- [ ] Parse item IDs, title, displayed price, images, seller/location and publication timestamps from supported JSON structures, excluding recommendation and navigation entries.
- [ ] Integrate the client into XianyuAdapter with constructor options for backend, page count, interval and guarded cookie updates.
- [ ] Keep explicit browser collection usable, request latest sorting through real browser interactions or observed response data, and preserve publication timestamps in its parser.
- [ ] Add regression cases and run collector tests.

## Task 2. Pipeline, settings and fresh-listing presentation

- [ ] Add validated search settings, update account settings fields and environment examples.
- [ ] Persist publication timestamps for old/new listings. Prioritize newly discovered candidates within the existing bounded detail budget.
- [ ] Use configured defaults for new tasks, with five-minute/zero-jitter fresh-install defaults.
- [ ] Display publication and discovery times separately. Add latest-publication sort and a ten-minute filter preserving list navigation context.
- [ ] Verify the actual authenticated search response when current credentials permit it and record limits of that validation.

## Task 3. Windows runtime and packaging

- [ ] Implement `goodprice/desktop.py` and a small packaging entry point with loopback readiness, a control window, single-instance behavior and owned-child cleanup.
- [ ] Store all writable desktop files in the chosen data directory. Set browser/profile/media paths explicitly.
- [ ] Add PyInstaller spec, Windows build script, per-user Inno installer and artifact checksums.
- [ ] Build a portable runtime, launch it with isolated data and restricted PATH, and verify executable behavior and packaged browser/media tools.

## Task 4. Release integration

- [ ] Update version to 0.3.0, lock files, install instructions and changelog with the final behavior and tested scope.
- [ ] Extend release CI with Windows packaging and frozen smoke validation.
- [ ] Run lint, full regression suite, Docker checks where relevant and an independent review.
- [ ] Commit, publish source/tag/release assets, attach any created PR, and monitor CI until the release is usable.

## Review focus

- An expired or replaced cookie must never be overwritten by a late token renewal.
- Unknown publication time remains unknown and cannot match a ten-minute publication filter.
- Existing tasks retain their stored interval and state through migration and Windows upgrades.
- Desktop shutdown and repeated double-clicks preserve single-process ownership of each data directory.
- Frozen artifacts must resolve templates, browser executables and media tools without development-machine paths.
