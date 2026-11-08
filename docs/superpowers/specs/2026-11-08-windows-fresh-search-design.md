# Windows distribution and fresh-listing collection

The user requested a survey of browser-free Xianyu collection, investigation of listings published within ten minutes, and a Windows EXE or installer published as a GitHub Release.

## Implementation decisions

Use the prior audited fixes at commit 5963746 as the base. The new release is v0.3.0. These choices are implementation decisions made for this request.

Search will use authenticated Mtop HTTP requests with latest-publication sorting and bounded pagination. Keep a configurable browser backend for compatibility. Detail and seller enrichment continue through the existing browser adapter. Retain the platform interval and explicit authentication and verification failures. Token renewal may retry once. Server-denied verification requires user action. Do not remove risk cookies or attempt verification bypasses.

Persist actual publication timestamps from supported response fields. Preserve unknown timestamps. Backfill missing publication times when later observations provide them. Show publication time and discovery time separately, provide newest-publication ordering and a ten-minute publication filter. Search candidates enter storage before AI analysis. New candidates receive detail work ahead of the carried backlog. New installations use a five-minute default interval with zero random jitter. Existing task intervals and persisted overrides remain intact. New task forms use the configured default.

The alternative of keeping DOM-only default search lacks the required sorting and timestamps. Fully replacing detail, SKU and seller extraction with undocumented APIs would broaden this release beyond the verified information available. The selected approach uses structured HTTP search and retains the current enrichment paths.

Windows assets use a PyInstaller onedir runtime with a small native control window. Distribute the same runtime as a portable ZIP and an Inno Setup per-user installer. Include Chromium and dependencies. The first public Windows package omits third-party FFmpeg; optional builds accept a licensed media-tools directory, and users may install tools in their data directory. Store settings, SQLite, profile, logs and cache together under LocalAppData/SecondEye. An explicit data-directory option supports validation and existing-directory reuse. Automatically open the local management UI after readiness. Repeated launches reopen the current instance. Graceful shutdown precedes owned-process-tree cleanup. Bind the desktop server to loopback.

A onefile build would unpack the large browser payload on launch. A Docker-only launcher would still require Docker installation. The onedir package offers predictable startup and carries the application runtime.

## Verification and publication

Exercise HTTP sorting, paging, timestamps in seconds/milliseconds/relative text, auth failures, token renewal and cookie update races with isolated fixtures. Verify unknown times cannot satisfy the ten-minute filter. Verify configured task defaults and candidate ordering. Run the complete existing suite and lint checks.

Build and launch the actual Windows artifact with an isolated Unicode-and-space data path and a restricted PATH. Check HTTP readiness, static assets, data persistence, duplicate launch, normal shutdown, Chromium launches and FFmpeg capabilities. Build the installer and checksums. Record unsigned status and tested Windows platform in release notes.

Publish source and assets with matching version/tag after validation. Extend the release workflow to reproduce Windows builds and upload assets. Watch the release checks through completion. Keep external notification channels off in live validation. Never include user data or credentials in artifacts.
