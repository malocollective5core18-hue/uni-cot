# Remediation Log

## Reset only the tenant's configured course and preserve that configuration (2026-12-06)

- Finding: Reset assigned the full parsed institute workbook (`parsed.schedules`) to the tenant state, then selected the previous cohort only if it appeared and otherwise fell back to the first workbook cohort. This made every class appear in the timetable navigation and could replace the tenant's intended class. A second loss path was confirmed: `timetableStatePayload()` omits `configured_course`, and `api_timetable_state` rebuilt the persisted state without preserving the existing server-owned selection.
- Change: Resolve the configured course from the tenant state returned by the owner-checked timetable API, filter the source workbook to exactly that cohort (or exact configured module where present), and abort without saving if the selection has no unique source match. Permanent switches are overlaid only for that configured class. The tenant timetable-state API now carries forward its existing `configured_course` from the locked tenant row on ordinary schedule saves; it does not trust a client replacement value.
- Files touched: `templates/timetable/_scripts.html`, `mysite/core/views.py`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, reset displayed all cohorts in the workbook and state saves omitted the selected course setting. After, the reset helper selects only the saved tenant course and refuses missing/ambiguous matches; schedule saves preserve the database's course configuration. Added a Node parser regression proving the workbook can still parse multiple cohorts while reset selects only the saved class/module, and a query-bounded API regression that writes state without a client `configured_course`.
- Verification: Five focused timetable tests passed, including the multi-cohort source parse/configured-course filter and sparse-column parser. `.venv/bin/python -m compileall -q .`, `manage.py check`, `makemigrations --check --dry-run`, and `git diff --check` passed. `check --deploy` completed with five security warnings under local development settings. The owner state-save query-budget regression and full 307-test suite could not create their PostgreSQL test database because local PostgreSQL is unavailable; those database-backed assertions remain unexecuted.
- Remaining risk: Production reset behavior must be verified after deployment against the live tenant's saved course selection. No tenant data or production deployment has been changed.

## Match the stable branch cohort navigation behavior (2026-12-06)

- Finding: The supplied screenshot shows the selected `DCIT (140)` timetable heading and grid, plus every detected workbook cohort rendered as a large wraparound row of buttons above the grid. The cohort pills also have a real operational purpose: direct cohort switching and a live indication of today's next period, including venue and KIPO/HAKIPO or venue-change state. Removing them entirely would remove that status overview.
- Change: Restore the existing `stable/timetable-reset-tenant-binding` layout: show the cohort status pills beside the selected heading, with direct cohort selection and next-period venue/status badges. Re-render the overview with timetable updates and once a minute, matching that branch's behavior. Keep the parser and reset fixes from this branch unchanged.
- Files touched: `templates/timetable/_content.html`, `templates/timetable/_scripts.html`, `templates/timetable/_styles.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: `stable/timetable-reset-tenant-binding` at `fca66c0` always rendered all cohort pills; each showed its next period/venue state and selected the timetable when clicked. This branch now uses the same always-visible cohort navigation and 60-second badge refresh. The large cohort list is intentional for cross-cohort operational status and quick navigation.
- Verification: The two focused rendering tests passed and confirm the always-visible cohort pills, badge renderer, selected-class switching, and minute refresh used on the stable branch. `.venv/bin/python -m compileall -q .`, `manage.py check`, `makemigrations --check --dry-run`, and `git diff --check` passed. `check --deploy` completed with five local development security warnings. The full 307-test suite could not create its PostgreSQL test database because PostgreSQL is unavailable locally.
- Remaining risk: No browser session is available to capture the updated layout at production viewport sizes; production remains unchanged until a separate deployment.

## Map sparse workbook columns to timetable hour slots (2026-12-06)

- Finding: The supplied Render log shows the owner check and source workbook endpoints returning HTTP 200, followed by `PUT /api/timetable/state/` returning HTTP 400. The server rejects any schedule outside 14 slots (07:00–21:00). Reproducing the parser against the local 2026/2027 updated workbook showed that the HDAE timetable has 14 time headers in non-contiguous worksheet columns (for example B, D, F, G, H, J, L, M, N, O, P, R, T, U). The parser calculated `startSlot` as `physicalColumn - firstTimeColumn`; that produced slot 19 for the final 20:00 hour. The same workbook generated 62 out-of-range entries.
- Change: Resolve `startSlot` by the entry's index in the detected ordered time-column list. Calculate merged lesson duration by counting actual time columns inside the merge span. Cap the no-header fallback grid at the 14 supported hours. Reset continues restoring all parsed cohorts and retains its multi-cohort footer boundary fix.
- Files touched: `templates/timetable/_scripts.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the actual sample produced 2,807 entries across 207 cohorts with 62 invalid slot/duration pairs, including start slots 14, 16, and 19. After, it still produces 2,807 entries across 207 cohorts and has zero entries outside the API's 14-slot limit. Added a synthetic sparse-column regression covering a two-hour merged lesson and the final 20:00–21:00 slot.
- Verification: `.venv/bin/python -m compileall -q .`, `manage.py check`, `makemigrations --check --dry-run`, and `git diff --check` passed. Four focused timetable tests passed. `check --deploy` completed with five security warnings under local development settings. The full 307-test suite could not create its PostgreSQL test database because no local PostgreSQL connection is available; migration-history consistency could not be checked for the same reason.
- Remaining risk: The exact production workbook bytes were not available from the Render access log; the local institution sample reproduces the same course layout and sparse-header behavior. Production save success still needs verification after deployment.

## Prevent Reset from collapsing workbook cohorts after FET footers (2026-12-06)

- Finding: The tenant logs show a successful 654,971-byte timetable state response; the supplied timetable output places unrelated course prefixes under `BAE (60)`. Reproducing the reset parser against the local 2026/2027 updated workbook confirmed the cause: when estimating an unmerged Sunday row height, it scanned through the FET footer and next cohort heading, then skipped the new section header. The parser assigned all 2,787 entries to the first cohort. Reset also filtered the parsed source against the saved state's cohort labels, which would retain that already-collapsed single cohort after a reset.
- Change: Stop inferring a day block at FET footer, “back to the top”, institution title, or the next cohort heading; preserve each following cohort section. Reset now uses the entire parsed uploaded timetable. Permanent switches first match their saved cohort, then use a unique lesson/code/title/original-slot match when the saved cohort label was collapsed; ambiguous matches still abort without overwriting the schedule.
- Files touched: `templates/timetable/_scripts.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: The actual local `FIRST SEMESTER TEACHING TIMETABLE 20262027_21_11_2026_Updated.xlsx` parsed as 2,787 entries in one cohort (`BAE (60)`) before the fix. Afterward it parsed as 2,807 entries across 207 cohorts; `BAE (60)` contains its AEU entry and `BAME (32)` contains its AMU entry. A synthetic two-section workbook regression test exercises the Sunday/footer/cohort boundary and confirms reset uses every parsed schedule. A separate Node test confirms a unique permanent switch is retained even when its saved cohort was flattened to BAE.
- Verification: Five focused timetable tests passed. `compileall`, `manage.py check`, `makemigrations --check --dry-run`, and `git diff --check` passed. `manage.py check --deploy` reports six warnings under local dummy settings. The 306-test suite could not start because PostgreSQL is unavailable during test database creation; migration history consistency could not be checked for the same reason.
- Remaining risk: The provided Render log does not contain the production workbook contents; the parser reproduction uses the institution sample workbook in the local samples directory, which matches the displayed timetable pattern. A production browser verification remains necessary after deployment. If a saved permanent switch matches more than one source lesson, reset intentionally stops to avoid silently losing the switch.

## Match reset cohorts safely and restore temporary switches (2026-12-06)

- Finding: Reset selected source workbook rows with exact JavaScript string equality (`Set.has`), so equivalent cohort labels with different spacing or punctuation could produce an empty result and the message “The uploaded timetable no longer contains the currently configured cohort.” Its permanent-switch overlay also required the cohort text to match exactly. The schedule detail modal only showed its restore action for `swapType === 'permanent'`, leaving temporary swaps without a direct restore control.
- Change: Normalize cohort labels for exact matching, then allow a class-size suffix change only when it maps to one unique source cohort. If the fallback is ambiguous, Reset aborts without changing the timetable. Permanent switch preservation uses the same safe cohort identity and still requires a unique matching original lesson. Reset retains the selected cohort across formatting or class-size label changes. Renamed the action to “Restore original schedule” and enable it for both temporary and permanent paired switches.
- Files touched: `templates/timetable/_scripts.html`, `templates/timetable/_content.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, `CICT (140)` did not match `CICT(140)` via exact `Set.has`, and the restore button condition excluded temporary swaps. After, Node-backed regression tests confirm punctuation/spacing matching, unique class-size fallback, refusal of ambiguous matching, and restoration of both original lessons for temporary and permanent pairs. The rendered standalone timetable test confirms the renamed restore action and handler.
- Verification: Four focused Django tests passed. `compileall`, `manage.py check`, `makemigrations --check --dry-run`, and `git diff --check` passed. `manage.py check --deploy` reported six warnings under local dummy settings. The 305-test suite could not start because PostgreSQL is unavailable while Django creates the test database; migration history consistency could not be checked for the same reason.
- Remaining risk: No production workbook/browser session was available to verify the exact cohort labels in the live uploaded source. Ambiguous size-only cohort matches intentionally stop without resetting, and the full PostgreSQL-backed suite remains unrun. This change is not deployed.

## Enter timetable manager mode before opening the integrated admin view (2026-12-06)

- Finding: `release/production-lightweight-admin` already includes the Reset, Undo, and permanent-switch restore control markup and handlers from `fca66c0`. The integrated admin card first called `activateIntegratedTimetable(true)`, which launched `UniCotTimetable.init()` without waiting. For tenant pages initially rendered in reader mode, the admin card then separately performed the owner permission check and switched CSS/state to manager mode. The two asynchronous initialization paths could race, leaving `.timetable-reader` active; that mode explicitly hides Reset and Undo.
- Change: The Schedule and Venue Management card now completes the server-backed `setManagementAccess(true)` transition before displaying the integrated timetable, then opens the section without starting a competing initialization. Denied access still fails closed in reader mode and displays the permission diagnostic. Added a clear message if the timetable controller is unavailable, plus tests asserting permission-before-open ordering and the presence of the three requested controls/restore handler.
- Files touched: `templates/system_index.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the admin route started reader-mode initialization and owner authorization concurrently. After, the code awaits the owner session gate and server timetable authorization before revealing the view; manager CSS and `CAN_MANAGE` are set by the existing API-validated method before the admin view opens.
- Verification: Both targeted timetable navigation tests passed. `compileall`, `manage.py check`, `makemigrations --check --dry-run`, and `git diff --check` passed. `manage.py check --deploy` completed with six expected warnings for the local dummy settings. The full 303-test suite could not start because PostgreSQL is unavailable (`OperationalError` while creating the test database); migration history consistency could not be checked for the same reason.
- Remaining risk: No production browser session or Render runtime was available; actual live behavior still needs verification after deploying this branch. This fix does not weaken server-side authorization.

## Create lightweight admin release branch and defer Properties UI work (2026-12-05)

- Finding: The requested handoff branch is a descendant of `origin/admin-controller-fix` at `0d6a937`, so its full history can be fast-forwarded without changing either source branch. In the Properties view, two active Supabase CDN versions were loaded despite no remaining Supabase call sites; all four hidden admin tables were rendered together; property images loaded eagerly; and direct admin entry also built the public gallery before finishing authorization. The API supports 100-row pages, but loading all pages for every public visitor would make normal page loads heavier.
- Change: Created `release/production-lightweight-admin` from `origin/admin-controller-fix` and fast-forwarded it to `65ab469`. The Properties view no longer downloads unused Supabase scripts, renders only the selected admin table, lazy-loads property images with dimensions, skips gallery loading during direct admin entry, and fetches additional property pages only for the authenticated admin panel or its explicit refresh. Public gallery loading remains limited to its existing first page.
- Files touched: `templates/properties.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, initial admin rendering built four table DOM trees for the same records and direct admin startup also built gallery cards; the public view loaded every page and two unused Supabase libraries. After, the branch loads the first page for public use, loads all pages only after owner access, renders one table at a time, and marks images lazy. This is a structural optimization; no production timing benchmark was available, so no millisecond or bandwidth savings are claimed.
- Verification: Five focused Properties/auth Django tests pass. The Node VM harness passes for public first-page loading, admin-only full pagination, active-tab rendering, legacy status/category normalization, unused Supabase removal, and lazy image loading. `python -m compileall -q .` and `git diff --check` pass. `manage.py check` passes; `check --deploy` reports six expected warnings under the local DEBUG/test-key configuration. `makemigrations --check --dry-run` reports no changes but cannot inspect consistent migration history without PostgreSQL. Full tests cannot create the isolated local `unicott_test` database because PostgreSQL is not available. The source branch also has three unrelated failing timetable template tests (one function-extraction error, two stale expectations), reproduced at `65ab469` before these changes.
- Remaining risk: No browser profile, production data, or Render deployment was available for a real network waterfall or visual acceptance test. The full Django suite may depend on local PostgreSQL availability.

## Restore real Properties admin records and compact the inventory UI (2026-12-05)

- Finding: Direct panel activation runs independently of the gallery request, so it could populate the admin tables from the initial empty array before the API response arrived. `loadProperties()` then updated only the public gallery, leaving admin statistics/tables stale until an explicit refresh. The API paginates at 100 rows, but the page fetched only page 1. Legacy database values (`open`, `lost`, `found`) were also treated as unrelated UI categories/statuses; missing photos fell back to a random stock image. The admin tables had an 800px minimum width, large padding and full-size mobile controls.
- Change: Refresh the admin tables whenever real API records load or change; retain the last successful records on a failed refresh and report success only after a server response. Fetch every paginated API result in bounded batches. Normalize legacy statuses and ID-card classification for existing display/filter logic, and use a neutral fixed image when no uploaded image exists. Compact admin spacing and metrics, and turn mobile table rows into labeled cards.
- Files touched: `templates/properties.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the panel could render zero items while `loadProperties()` later populated only the gallery; data after row 100 was never fetched; `open` records did not match the unclaimed tab; and missing images displayed an unrelated stock photo. After, loaded records refresh admin tables, pages are collected through `meta.total_pages`, legacy values map into the UI's claimed/unclaimed and ID/other filters, and the inventory is compact/responsive.
- Verification: Node VM regression passed with two mocked API pages and three actual record payloads: all pages loaded, a legacy `open` record normalized to unclaimed, registration-number/ID-card data categorized correctly, claimed data retained its claimed state, and the active admin table refreshed after retrieval. A simulated network failure preserved the last successful records. Compact card/table CSS assertions passed. `python3 -m compileall -q .` and `git diff --check` passed. Django tests/checks still cannot run here because the Python environment has no Django installed; no production dataset or browser device is available for a visual/runtime check.
- Remaining risk: Full Django/database/browser verification depends on installing project dependencies; production data is not available from this local checkout.

## Make Properties Direct Access rely on the tenant server session check (2026-12-05)

- Finding: The Image Slider “Admin Panel (Direct Access)” button used a client-side owner-session preflight, and the Properties page deferred `checkAdminAccess()` until after awaiting the public properties fetch. A failed preflight diverted the owner to login, while a stalled gallery fetch prevented the protected-panel handoff from starting at all. Neither is needed because the tenant Properties view and its session endpoint already make the authoritative server-side decision.
- Change: The direct-access button now navigates straight to the tenant-scoped Properties URL with `admin=direct`. Properties begins its existing server-backed session check before awaiting gallery loading and only reveals its admin panel when authorized; otherwise it returns through the existing tenant login/gate flow. The five-zero gate and server-side owner/tenant authorization are unchanged.
- Files touched: `templates/system_index.html`, `templates/properties.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the button's handler awaited `hasOwnerAdminSession()` and had a failure branch that did not navigate; additionally, `checkAdminAccess()` appeared after `await loadProperties()`. After, the button always navigates to the scoped Properties route, and `checkAdminAccess()` begins before gallery loading while still gating `showAdminPanel()` on the session endpoint result. Added regression assertions for both ordering and delegation and retained existing return-target/five-zero assertions.
- Verification: Node VM regression passed: clicking the extracted handler navigates to the tenant Properties URL, the access check starts before `await loadProperties()`, and the server-session gate remains. `python3 -m compileall -q .` and `git diff --check` passed. The focused Django tests and required Django checks (`check`, `check --deploy`, `makemigrations --check --dry-run`, and `test`) could not run because this environment's Python has no Django installed (`ModuleNotFoundError: No module named 'django'`). No browser session or production logs were available for an end-to-end reproduction.
- Remaining risk: Browser and production behavior cannot be confirmed from source-only validation; this changes the client handoff to trust the existing server-side gate without weakening it.

## Preserve Properties Admin destination through owner authentication (2026-12-05)

- Follow-up finding: The Properties page still relied on a client-side session API fetch after the server had already processed the tenant request. When that second check failed, a logged-in owner was left viewing the normal Properties interface.
- Follow-up change: `core.views.properties` now derives owner authorization with `_has_owner_admin_access(request, tenant)` and passes the boolean to the template. The direct-access page initializes its session state from this server-validated value and avoids a redundant session request for authenticated owners. Public tenants remain unauthenticated.
- Follow-up evidence and verification: Added a view-context test and template contract assertion. Both focused auth tests pass; compileall and `git diff --check` pass. Browser and production journeys remain unverified.

- Finding: Tenant Properties direct access (`?admin=direct`) checked the existing owner session, but on an unauthenticated request it redirected to `/system/` without a return target. Separately, after successful Admin Login the client navigated to `/system/`, but system page initialization only revalidated the session and never opened the Admin Dashboard. Owner login itself already validates the session cookie against the tenant session endpoint; the five-zero gate remains a separate UI prerequisite.
- Change: Preserve only the allowlisted `properties` destination as `adminTarget=properties` when forwarding unauthenticated direct access to the tenant system. On the system page, revalidate the server session; a valid session opens the Admin Dashboard on page load, or proceeds directly to the Properties panel when that is the requested destination. An unauthenticated Properties return retains its destination and prompts for the existing five-zero gate before login. Invalid credentials remain handled by the existing inline login errors. Reviewed property APIs: owner-managed writes already use `_ensure_owner_system_access`; public property listing and claim submission remain intentionally public and tenant data is scoped by tenant owner.
- Files touched: `templates/properties.html`, `templates/system_index.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the direct-access branch returned to `/system/` with no destination parameter and a normal successful login returned to `/system/` without opening its admin overlay. After, the fixed `adminTarget=properties` survives the authentication hop; the system consumes only that fixed value and calls the existing owner-session API before redirecting to the tenant Properties direct-access URL. A valid authenticated system page load now opens the admin overlay. Added a source contract regression test for both transitions, destination preservation, session revalidation, and the five-zero prompt.
- Verification: The focused destination/gate test passes (1 test); `python -m compileall -q .` and `git diff --check` pass. `manage.py check` was started but did not finish in this environment. Full Django, browser, logout/refresh, invalid-credential, mobile navigation, and two-tenant live-request tests have not been run; no production deployment state was checked.
- Remaining risk: The five-zero gate is client-side UX protection, while actual security continues to depend on server-side owner session enforcement. Browser acceptance of the complete handoff and the project’s existing public property claim/list behavior still need end-to-end tests. No production deployment was requested or performed.

## Contain owner catalogue HTTP 500 and cache outages (2026-12-01)

- Finding: The catalogue's initial request performed `TenantTimetableState.objects.filter(...).first()` outside any error handling, so a tenant-schema database/table failure escaped as HTTP 500. The catalogue cache `get`/`set` exceptions were caught only by a broad workbook handler and made the catalogue unavailable instead of falling back. Tenant path routing also used Redis without a database fallback. The supplied client ID and status do not include a Render traceback, so the exact live exception and BCIT migration state cannot be confirmed from this workspace.
- Change: Tenant state database failures are logged with correlated request/error IDs and returned as a state warning while the real course list remains available; publishing is disabled until the state can be read. Cache failures now use a bounded process-local cache or parse the public workbook directly; malformed cached data is discarded. Tenant path routing falls back to an exact tenant ID/subdomain/key database lookup when its cache fails. Workbook storage, invalid workbook, missing worksheet, public source DB, owner access DB, and tenant state DB failures now have separate diagnostics. Added a JSON 500 handler for catalogue path failures, UUID-strength server IDs, validated client IDs in logs/responses, and tests for cache/database/storage/permission/empty-search/URL behavior.
- Files touched: `mysite/core/views.py`, `mysite/core/timetable_catalogue.py`, `mysite/mysite/tenant_middleware.py`, `mysite/urls.py`, `mysite/core/tests.py`, `mysite/customers/tests.py`, `templates/owner_dashboard.html`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, an initial tenant-state query exception escaped and cache outages prevented catalogue retrieval. After, a simulated tenant-state `DatabaseError` returns the real course list with `configuration_available=false`, a server error ID, and a correlated client ID; simulated cache read/write and tenant-route cache errors fall back safely. Focused parser/catalogue/cache/middleware regression tests pass (25 tests). `python3 -m compileall -q .`, rendered dashboard JavaScript `node --check`, and `git diff --check` pass. `manage.py check` passes; deploy check reports 5 existing warnings; migration check reports no model changes but cannot inspect migration history because the local isolated PostgreSQL server is unavailable. Full tests cannot create their isolated DB at `127.0.0.1:5432`.
- Remaining risk: No Render connection or runtime logs are available to prove which exception caused the reported live 500 or inspect the Render-configured branch. The production BCIT schema and public FounderTimetableSource were not accessed; the actual uploaded workbook and browser workflow remain unverified. Do not push or deploy this incident branch without explicit authorization.

## Expose non-JSON course catalogue failures (2026-12-01)

- Finding: The owner dashboard showed only a client-generated error ID when the catalogue endpoint returned a non-JSON response or followed a redirect, so an HTTP route failure and an expired session looked identical.
- Change: Catalogue failures now show the HTTP status and response content type; redirects are identified as possible sign-in redirects. A server diagnostic ID is still preferred whenever the endpoint returns one.
- Files touched: `templates/owner_dashboard.html`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, an invalid response body became `{}` and displayed the generic `CATALOGUE_REQUEST_FAILED`. After, the UI reports `CATALOGUE_HTTP_<status>` or `CATALOGUE_AUTH_REDIRECT` along with HTTP status and content type. `node --check`, `python3 -m compileall -q .`, `git diff --check`, and `manage.py check` pass. Deploy check reports the same 5 existing warnings.
- Remaining risk: No live browser request was available in this environment, so the exact status and content type of the reported failure remain unobserved. The enhanced message will expose those values on the next retry.

## Complete owner dashboard course selection and tenant publication (2026-12-01)

- Finding: The owner timetable card opened a separate manager interface, and the previous catalogue depended on browser-side workbook loading. Its failures appeared as generic “could not be loaded/downloaded” messages without a reliable server diagnostic ID. On public system routes, an existing public request tenant could also mask the owner tenant stored in the authenticated session, so owner session checks failed. Student reads could include timetable entries beyond the selected cohort.
- Change: Added a server-side catalogue built from the existing public FounderTimetableSource students workbook, cached by source version and file identity. Owner dashboard search now filters actual course code, name, and cohort with case/whitespace normalization, displays availability, selection, save/publish status, and generated diagnostic IDs. Saving validates the course against the uploaded source, locks and revision-checks the source and tenant state in a transaction, publishes only the chosen course/cohort, retains valid same-course edits, and leaves the previous state intact on failure. The full existing timetable manager is available from an accessible in-dashboard Overview dialog. Public-path owner session resolution now checks the authenticated tenant and current active owner, and student timetable responses restrict schedules and venues to the configured cohort. Added parser, search query-count, publication, diagnostic, session, and dashboard regression tests.
- Files touched: `mysite/core/timetable_catalogue.py`, `mysite/core/views.py`, `mysite/core/urls.py`, `mysite/core/tests.py`, `mysite/service/views.py`, `mysite/service/tests.py`, `templates/owner_dashboard.html`, `templates/system_index.html`, `templates/timetable/_scripts.html`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the catalogue loaded the workbook in the browser and errors lacked correlation IDs; after, server responses distinguish empty results from missing/unreadable workbooks and include unique `UNI-TT-<date>-<id>` IDs that are logged with operation, path, tenant, owner, source version, timestamp, and traceback. Before, configuration navigated away from the owner context; after, search/save live on the dashboard and Overview opens the existing editor in a same-origin dialog. `python3 -m compileall -q .` and `git diff --check` pass. `manage.py check` passes. `check --deploy` reports 5 existing local/deployment security warnings. `makemigrations --check --dry-run` reports no model changes; migration-history access is unavailable because local PostgreSQL is not running. `manage.py test` discovers 230 tests but cannot create the isolated test database because PostgreSQL at `127.0.0.1:5432` is unavailable. No production database or service was accessed.
- Remaining risk: Database-backed query-count, tenant isolation, concurrent save, publishing/readback, and full regression tests remain unverified until an isolated PostgreSQL server is available. Browser viewport and end-to-end behavior have not been exercised in a browser. The actual uploaded production workbook was not accessed; parser coverage uses a representative generated workbook fixture.

## Keep owner timetable configuration on the owner dashboard (2026-12-01)

- Finding: The dashboard CTA linked directly to `/system/#timetable`, which navigated owners into the broader system interface. The tenant state API also returned every configured cohort schedule to student readers although the UI selected one cohort.
- Change: Replaced the navigation link with a keyboard-accessible native dialog that loads the existing tenant `/timetable/` workflow in a responsive same-origin frame. The owner dashboard remains loaded and the existing tenant timetable APIs and schema remain the configuration and publication source of truth. Student timetable reads now include schedules and venues only for the configured cohort. Added/updated regression assertions for the dashboard dialog route and reader cohort filtering.
- Files touched: `templates/owner_dashboard.html`, `mysite/service/views.py`, `mysite/service/tests.py`, `mysite/core/views.py`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the CTA href ended in `/system/#timetable`; after, it opens an in-dashboard dialog and its frame targets the active tenant's `/timetable/` route. Before, published reader JSON carried the complete state schedule list; after, reader JSON filters by the saved cohort. `python3 -m compileall -q .`, `git diff --check`, and `node scripts/test_public_timetable_demo.js` pass. Django checks, migration checks, JavaScript template rendering, and automated Django tests could not run because Django is not installed in the available Python environment. No browser session or uploaded founder workbook has yet been used to exercise real course extraction and publication.
- Remaining risk: The existing workbook parser remains browser-side and assumes its current worksheet layout. No actual founder workbook was available in this task context to establish why a particular catalogue returned zero courses. The modal reuses the existing timetable manager, so it still exposes that existing manager interface inside the owner dialog. Unique error IDs and correlated backend diagnostics have not been implemented for every catalogue/save/publish failure. Full workflow, browser viewport, and database-backed verification remain outstanding.

## Normalize Django migration recorder history before graph comparisons (2026-12-01)

- Finding: The Render startup log for commit `1ff5091` shows recovery exiting with `TypeError: unsupported operand type(s) for -: 'set' and 'dict'`. Django's `MigrationRecorder.applied_migrations()` returns a mapping keyed by migration node, but the new history-aware code performed set subtraction against that mapping.
- Change: Normalize the recorder result to a set of applied migration nodes before dependency and graph checks; add a database-free regression test for the mapping shape.
- Files touched: `mysite/core/migration_recovery.py`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the supplied Render log shows failure before physical schema validation. After, the pure normalization regression test is added; PostgreSQL-backed reconciliation still requires execution against the isolated local database. No production database or live service was accessed or changed during this repair.
- Remaining risk: This fix is local and uncommitted per the current mission. PostgreSQL recovery and full-suite execution remain pending; do not release until those checks pass.

## Validate timetable recovery against each schema's recorded migration state (2026-12-01)

- Finding: Reconciliation always projected `core.0007` and rejected `student_sheet_name` even when a schema had recorded `core.0009`, where that field is expected. Startup configuration also launched the bounded provisioning pass in the background, so an infrastructure-level queue failure could not stop Gunicorn from starting. Path-routing bootstrap deleted legacy public tenant registry rows without review.
- Change: Project the current applied migration graph per schema after validating all recorded timetable migration dependencies; keep strict physical-schema validation and fail closed on unknown drift or missing physical changes. Keep unrecorded tables on the strict 0007 adoption path and preserve transactional adoption. Run the provisioning pass synchronously and propagate queue-level failures. Make path bootstrap stop with record IDs instead of deleting legacy public rows. Keep the Build Command migration-free and retain WSGI pending completion of realtime client/event delivery; document supplied Render service/Blueprint identity drift without syncing or changing live settings.
- Files touched: `mysite/core/migration_recovery.py`, `mysite/core/tests.py`, `mysite/customers/management/commands/bootstrap_render.py`, `mysite/customers/management/commands/process_provisioning_jobs.py`, `mysite/customers/tests.py`, `render.yaml`, `docs/DEPLOY_RENDER_FREE.md`, `docs/PRODUCTION_MIGRATION_RECOVERY.md`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Added graph-state regression tests for 0007/0008/0009, the reported student field, repeat reconciliation, unknown extra columns, missing physical fields, and missing migration predecessors. The 23-test database-free focused group passes. `.venv/bin/python -m compileall -q mysite`, `manage.py check`, `manage.py makemigrations --check --dry-run` (no model changes; DB history check unavailable), YAML/startup sequence validation, and `git diff --check` pass. `check --deploy` exits 0 with five existing local DEBUG/HTTPS security warnings. Recovery class discovers 26 tests and full suite discovers 218, but neither can create its PostgreSQL test database because local PostgreSQL at `127.0.0.1:5432` is unreachable; those tests did not run. Render service access was unavailable. No production database, environment variable, Cloudinary asset, Render setting, deployment, or remote branch was changed.
- Remaining risk: PostgreSQL-backed recovery and full regression coverage remain unverified in this environment. The live Render service's Blueprint association and actual configuration remain unverified; the service/region discrepancy is based on the supplied incident evidence. Individual tenant provisioning failures remain handled by the existing retry/logging path and do not block startup; queue-pass infrastructure failures now do.

## Enforce Students-only founder uploads and report actionable API failures (2026-12-01)

- Finding: The workbook review dialog fell back to making every worksheet selectable when no student-named worksheet existed. The upload API accepted any `.xlsx` suffix without checking that the file was a readable workbook containing a populated student worksheet. The browser required every response to be JSON and collapsed authentication, payload, storage, database, malformed-response, and network failures into an unhelpful message. A file-storage success followed by a database failure could also leave an unreferenced new workbook asset.
- Change: Limit the selector to student-named sheets, require an explicit choice if multiple candidates exist, and reject workbooks without a populated student worksheet. Validate XLSX ZIP integrity and worksheet contents server-side using openpyxl read-only mode. Return request-correlated JSON errors with appropriate 4xx/5xx statuses; log persistence/provider exceptions without returning tracebacks. Save the new source in a database transaction, delete a newly stored asset on a failed database save when its storage key is known, and delete the previous asset only after commit. Add an in-dialog animated, honest stage indicator and content-type/status-aware frontend error messages. Keep the founder endpoint query-count assertions.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`, `templates/admin_only/founder_SAAS_system_control.html`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, non-student sheets were selectable and unverified XLSX payloads could be saved. After, server validation enforces a populated student-named sheet and excludes lecturer-only workbooks; upload errors carry an `X-Request-ID`, and the browser maps HTML/error statuses without showing response internals. The supplied workbook was revalidated: 1,306,244 bytes, valid XLSX, populated `students` sheet selected. The 20-test founder-workbook/template focused group passes; `compileall`, both founder inline-script `node --check` checks, shared live-poll JS syntax check, `manage.py check`, `makemigrations --check --dry-run` (no model changes; local DB history unavailable), and `git diff --check` pass. `check --deploy` exits 0 with five standard local-debug/security warnings. Full `manage.py test` discovers 207 tests but cannot create the isolated test database because PostgreSQL at 127.0.0.1:5432 is not accepting connections. No production system was accessed or changed.
- Remaining risk: The uploaded source remains the original workbook and the owner browser still downloads/parses the workbook to reuse existing parser logic; no temporary student-only workbook or measured import optimization was introduced. Course-catalog search by course code/name, end-to-end owner/member browser flows, delayed-image browser tests, performance metrics, production migration status, and live Cloudinary/database failure injection remain unverified. PostgreSQL and browser environment access are required. No production system was accessed or changed.

## Let the founder review and choose the student worksheet before import (2026-12-01)

- Finding: The founder upload UI had no workbook-content review or persisted worksheet choice. It could only auto-select a sheet whose name contained “student”; a workbook using another sheet name could not be deliberately mapped through to tenant imports. Upload feedback also lacked consistent colored success/error states.
- Change: Added a founder review dialog that inspects workbook sheet names, dimensions and a short preview, preselects student-named sheets, and allows manual selection when no sheet name indicates students. When a student-named sheet exists, lecturer-only sheets are not offered for import. The selected worksheet name is saved on `FounderTimetableSource`, returned through the existing metadata payload, and passed to the owner parser. Added migration `core.0009_foundertimetablesource_student_sheet_name`. Founder upload, inspection, and selection errors/success/loading states now use colored status cards.
- Files touched: `mysite/core/models.py`, `mysite/core/views.py`, `mysite/core/migrations/0009_foundertimetablesource_student_sheet_name.py`, `mysite/core/tests.py`, `templates/admin_only/founder_SAAS_system_control.html`, `templates/timetable/_scripts.html`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: On the supplied workbook, the `students` worksheet is preselected, the separate `Lecturer` worksheet remains excluded, and the XML-based row/merge check extracts 2,858 schedule entries. A view-level POST using the actual workbook and `student_sheet_name=students` returns parseable JSON with that sheet name; model/storage persistence was mocked. The selected sheet is included in API metadata and passed into both owner-parser paths. The focused database-independent regression group passes 39/39, founder inline JavaScript passes `node --check`, Python compile, Django check and `git diff --check` pass, and `makemigrations --check --dry-run` reports no changes beyond the new `0009` migration. `check --deploy` exits 0 with five local security warnings. The full suite discovers 202 tests but stops before execution because the PostgreSQL service is unavailable and the sandbox prevents starting a disposable server.
- Remaining risk: Migration application and the database-backed selected-sheet persistence assertion remain unverified until local PostgreSQL is available. The workbook review dialog depends on SheetJS loading from its CDN; if unavailable, the UI displays a clear error and blocks import. The interactive dialog was not browser-tested because Snap Chromium cannot launch in this sandbox. No production changes were made.

## Verify the founder workbook uses the student timetable sheet (2026-12-01)

- Finding: The supplied workbook has both `students` and `Lecturer` sheets. The browser parser preferred a sheet containing “student” but fell back to the first sheet if none matched, so a lecturer-only workbook could be misread as a student timetable without a useful diagnostic.
- Change: Require a named Students worksheet and return a clear parsing error when it is absent. The supplied workbook selects `students`; the separate `Lecturer` worksheet is ignored. No lecturer sheet data is imported.
- Files touched: `templates/timetable/_scripts.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: The actual 1,306,244-byte workbook is a valid OOXML file with sheets `students` and `Lecturer`, within the endpoint’s 25 MB limit. A Python XML-based run reproducing the timetable parser’s row/merge logic extracted 2,858 schedule entries across 199 cohorts from the Students sheet only; all entries round-tripped through JSON encoding/decoding and had valid day/slot/duration values. A mocked view-level upload using the actual workbook bytes returned HTTP 200 and valid JSON. The view-level check mocked database/storage persistence; the JavaScript SheetJS runtime and real database storage were not exercised. A regression assertion now covers the required student sheet selection and missing-sheet error.
- Remaining risk: The PostgreSQL service is unavailable in this sandbox, preventing a real model/storage persistence test. The actual workbook was not passed through SheetJS in a browser because Chromium’s Snap confinement prevents launching it here; parsing was checked against the existing JavaScript mapping logic using the workbook XML. No production changes were made.

## Restore timetable workflows, read-only demo behavior, slider loading and user controls (2026-12-01)

- Finding: The public demo was given manager mode to everyone, demo storage was writable before the permission check, reader controls were hidden together with useful filters, owner dashboard’s primary timetable action led to a status-focused standalone page, the integrated timetable kept the system header visible, slider refreshes could reset/reassign the active image while it loaded, and User Management tab activation depended on the nonstandard global `event` value. Founder upload feedback also omitted the selected filename and did not prevent duplicate submits.
- Change: Public demo management is now granted only to active public-schema staff; anonymous readers use the reader template, browser-local reads/writes require management access, and timetable mutators have defense-in-depth guards. Reader filters remain available while write controls are hidden. The owner dashboard action now opens the integrated native timetable at `#timetable`; the integrated navigation tracks hash/history state and hides/restores the ordinary system shell. The no-source tenant state now shows the exact short title and owner-portal destination and clears itself when polling sees a source. Slider rendering reserves a stable image box, preloads the candidate, ignores stale loads/fetches, preserves the current image ID/order, and displays an error placeholder. User Management tabs pass their button explicitly; zoom storage is guarded and its CSS variable is scoped to User Management. Founder upload now shows the selected filename, a busy state and robust response errors, and prevents repeated submissions while active. No models, migrations, API payload formats, production data, credentials or external services were changed.
- Files touched: `mysite/core/views.py`, `mysite/service/views.py`, `mysite/core/tests.py`, `mysite/service/tests.py`, `templates/admin_only/founder_SAAS_system_control.html`, `templates/owner_dashboard.html`, `templates/system_index.html`, `templates/timetable/_content.html`, `templates/timetable/_scripts.html`, `templates/timetable/_styles.html`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, both public demo contexts set `can_manage_timetable` for all public visitors, local demo writes occurred before checking `CAN_MANAGE`, reader CSS hid the search/filter header, the dashboard linked to `/timetable/?manage=1`, image refresh reset the selected index and replaced the shared image element without load sequencing, and `switchUserTab` used bare `event.target`. After, the affected view/template regression group passes 39/39 using `manage.py test` with isolated test settings; the focused timetable template group passes 15/15. Four rendered inline dashboard scripts pass `node --check`. `compileall`, `manage.py check`, `makemigrations --check --dry-run` (no changes detected), and `git diff --check` pass. `check --deploy` exits 0 with five existing local security warnings. The full suite discovers 202 tests but cannot create its test database: the configured PostgreSQL service is down, and the sandbox prevents starting a disposable local PostgreSQL server over TCP or Unix sockets. Chromium is installed, but its Snap confinement refuses to launch in this environment, so interactive browser checks were not run. No production database or service was accessed.
- Remaining risk: The actual founder Excel workbook was not available in the repository, so this pass verifies upload request construction/feedback and the existing persisted source path, but does not parse a real workbook end-to-end or verify its course rows against the owner selector. PostgreSQL-backed owner save/publication, tenant-isolation, query-budget and full regression tests remain unverified in this environment. Slider behavior with deliberately slow real image responses and the hash/back behavior in a real browser were not visually exercised. No commit, push or deployment was made.

## Accept compatible timetable catalog defaults and stricter checks (2026-12-01)

- Finding: Recovery rejected production-style defaults even when they matched Django model defaults (`id=1`, numeric defaults, `{}` JSON, and `now()` for `auto_now` timestamps). It also compared CHECK expressions exactly, rejecting safe stronger invariants such as singleton `id = 1`, `version >= 1`, and `revision >= 1`.
- Change: Added strict allowlist normalization for expected numeric/JSON defaults and known current-time expressions. Replaced textual CHECK equality with conservative semantic validation for simple positive-integer checks: required minima must be enforced, recognized stronger minima are accepted, and unknown/weaker checks fail closed. Kept all column/type/nullability/length/primary-key/structural checks, history guards, and transactional adoption. Expanded PostgreSQL coverage for public and tenant adoption, defaulted existing rows, singleton/positive constraints, wrong type, missing PK/column, weak/unknown checks, unexpected defaults, history states, rollback, data preservation, and idempotency.
- Files touched: `mysite/core/migration_recovery.py`, `mysite/core/tests.py`, `docs/PRODUCTION_MIGRATION_RECOVERY.md`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, compatible production-style catalogs failed on any server default or non-identical CHECK expression. After, the expanded disposable PostgreSQL 18 suite passes 20 recovery tests and the complete suite passes 196/196. Tests preserve a workbook file reference and tenant JSON/revision, exercise the public and registered-tenant recovery paths, and verify recorded `core.0007` history. No production database was accessed. Render start order remains reconcile → shared migrations → bootstrap → tenant migrations → background provisioning pass → Gunicorn; the fresh database command sequence was exercised locally without launching Gunicorn or connecting to production.
- Remaining risk: Accepted expressions are intentionally conservative: unknown default expressions and compound/unrecognized CHECK SQL stop recovery for operator review. Live Supabase catalog compatibility and migration history remain unverified, and no production migration, push, or deployment was performed.

## Restore Render startup recovery and migration ordering (2026-12-01)

- Finding: The supplied Render deployment log reports a dashboard Build Command that runs `migrate_schemas --shared` before the repair command; this skips recovery and reaches `core.0007` while a timetable table already exists. That dashboard command was not independently inspected because this workspace has no Render service connection. At commit `37a61f9`, repository `render.yaml` already put recovery before shared migrations, but omitted `bootstrap_render` and the synchronous tenant migration pass, so the Blueprint and the supplied dashboard configuration both lacked the complete initialization contract.
- Change: Kept dependency installation and `collectstatic` in the build phase. Updated the web service start command to run, in order and with `&&`: timetable reconciliation; shared migrations; bootstrap; tenant migrations; the existing non-blocking provisioning pass; then `exec gunicorn`. Updated the Render and migration-recovery runbooks with the sequence, Blueprint/dashboard divergence explanation, and exact sync steps. No live Render configuration or production database was accessed, and no deployment was triggered.
- Files touched: `render.yaml`, `docs/DEPLOY_RENDER_FREE.md`, `docs/PRODUCTION_MIGRATION_RECOVERY.md`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the user-reported dashboard command attempted shared migrations before recovery; repository start config did not run bootstrap or the tenant migration pass. After, YAML parsing, shell syntax, required command ordering, and `git diff --check` pass. On a disposable local PostgreSQL 18 database, the startup database commands completed for a fresh schema: recovery reported `public: fresh`, shared migrations applied `core.0007`, bootstrap completed, and tenant migration/provisioning passes exited successfully (the database had no tenant records). Full tests pass 187/187 and migration recovery scenarios 11/11. Django `check` passes; `makemigrations --check --dry-run` reports no changes; `check --deploy` exits 0 with six expected local-test security warnings; compileall passes.
- Remaining risk: Render may still run dashboard-managed commands until the existing service is verified and synchronized manually. We cannot determine Blueprint association from this repository or workspace. The deployment step remains blocked on an explicit deployment approval; no production run, live service configuration edit, or Gunicorn launch was performed. The fresh-start smoke covers an empty public database, while pre-existing schema adoption and tenant isolation are covered by the PostgreSQL recovery suite; it does not validate production state.

## Stabilize Django regressions without changing application behavior (2026-12-01)

- Finding: The earlier 156-test baseline included failures caused by test settings inheriting the developer `.env`, package-relative imports under duplicate `mysite.*` paths, direct `.json()` calls on raw `JsonResponse` objects, brittle HTML/query assertions, and a query test that asserted an exact count despite describing a maximum. Async websocket tests also touched DB-backed sessions inside event loops. Four query budgets included django-tenants `SET search_path` statements, while one omitted them.
- Change: Isolated test sessions/cache from developer environment configuration; switched examination tests to installed-app imports; decoded direct view responses from `.content`; separated application SQL from required schema switching while retaining exact budgets; corrected stale request/header and URL/markup expectations; made the owner-dashboard test assert its actual upper bound. The migration recovery predecessor guard and PostgreSQL integration tests remain intact.
- Files touched: `mysite/settings_test.py`, `mysite/core/tests.py`, `mysite/exams/tests.py`, `mysite/service/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the supplied baseline was 156 tests with 9 failures and 12 errors; an attempted historical archive could not load its tests, so those failures could not be proven pre-existing. After, the complete current suite passes 187/187; `core.tests` passes 94/94; PostgreSQL migration recovery passes 11/11. `manage.py check` passes; `makemigrations --check --dry-run` reports no model changes but warns it could not check migration history against the runtime database; `check --deploy` exits 0 with six local/deployment security warnings; compileall and `git diff --check` pass. All DB-backed tests used the isolated local PostgreSQL 18 sandbox; production was not accessed.
- Remaining risk: Django's deployment check warns that HSTS, HTTPS redirect, secure session/CSRF cookies and a production-strength secret are not enabled in this local test configuration, and `DEBUG` is on. Do not treat this as deployment approval; validate the actual production environment configuration separately. Browser-level founder/tenant/member end-to-end workflows were not run. Existing runtime warnings include unordered pagination and a naive datetime in a test. No commit, push, or deployment was made.

## Validate migration recovery against isolated PostgreSQL 18 (2026-12-01)

- Finding: The first PostgreSQL review exposed missing coverage for rollback, idempotency, required constraints, two-tenant isolation, and an applied `core.0007` row without `core.0006`. Recovery already failed closed for missing tables in that last state, but the diagnostic did not identify the missing predecessor.
- Change: Added an explicit predecessor-history guard and expanded migration recovery tests to cover all requested drift, transaction, idempotency, and tenant isolation cases. Documented the inconsistent-history stop condition. Ran them on an isolated PostgreSQL 18.6 cluster in `/tmp`; the system `18/main` cluster and production were not accessed. No deployment was triggered.
- Files touched: `mysite/core/migration_recovery.py`, `mysite/core/tests.py`, `docs/PRODUCTION_MIGRATION_RECOVERY.md`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Focused recovery tests now pass 11/11. Django check, compileall, migration model drift check, and diff checks pass; `check --deploy` exits 0 with six warnings. The 93-test core module reports 8 failures and 3 errors, and the 155-test suite reports 9 failures and 12 errors. These occur in existing tests outside the migration recovery cases; recovery tests all pass. The exact requested label `mysite.core.tests` also fails import due to the repository's `core` app import path; `core.tests` runs the module.
- Remaining risk: The full regression suite is not green, so the migration recovery is verified in isolation but production deployment is not recommended until the unrelated failures are triaged and the full suite passes. No production database or deployment was accessed.

## Recover safely when timetable tables predate core migration 0007 (2026-12-01)

- Finding: Production was reported to contain timetable tables while its schema-specific migration history stopped at `core.0006`. Normal `core.0007` then tries to create an existing relation. The production catalog was not independently inspected.
- Change: Added a pre-migration reconciliation command and placed it before `migrate_schemas --shared` in Render startup. It adopts only tables whose historical model schema validates, creates missing counterpart tables transactionally, records `core.0007` per schema, preserves rows, and fails closed on mismatches or missing migration history. Registered it as a DDL command so it uses `PROVISIONING_DATABASE_URL` and rejects the transaction pooler. Added PostgreSQL schema integration tests and an operator runbook. Existing migration files remain untouched.
- Files touched: `manage.py`, `mysite/core/migration_recovery.py`, `mysite/core/management/__init__.py`, `mysite/core/management/commands/__init__.py`, `mysite/core/management/commands/reconcile_timetable_migrations.py`, `mysite/core/tests.py`, `render.yaml`, `docs/PRODUCTION_MIGRATION_RECOVERY.md`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, startup invoked `migrate_schemas --shared` directly and could fail on a pre-existing `core_foundertimetablesource`. After, startup validates/adopts the reported migration drift before Django applies 0007; fresh schemas are left to the ordinary migration. Added PostgreSQL integration coverage for fresh, exact existing, mismatched, partial, missing-history, tenant-isolation, data-preservation, and migration-history scenarios. `.venv/bin/python -m compileall -q .`, `manage.py check`, `manage.py makemigrations --check --dry-run`, and `git diff --check` pass. `manage.py check --deploy` exits 0 with six deployment warnings. Focused recovery tests discovered six tests and the full suite discovered 151, but both are blocked before execution because PostgreSQL at `127.0.0.1:5432` does not respond; migration history could not be checked against a database either.
- Remaining risk: Production observations are user-provided, not verified against the live database. The strict catalog validator and schema-scoped migration integration tests have not run against PostgreSQL here. The deployment startup change has not been deployed; no production database or service was accessed. If production table definitions differ in any constraint/default/index detail, startup intentionally stops for manual review.

## Prevent duplicate signup settings from failing the public API (2026-11-27)

- Finding: `GET /api/signup-setting/` selected a scoped setting with `.get()`. The supplied traceback shows three matching rows, causing `SystemSetting.MultipleObjectsReturned` and HTTP 500. Nullable `created_by` values can have duplicates under the existing uniqueness constraint. The PUT path also used `get_or_create()` and could fail on the same rows.
- Change: GET and PUT now choose the most recently updated matching row, with primary key as a stable tie-breaker. The lookup remains owner/public-scope constrained. GET reads no longer need to modify or delete duplicate rows; PUT updates the selected row and preserves the others. Added database-backed duplicate-row/query-count regressions and database-free view tests.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the provided log shows `.get()` returning 3 rows and HTTP 500. After, 69 database-free core/exam `SimpleTestCase`s pass, including mocked duplicate-selection GET and PUT tests; Python compilation, `manage.py check`, and `git diff --check` pass.
- Remaining risk: The new PostgreSQL regression tests could not be run because this environment's `127.0.0.1:5432` is unavailable. They verify that three duplicate public rows return 200, PUT updates the selected row without deleting duplicates, and query counts stay bounded. The duplicate rows remain in the database by design.

## Confirm examination storage, cohort isolation, and real Test 1 output (2026-11-27)

- Finding: Workbook fields used the project's default image storage; authenticated founder source APIs did not require the public schema; unavailable exam markers parsed but were not printed; fresh demo initialization could fall through to the tenant timetable API; CI did not trigger for `admin-controller-fix`. Testing also exposed a broken exam upload reference (`user.id`) and a cohort normalization bug that treated BAE (54) as BAE (65).
- Change: Added authenticated raw Cloudinary workbook storage with signed temporary access through an owner-checked same-origin endpoint, a safe inventory/migration command for existing assets, and public-schema founder authorization. Kept demo state browser-local with safe empty/corrupt storage handling. Preserved unavailable markers in PDF cells and class-size identity during cohort resolution. Added migrations, targeted tests, and branch-aware CI. Added PDF text extraction checks and documented exact source verification.
- Files touched: `.github/workflows/django.yml`, `docs/EXAM_TIMETABLES.md`, `docs/REMEDIATION_LOG.md`, `mysite/core/models.py`, `mysite/core/storage.py`, `mysite/core/tests.py`, `mysite/core/urls.py`, `mysite/core/views.py`, `mysite/core/permissions.py`, `mysite/core/migrations/0008_alter_foundertimetablesource_file.py`, `mysite/exams/models.py`, `mysite/exams/services.py`, `mysite/exams/tests.py`, `mysite/exams/views.py`, `mysite/exams/migrations/0002_alter_founderexamtimetablesource_file.py`, `mysite/exams/management/commands/migrate_workbooks_to_private_storage.py`, `mysite/static/js/public-timetable-demo.js`, `templates/timetable.html`, `scripts/check_timetable_javascript.py`, `scripts/test_public_timetable_demo.js`.
- Before/after evidence: The original storage inherited image upload behavior and workbook URLs were returned in timetable state; new uploads request Cloudinary `resource_type=raw`, `type=authenticated`, and public timetable state exposes only a same-origin owner endpoint. Actual supplied Test 1 workbook has one sheet, 177 populated timetable sections recognized, 15 time columns, and nine dated rows per section; BAE (65) yielded five exams and BAE (54) now returns not found. Generated `/tmp/uni-cot-bae65-test1-review.pdf` is one A4 landscape page; `pdftotext` confirmed all time columns, dates, course and venue tokens, and all 90 unavailable markers; the rendered page was inspected. 67 focused no-database tests pass. `compileall`, `manage.py check`, demo Node tests, rendered inline-JavaScript syntax check, `makemigrations --check --dry-run`, and `git diff --check` pass. `check --deploy` reports six warnings under local dummy verification settings. Full `manage.py test` discovered 141 tests but could not connect to the explicitly loopback-only PostgreSQL test target; `pg_isready` returned no response. The separately named `First Semester Teaching Timetable_2026_2027_Second Draft.xlsx` was not found.
- Remaining risk: Cloudinary upload, signed download, and deletion were verified only with mocks and official API semantics, not against the configured account. Existing workbook assets remain public until the inventory is reviewed and the migration command is run in the intended environment; no migration was applied. Database-backed tenant-isolation, publication/polling, and complete workflow tests remain unverified because PostgreSQL is down. No browser/mobile interaction was run. The exact 2026/27 teaching workbook was unavailable. Do not deploy until the isolated full test suite and live Cloudinary path are verified.

## Keep the Test 01 demo button in the exam panel and verify multi-week source data (2026-11-27)

- Finding: The demo download existed in a separate panel called “Demo examination timetable,” while the existing “Examination timetables” panel remained hidden. The supplied Test 1 workbook contains exam dates and per-cohort grid data that are independent of recurring class scheduling.
- Change: Moved the demo Test 01 link into the same `examDownloadPanel` used for tenant exam downloads, with the `SAMPLE` badge and synthetic-data notice retained. Extended grid parsing regression coverage to 21 consecutive dated rows across three weeks. Documented that exam dates come from the exam source workbook and are not derived from class timetable state.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `mysite/exams/tests.py`, `docs/EXAM_TIMETABLES.md`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: The real workbook has 200 cohort sections, each with 15 time columns and nine dated rows from 5–13 January 2026 (crossing into a second week). Course and venue assignments vary per cohort (0–12 occupied course cells per section). The 34 focused exam and timetable-template tests pass, including a three-week fixture and no-query demo view check. The live local demo renders the button inside `examDownloadPanel`; its route returned HTTP 200 and a dated, nine-row synthetic PDF. `.venv/bin/python -m compileall -q .`, `manage.py check`, `makemigrations --check --dry-run`, and `git diff --check` pass. `check --deploy` reports five existing warnings. The full suite found 134 tests but could not create `test_unicott_test`: PostgreSQL rejected the test role's `CREATE DATABASE` request. No production database was contacted.
- Remaining risk: The supplied Test 1 workbook is for 2025/2026, while the referenced recurring timetable is labeled 2026/2027; confirm that the exam source year is intended before publishing it. Test 2 and UE source layouts may have different section/date patterns and need their own representative workbooks. The full database-backed suite requires local test-role permission to create its isolated test database.

## Add a public Test 01 download to the timetable demo (2026-11-27)

- Finding: The `/system/` public demo did not expose an exam download button; tenant downloads correctly required a tenant and selected that tenant's cohort.
- Change: Added a Test 01 download link to the demo iframe and a separate public sample-PDF route. The route renders synthetic timetable data only, does not read database state or founder uploads, and labels the PDF and page as a sample. The demo panel says the sample is not an institution's published timetable; normal tenant buttons remain on their existing tenant-scoped route.
- Files touched: `templates/timetable.html`, `mysite/core/urls.py`, `mysite/exams/views.py`, `mysite/exams/services.py`, `mysite/exams/tests.py`, `mysite/core/tests.py`, `docs/EXAM_TIMETABLES.md`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: The public demo previously contained no Test 01 link. It now links to `/service/api/demo/exam-pdf/test1/`; 22 focused template/API tests verify the link, PDF response, demo labeling, unsupported demo exam type rejection, and zero database queries. The generated synthetic preview is one-page A4 PDF. `.venv/bin/python -m compileall -q .`, `manage.py check`, `makemigrations --check --dry-run`, and `git diff --check` pass. `check --deploy` reports five existing security warnings. Migration-history connectivity could not be checked. Full tests found 134 cases but could not create their PostgreSQL test database because PostgreSQL is unreachable in this environment.
- Remaining risk: The preview contains synthetic demo data by design. The route and changed template have not yet been deployed to the public service.

## Support cohort downloads from grid-format exam workbooks (2026-11-27)

- Finding: Founder upload and tenant download controls already existed, but validation and PDF generation only accepted row-oriented workbooks. The supplied Test 1 workbook is a wide, cohort-sectioned day-by-time grid, so the upload was rejected and no user download could be produced.
- Change: Added a read-only grid parser that recognizes time-header rows and cohort sections without expanding thousands of Excel merged cells. It selects only the cohort saved in the current tenant schema, pairs each day row with its venue row, and emits a compact A4 landscape PDF retaining the source timetable grid. Scheduled exam cells are green, unavailable cells gray, and the time/day headers use print colors. Existing row-table parsing and PDF output remain available. Added grid upload/download, stream-selection, tenant cohort separation, and zero-query assertions for the changed API paths.
- Files touched: `mysite/exams/services.py`, `mysite/exams/views.py`, `mysite/exams/tests.py`, `docs/EXAM_TIMETABLES.md`.
- Before/after evidence: The actual supplied Test 1 workbook now parses as 15 time columns, 9 dated rows, and 5 scheduled cells for BAE; the renderer produced a one-page A4 landscape PDF at `print_previews/test1-bae-preview.pdf`. All 24 focused exam service/API tests pass, including mock-based zero-query assertions. `.venv/bin/python -m compileall -q .`, `manage.py check`, `makemigrations --check --dry-run`, and `git diff --check` pass. `check --deploy` reports five existing security warnings. Migration drift is clear, but migration-history connectivity could not be checked. The full suite found 134 tests but could not create its PostgreSQL test database because the database is unreachable from this environment.
- Remaining risk: Test 2 and UE workbooks were not present in Downloads, so their individual layouts have not been verified. The sample PDF was generated directly from the supplied workbook through the new code; deployment still requires uploading the corresponding source workbooks through the founder control panel.

## Compact and color the existing timetable print layout (2026-11-27)

- Finding: The timetable print view already uses the required weekly day/hour grid and lesson cards, but its 10mm margins and large card/header spacing leave excessive whitespace on the landscape page. The browser document title also appears in print headers as `uni-cot | Academic Timetable Console`.
- Change: Kept the existing timetable grid and color-coded lesson cards. Set a zero-margin A4 landscape page with a 6mm internal print margin, tightened heading, grid-cell, and card spacing, and changed the HTML title to `Academic Timetable` so browser-generated print headers have no console branding. Added template regression assertions for the print title, compact page setup, and both regular/switch lesson colors.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, print CSS used a 10mm page margin, 44px minimum lesson cards, and an 18pt heading. After, it uses a zero-margin page with 6mm content padding, content-sized cards, and a 12pt heading while preserving the green and purple fills. `.venv/bin/python -m compileall -q .`, `manage.py check`, `manage.py check --deploy`, `makemigrations --check --dry-run`, and all 8 `TenantLivePollingTemplateTests` pass. `check --deploy` reports five existing deployment security warnings. Migration drift reports no changes but cannot check migration history because PostgreSQL is unreachable. Full tests discovered 134 tests but could not create the test database because PostgreSQL is unreachable in this execution environment. `git diff --check` passes.
- Remaining risk: Actual printer/browser rendering was not verified. `@page` zero margin and the clean page title should remove browser-generated headers/footer, but if the browser still prints the URL/date/page count, turn off “Headers and footers” in its print dialog. Full database-backed tests remain unverified until the local PostgreSQL test target is available.

## Update selected timetable lesson venue safely (2026-11-24)

- Finding: The regular `Change Venue` action opened the temporary-class creation flow. Selecting a room therefore added a yellow schedule entry and left the selected lesson unchanged. The public `/system/` demo correctly saves locally, but its UI did not clearly identify those edits as browser-only demo data.
- Change: Added selected-schedule edit mode to the existing venue drawer. It preserves the selected lesson ID and schedule fields, excludes only that lesson from room/cohort conflict checks, updates its venue flags, and uses the existing `persistData()` path (tenant PUT with expected revision, or demo localStorage). Kept `finishAdd()` and `addClassInVenue()` for the separate temporary-class flow. Added a browser-local demo notice. Extended API and schema-isolation regression tests for venue updates, fresh reader GET, revision conflicts, public-schema hiding, and distinct tenant-schema responses.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, `confirmVenue()` advanced to subject selection and `finishAdd()` created a new temporary item. After, confirming a venue with `editScheduleId` updates only that existing schedule and saves it. `.venv/bin/python -m compileall -q .`, `.venv/bin/python manage.py check`, and the 8 `TenantLivePollingTemplateTests` pass. `.venv/bin/python manage.py makemigrations --check --dry-run` reports no model changes but cannot check migration history without PostgreSQL. `.venv/bin/python manage.py check --deploy` exits successfully with five deployment security warnings. The complete 134-test suite could not create its PostgreSQL test database because `127.0.0.1:5432` is unreachable in this execution environment. The rendered timetable script passes `node --check`; no browser automation or live DB verification was possible.
- Remaining risk: The database-backed venue and two-schema regressions are added but have not executed here. The user’s separate terminal previously reported PostgreSQL online; the current tool environment reports no response. Run the full suite from the local project shell with the configured disposable PostgreSQL test target before deployment. The demo remains intentionally browser-local and does not synchronize across browsers.

## Add a PC-only local development setup guide (2026-11-24)

- Finding: The existing local setup notes focused on a separate Supabase test project, while local development on this PC uses its installed PostgreSQL cluster and should remain isolated from production credentials and data.
- Change: Added a personal, Git-ignored guide for local PostgreSQL, `.env.local` selection, safe target checks, startup, persistent test database use, and a screenshot-based feature-branch workflow.
- Files touched: `LOCAL_PC_DEVELOPMENT.md` (personal/ignored), `.git/info/exclude` (local Git metadata), `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, no PC-local setup guide existed. After, the new guide is confirmed ignored by `.git/info/exclude`; it documents the observed PostgreSQL 18/main cluster and uses explicit local-only environment selection. No database, `.env`, or production service was accessed or modified for this documentation task.
- Remaining risk: The guide's local database and role placeholders must be filled with existing PC-local values. Confirm the resolved host and database name before any migration or test command.

## Keep the welcome page rendering when Cloudinary env config is incomplete (2026-11-24)

- Finding: The homepage Cloudinary template tag failed with `Must supply cloud_name in tag or in configuration` when `CLOUDINARY_CLOUD_NAME` was absent. The project already uses the public cloud name `dcpqnmdas` in its Cloudinary asset URLs.
- Change: Define `CLOUDINARY_CLOUD_NAME` from the environment with the existing public account identifier as a local default, and use that setting for both the SDK and storage configuration. Explicit environment configuration still takes precedence. Added a homepage template-render regression test.
- Files touched: `mysite/mysite/settings.py`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, rendering `/` raised `ValueError` in `cloudinary_static`. After, `index.html` renders and emits Cloudinary URLs using the configured project name; the focused test, Django checks, compileall, and diff checks pass.
- Remaining risk: The fallback assumes the project's existing public Cloudinary account remains the correct home for static assets. Uploads still need valid API credentials; no Cloudinary network request or asset fetch was performed.

## Keep selected cohort visible without a next-period badge (2026-11-24)

- Finding: The manager timetable CSS hid the selected cohort label unconditionally. When `getNextPeriodForCohort()` returned no period, the selected navigation button had neither a visible cohort name nor a status badge.
- Change: Hide the label only when the active button actually contains a rendered period badge. Badge generation, including cancelled `NOT HELD` periods, remains unchanged. Cohort switching still rebuilds the navigation from current state.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, `.active .cohort-nav-label` hid the name for all active buttons. After, the CSS requires `.active.has-period-badge`, and JavaScript adds that class only after appending the badge. All 7 `TenantLivePollingTemplateTests` pass, including the regression case; rendered manager JavaScript passes `node --check`; `python3 -m compileall -q .`, `manage.py check`, and `git diff --check` pass.
- Remaining risk: No browser automation was available, so desktop/mobile visual behavior was not manually verified. Database-backed suite was not needed for this template-only fix and was not run.

## Add founder-managed Test 1, Test 2, and UE examination PDFs (2026-11-24)

- Finding: Founder staff had no independent source workbook slots for the three examination cycles, and tenant timetable users had no cohort-filtered PDF downloads.
- Change: Added a public-schema-only versioned source model and staff-only upload/delete APIs for validated `.xlsx` files; tenant downloads resolve the saved cohort from that tenant's timetable state, parse a strict table, and return a generated PDF. Added founder controls, tenant download buttons with per-browser `NEW` badges, source metadata in timetable polling, ReportLab dependency, and deployment/layout documentation.
- Files touched: `mysite/exams/` (new app, migration, parser, APIs, and tests), `mysite/mysite/settings.py`, `mysite/settings.py`, `mysite/core/urls.py`, `mysite/core/views.py`, `mysite/core/tests.py`, `templates/admin_only/founder_SAAS_system_control.html`, `templates/timetable.html`, `requirements.txt`, `README.md`, `docs/EXAM_TIMETABLES.md`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, no exam-source model or routes existed. After, 31 focused parser, PDF, API, URL, and template tests pass; `python3 -m compileall -q .`, `manage.py check`, and `git diff --check` pass. `makemigrations --check --dry-run` reports no changes but cannot inspect database migration history because the loopback PostgreSQL endpoint is unavailable. `check --deploy` reports six expected warnings under the local debug verification settings. The full 130-test suite discovers tests but cannot create its isolated test database because PostgreSQL at `127.0.0.1:55432` is unavailable. No remote database or migration was used.
- Remaining risk: The founder's actual workbook sample has not yet been provided, so the strict parser layout is not verified against production workbooks. Database-backed tenant-isolation/query-count tests, shared-schema migration execution, and browser verification remain outstanding. The source app is configured for `SHARED_APPS` only; verify the `exams.0001_initial` migration in deployment logs before enabling uploads.

## Add an isolated local Supabase sandbox workflow (2026-11-24)

- Finding: The project auto-loaded only the repository-root `.env`, so there was no safe in-repository workflow for running the app with a separate Supabase test project's values without risking accidental reuse of the production environment.
- Change: Added opt-in `DJANGO_ENV_FILE` selection, which errors if an explicitly requested file is missing; documented a loopback-only local `runserver` workflow that uses a dedicated Supabase test project with a session-capable database connection; added a credential-free example environment file. Existing `.env` and Render configuration were not modified.
- Files touched: `mysite/mysite/settings.py`, `local-sandbox.env.example`, `docs/LOCAL_SANDBOX.md`, `README.md`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, settings loaded only `.env`; after, callers may explicitly select `.env.sandbox` without changing the existing default. `compileall`, `manage.py check`, and `git diff --check` pass. `check --deploy` reports six expected local-debug/insecure-cookie warnings. `makemigrations --check --dry-run` reports no model changes but cannot check migration history because the disposable localhost PostgreSQL endpoint is unavailable. `manage.py test` fails during test discovery: `mysite.settings_test` has an empty app registry, so core and Django models report they are not installed. The default development settings do register `core` and `exams`. No Supabase connection or migration was attempted.
- Remaining risk: A Supabase test project and local environment file must be created/configured by the user. Database migrations write to whichever database `DATABASE_URL` selects, so the project identity must be verified before running migrations. Automated tests remain blocked by test-settings initialization and the absent local PostgreSQL server. A tracked migration helper contains a credential-like literal; it must not be reused, and should be rotated if valid.

## Restore recovery snapshot (2026-11-24)

- Finding: The recovery copy at `../uni-cot-recovery-backup-20261124-185835` had corrupted Git metadata and a missing/broken HEAD, but its committed tip `93fde3395aa3a3c1751d1ed0f8c0274838725911` and recovery log identified the restorable state.
- Change: Restored the backup's post-tip tracked and staged changes into `admin-controller-fix` as commit `e734ee0`, including test settings recovery and removal of the obsolete `mysite/test_settings.py`. No production credentials or database data were accessed.
- Files touched: `README.md`, `docs/DEPLOY_RENDER_FREE.md`, `docs/REMEDIATION_LOG.md`, `manage.py`, `mysite/core/tests.py`, `mysite/core/views.py`, `mysite/service/tests.py`, `mysite/service/views.py`, `mysite/settings_test.py`, `mysite/test_settings.py`, `render.yaml`, `templates/timetable.html`.
- Before/after evidence: The backup and current branch already shared committed tip `93fde33`; 11 recovery files differed from that tip. Restored snapshot applied cleanly and was committed. `python3 -m compileall -q .` passed; `manage.py check` passed; `manage.py check --deploy` reported 5 existing security warnings; `makemigrations --check --dry-run` reported no changes. Full tests were attempted with a disposable local endpoint but stopped during test-model discovery with 4 app import errors before database setup.
- Remaining risk: The backup remains Git-corrupted and should not be used as a live repository. The restored tests require app setup diagnosis and a running isolated PostgreSQL sandbox for database-backed verification.

## Tighten timetable setup, persistence, and public-state consistency (2026-11-24)

- Finding: The owner timetable link used a fixed `setup=1` parameter while the iframe opened with only `manage=1`; backend setup behavior depended on the query flag rather than whether persisted tenant state matched the founder source. Saves also lacked a stale-write check, and duplicate source lesson keys could discard tenant overrides during reconciliation. The timetable API accepted owner sessions without rechecking current owner and tenant activity.
- Change: Derive setup/reconciliation mode from the current founder source version and tenant publication state; remove the permanent setup flag from the dashboard link; require the current state revision on owner writes and reject stale revisions; validate unique schedule IDs; recheck active owner/tenant access for read privacy and writes; handle invalid UTF-8 JSON; queue source overrides so repeated lesson keys are preserved; surface API save errors in the editor. Added setup, stale write, persistence/fresh-read, authorization, validation, and query-count regression tests.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`, `mysite/service/views.py`, `mysite/service/tests.py`, `templates/timetable.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Pinned dependencies were installed in `/tmp/uni-cot-test-venv` (Python 3.12). `compileall`, `node --check static/js/tenant-live.js`, `manage.py check`, `manage.py check --deploy`, `makemigrations --check --dry-run`, migration-graph loading (36 files, 7 leaves), 6 timetable template tests, and `git diff --check` pass. Full `manage.py test` discovered 122 tests but could not create its test database because no PostgreSQL server is listening at the explicitly configured disposable localhost endpoint. No Supabase connection was made. Git metadata is now corrupt (an empty object prevents `git status`/HEAD inspection); `.git/HEAD` points at `admin-control-fixup`, so the requested branch/commit cannot be confirmed. The untracked schema file was left untouched.
- Remaining risk: Database-backed timetable tests, query counts, CSRF enforcement, concurrent PostgreSQL writes, and browser rendering/live refresh remain unverified. The endpoint now requires `expected_revision`, so external clients that directly call this owner-write API must send the revision returned by GET. Polling remains the current live-update mechanism; updates appear on the existing polling interval.

## Guard test execution and document Supabase connection requirements (2026-11-24)

- Finding: Test settings inherited the runtime PostgreSQL `DATABASE_URL`, risking test database creation/removal on the production Supabase server. The test settings filename also matched Django's `test*.py` discovery pattern. Runtime docs allowed transaction-pooler use even though django-tenants changes PostgreSQL `search_path` across tenant schemas.
- Change: Test runs now force a separately named settings module, `mysite.settings_test`, which is not picked up by test discovery. That module requires `TEST_DATABASE_URL`, enforces the `django_tenants.postgresql_backend`, accepts only loopback hosts and the sandbox database name, rejects the runtime target, and disables persistent test connections. Updated README and Render deployment docs to require Supabase session pooler (5432) or direct PostgreSQL for tenant web traffic and explain test database isolation/permissions.
- Files touched: `manage.py`, `mysite/settings_test.py` (renamed from `mysite/test_settings.py`), `README.md`, `render.yaml`, `docs/DEPLOY_RENDER_FREE.md`, `docs/REMEDIATION_LOG.md`.
- Evidence: Installed the exact `requirements.txt` pins in an isolated Python 3.12 environment at `/tmp/uni-cot-test-venv`; Django 4.2.11, django-tenants 3.5.0, and psycopg2-binary 2.9.9 import. `manage.py check` passes; `check --deploy` reports 5 existing security warnings; `makemigrations --check --dry-run` reports no model changes, with migration-history check unable to connect to the safe dummy endpoint; all 36 migration files load into the Django 4.2 graph with 7 leaf nodes; the 6 non-database timetable template tests pass. Full test run safely targeted localhost and stopped at database creation because local PostgreSQL is not running. `pg_isready` reports no response on localhost:5432. No production data or Supabase endpoint was accessed. PostgreSQL server version and actual configured Supabase pool mode remain unverified because `.env` was not read and no database connection was made.
- Remaining risk: A PostgreSQL server/role with `CREATEDB` and schema creation privileges is required to run integration tests and verify the public and tenant migration paths. The current runtime pooler mode cannot be established without inspecting deployment configuration or a sanitized environment report. A migration helper contains a credential-like literal in its source; it was not copied into output or modified, but should be reviewed and rotated if it is a real credential.

## Isolated PostgreSQL test execution boundary (2026-11-24)

- Finding: Test settings require the dedicated local `unicott_test` PostgreSQL target and reject remote hosts. This code-only run is not authorized to start Docker/PostgreSQL or connect to any database.
- Change: Kept test settings' local-target restrictions. README now describes the disposable local PostgreSQL requirement without linking to sandbox setup material absent from this checkout.
- Files touched: `README.md`, `docs/REMEDIATION_LOG.md`.
- Evidence: Docker is available to the host but its socket is inaccessible to this workspace (`permission denied`); no database was contacted. The Compose setup and sandbox guide are absent from the current checkout, so no container or schema evidence is claimed.
- Remaining risk: PostgreSQL schema creation/migrations, tenant isolation, transactional concurrency, and database-backed tests remain unverified.

## Timetable code-only audit and reader source privacy (2026-11-24)

- Finding (P1): `api_timetable_state` stripped the founder workbook URL only inside the real-tenant branch. A public unauthenticated reader could call the state API and receive that URL.
- Change: Remove the workbook URL from state API responses for every non-owner, including public readers. Added mock-based API coverage for public and tenant reader privacy, stale-source hiding, read-only and unauthenticated PUT rejection, malformed/invalid UTF-8 JSON, stale revisions, and repeat ETag requests.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`, `README.md`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, URL removal was nested under `if is_real_tenant`; after, it is applied to all non-owner scopes. Seven mock API tests pass without database setup. Twenty-six database-free core tests pass across nine `SimpleTestCase` classes, including six timetable template tests. Python compilation, Django `check`, migration drift, three URL resolutions, rendered inline script `node --check`, and `git diff --check` pass. `check --deploy` exits successfully with six warnings under temporary verification settings (`DEBUG=True`, dummy key, and unset production TLS settings). No database connection was made.
- Review-only: Setup mode is derived from current published/source-version state; owner UI/API share `_has_owner_admin_access`; writes require and lock-check `expected_revision`; CSRF middleware is active and the PUT sends `X-CSRFToken`; reconciliation queues repeated lesson matches and retains temporary activities; status/venue/switch actions use schedule IDs; the polling client retains ETags, stops while hidden, backs off on errors, and has one timer per resource. Schedule IDs are checked for presence and uniqueness, but arbitrary unique IDs cannot be matched to founder workbook occurrences by the current server-side validation. Validating workbook membership would require a server-side source parsing/identity contract and remains unresolved.
- Remaining risk: No database-backed or browser verification was run. Public/tenant schema migrations, actual tenant isolation, `select_for_update` concurrency, persistence failures, CSRF middleware behavior, and the full test suite require the isolated PostgreSQL/browser runs. Production PostgreSQL version and Supabase pool mode remain unconfirmed.

## Shrink timetable header buttons at every screen size (2026-11-23)

- Finding: Global mobile button rules enlarged the timetable manager's function buttons to 36px, and the venue action was also larger than its neighboring controls.
- Change: Set manager header buttons to compact 24px height, smaller horizontal padding, and 0.62rem text; reduced the venue plus icon as well. The scoped rule overrides the mobile and short-screen button sizing rules.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added a template assertion for the scoped compact button rule. Template compilation, `compileall`, `manage.py check`, migration drift check, and `git diff --check` pass; `check --deploy` exits 0 with five existing security warnings. `manage.py test` cannot create its PostgreSQL test database because local PostgreSQL access is unavailable (`/var/run/postgresql/.s.PGSQL.5432`: Operation not permitted).
- Remaining risk: The button labels remain unchanged and can wrap to a second header row on very narrow screens.

## Align timetable controls to the right (2026-11-23)

- Finding: The timetable controls row aligned its buttons to the left below 900px and inherited a grid layout on mobile, so the function buttons did not stay at the right edge.
- Change: Set the controls bar to justify its items to the end and kept manager controls in a right-aligned flex row at mobile widths.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added template assertions for right-aligned controls. Template compilation, `compileall`, `manage.py check`, migration drift check, and `git diff --check` pass; `check --deploy` exits 0 with five existing security warnings. `manage.py test` cannot create its PostgreSQL test database because local PostgreSQL access is unavailable (`/var/run/postgresql/.s.PGSQL.5432`: Operation not permitted).
- Remaining risk: If the controls exceed the available width, they wrap while remaining right-aligned.

## Show imported timetable semester on mobile (2026-11-23)

- Finding: Mobile CSS hid the header subtitle, and timetable rendering never copied the imported workbook title into the visible `institutionSubtitle` element. Mobile users therefore could not see the semester/year from the Excel timetable.
- Change: Kept the subtitle visible at mobile widths, formatted semester and academic year from the imported institution title, and refresh the subtitle whenever the grid renders.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added template regression assertions for visible mobile subtitle and imported-title binding. Template compilation, `compileall`, `manage.py check`, migration drift check, and `git diff --check` pass; `check --deploy` exits 0 with five existing security warnings. `manage.py test` cannot create its PostgreSQL test database because local PostgreSQL access is unavailable (`/var/run/postgresql/.s.PGSQL.5432`: Operation not permitted).
- Remaining risk: Workbooks whose title uses an unrecognized semester or academic-year format fall back to displaying the original title.

## Move the venue action into the timetable header (2026-11-23)

- Finding: The venue action sat below the timetable in a separate bottom bar. Its margin and flex positioning added to the workspace height and could make the admin timetable look displaced or overflow its frame.
- Change: Moved the venue button into the header controls row, removed the bottom action bar and its sticky/spacing rules, and guarded its event binding for reader pages where the manager header is absent.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added a template regression assertion that the button is in the header and the bottom bar is absent. Template compilation, `compileall`, `manage.py check`, and migration drift check pass; `check --deploy` exits 0 with five existing security warnings. `manage.py test` cannot create its PostgreSQL test database because local PostgreSQL access is unavailable (`/var/run/postgresql/.s.PGSQL.5432`: Operation not permitted). `git diff --check` passes.
- Remaining risk: Header controls can wrap on narrow screens; the venue action remains available on the wrapped row.

## Let admin timetable containers grow with lesson content (2026-11-23)

- Finding: Manager mode fixed each timetable row and lesson card to a compact height, clipped lesson text, and reported iframe height using a fixed per-row estimate. Longer titles, lecturer names, venues, or management controls could overflow without growing the table or iframe.
- Change: Manager mode now uses natural page, table, row, and card heights; lesson details wrap without line clamping; and the timetable reports its measured document/table height to the dashboard iframe. Reader mode retains its existing layout.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Updated template regression assertions to require natural manager row/card sizing and measured iframe height. `compileall`, `manage.py check`, and migration drift check pass; `check --deploy` exits 0 with five existing security warnings. `manage.py test` could not create its PostgreSQL test database because local PostgreSQL access is unavailable (`/var/run/postgresql/.s.PGSQL.5432`: Operation not permitted). `git diff --check` passes.
- Remaining risk: Very long schedules can make the admin overlay taller than the viewport; the overlay already supports vertical scrolling. The iframe's existing 1,800px cap remains.

## Grow the admin timetable container with its content (2026-11-22)

- Finding: The Schedule and Venue Management iframe has a fixed viewport-based height, so added timetable rows or controls cannot increase the visible management container. The 768px iframe breakpoint also switched viewport row fitting on near an 800px outer dashboard width, causing abrupt changes and possible feedback.
- Change: Manager rows now use a stable 51px target at every width. The timetable reports height from row count and its controls to its same-origin dashboard parent after rendering and resizing; the parent validates the source and message origin, skips negligible height changes, and grows the iframe up to a bounded height. The admin overlay can scroll as the section grows.
- Files touched: `templates/timetable.html`, `templates/system_index.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added template assertions for the parent source/origin checks, fixed row sizing, and height-change guard. `compileall`, `manage.py check`, migration drift check, and `git diff --check` pass. Full suite: 115 tests passed. `check --deploy` exits 0 with five existing HTTPS/HSTS/DEBUG warnings.
- Remaining risk: Extremely large timetable layouts are capped at 1,800px; the dashboard overlay remains vertically scrollable.

## Undo the compact scrolling admin timetable (2026-11-22)

- Finding: The requested rollback restores the previous admin timetable header and viewport-fitted grid.
- Change: Restored the timetable brand, removed the 51px row and internal scroll overrides, and re-enabled desktop row fitting.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Updated template assertions for the restored brand and row fitting. `compileall`, `manage.py check`, migration drift check, and `git diff --check` pass. Full suite: 115 tests passed. `check --deploy` exits 0 with five existing HTTPS/HSTS/DEBUG warnings.
- Remaining risk: The grid is fitted to its viewport; full schedule details may be abbreviated in short embedded areas.

## Use a compact admin timetable with contained vertical scrolling (2026-11-22)

- Finding: The admin iframe shares limited height with its controls; the timetable grid was cut off below Thursday, and its header branding and admin buttons consumed space.
- Change: Removed the timetable brand block in manager mode, tightened the owner toolbar and table cells, set weekday rows to the supplied 51px size, and made `.table-scroll` an internally scrollable region with sticky time headers.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added template assertions for the removed brand, compact row sizing, and contained scrolling. `compileall`, `manage.py check`, migration drift check, and `git diff --check` pass. Full suite: 115 tests passed. `check --deploy` exits 0 with five existing HTTPS/HSTS/DEBUG warnings.
- Remaining risk: Short iframe heights require scrolling within the timetable region to reach lower days; the page controls remain visible.

## Fit the admin timetable grid to the PC viewport (2026-11-22)

- Finding: The screenshot shows the timetable table clipped below Thursday because its seven day rows keep content-driven heights inside a fixed-height dashboard iframe. Owner controls also leave empty outlined pills after their inputs are hidden.
- Change: Size desktop timetable rows from the visible grid height and recalculate on browser resize. Constrain lesson-card content to each row and hide the now-empty control pills in manager mode.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added rendered-template assertions for row fitting, resize handling, and hidden empty manager controls. `compileall`, `manage.py check`, migration drift check, and `git diff --check` pass. Full suite: 115 tests passed. `check --deploy` exits 0 with five existing HTTPS/HSTS/DEBUG warnings.
- Remaining risk: Very short viewports may truncate lesson details inside a row; clicking its card still opens the full details.

## Roll back the three recent timetable layout changes (2026-11-22)

- Finding: The mobile day-card layout, desktop row fitting, and compact cohort navigation diverged from the previous timetable presentation.
- Change: Reverted those three layout changes and restored the earlier timetable grid and viewport behavior.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Removed assertions for the reverted UI changes. `compileall`, `manage.py check`, migration drift check, and `git diff --check` pass. Full suite: 115 tests passed. `check --deploy` exits 0 with five existing HTTPS/HSTS/DEBUG warnings.
- Remaining risk: This restores the earlier grid behavior, including its existing clipping on constrained viewports.

## Return to mobile day cards (2026-11-22)

- Finding: The regular grid on phones was not the mobile layout requested after the grid restoration.
- Change: Reinstated day-by-day cards on phone widths while keeping the standard timetable grid on desktop and preserving its all-days row sizing.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Updated rendered-template assertions for mobile day cards and lecturer details. `compileall`, `manage.py check`, migration drift check, and `git diff --check` pass. Full suite: 115 tests passed. `check --deploy` exits 0 with five existing HTTPS/HSTS/DEBUG warnings.
- Remaining risk: Mobile displays the week as vertical day cards; desktop remains the original grid.

## Restore the standard timetable grid on mobile (2026-11-22)

- Finding: The mobile day-card presentation differed from the regular timetable grid.
- Change: Restored the regular grid at all screen sizes. On narrow screens, the full-width grid scrolls horizontally instead of being clipped or replaced with day cards. The desktop row-fit and compact cohort navigation fixes remain.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Updated template assertions to require the timetable grid and its horizontal mobile scroll behavior. `compileall`, `manage.py check`, migration drift check, and `git diff --check` pass. Full suite: 115 tests passed. `check --deploy` exits 0 with five existing HTTPS/HSTS/DEBUG warnings.
- Remaining risk: The narrow-screen grid needs horizontal scrolling to reach all time columns.

## Keep all timetable days visible in the admin view (2026-11-22)

- Finding: The admin timetable used fixed-height rows with hidden overflow. Its wrapping cohort buttons and lesson content could increase row/header height until the final weekday rows were clipped.
- Change: The cohort buttons now stay on one compact horizontal strip. Desktop timetable rows are sized from the available table viewport and recalculated on resize; lesson card content is constrained within each row.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added template regression assertions for dynamic row sizing, resize handling, and the compact cohort navigation. `compileall`, `manage.py check`, migration drift check, and `git diff --check` pass. Full suite: 115 tests passed. `check --deploy` exits 0 with five existing HTTPS/HSTS/DEBUG warnings.
- Remaining risk: On unusually short embedded viewports, lesson text is abbreviated inside the grid; clicking a lesson still opens its full details and controls. The local preview database reports one unapplied core migration and missing timetable source table, so API-backed admin saves may fail until its schema is updated. I left that database untouched.

## Show the complete timetable on mobile (2026-11-22)

- Finding: The 14-column timetable was constrained to phone width and its scroll container hid overflow, so schedule columns and lesson details were clipped.
- Change: Kept the full timetable grid for larger screens and added a mobile day-by-day view with each class's time, course, lecturer, and venue. Mobile pages now scroll vertically so the schedule is reachable without horizontal clipping.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added reader-template assertions for the mobile schedule, time labels, visible lecturer details, and vertical scrolling. `python3 -m compileall -q .`, `node --check` on the timetable script, and `git diff --check` pass. Django checks and tests could not start because Django is missing from `.venv` (`ModuleNotFoundError: No module named 'django'`).
- Remaining risk: The full week requires vertical scrolling on a phone; its dense 14-slot grid cannot remain legible within a narrow phone viewport.

## Public service route uses demo timetable mode (2026-11-22)

- Finding: The public system uses the `/service` URL prefix, so the first demo iframe branch accidentally used the tenant-management query and opened reader mode.
- Change: The iframe URL now distinguishes actual tenant schemas from the public schema: tenants use the owner-gated route, while the public `/service` route explicitly uses `?demo=1`.
- Files touched: `templates/system_index.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added a routing regression assertion; both focused demo/owner checks pass. Full suite: 115 tests passed. Compile, Django check, and `git diff --check` passed.
- Remaining risk: The public demo stores edits only in the visitor's browser by design.

## Show timetable administration in the public demo (2026-11-22)

- Finding: The public system’s Schedule and Venue Management iframe opened the ordinary public reader route, so the unauthenticated showcase displayed no admin controls.
- Change: The public dashboard now opens an explicit demo-management mode without authentication. That mode shows the owner controls but saves edits only to browser local storage; the public API still rejects state writes. Tenant workspaces continue to require the authenticated owner session and persist to their own schema.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`, `templates/system_index.html`, `templates/timetable.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added tests for demo-mode controls, browser-local persistence path, deferred iframe loading, and owner-mode rendering. Full suite: 115 tests passed. `compileall`, `check`, migration drift check, and `git diff --check` passed. `check --deploy` retains five existing warnings.
- Remaining risk: Demo edits are intentionally browser-local and do not persist across browsers; visual browser verification remains outstanding.

## Load owner schedule tools after authentication (2026-11-22)

- Finding: The hidden Schedule and Venue Management iframe loaded during the initial public page request, before owner login, and stayed in read-only mode when later revealed.
- Change: Removed its eager `src`; `openScheduleManagement()` now loads/refreshes the frame only after the owner access check passes. Server-side timetable authorization remains session-based.
- Files touched: `templates/system_index.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added tests for deferred iframe loading after the owner gate and owner-session rendering of the management timetable. Full suite: 114 tests passed. `compileall`, `check`, migration drift check, and `git diff --check` passed. `check --deploy` retains five existing warnings.
- Remaining risk: A live owner login/browser session was not available for an end-to-end iframe interaction check.

## Center the course detail popup on mobile (2026-11-22)

- Finding: The shared mobile modal rule aligns `.popover-card` to the bottom as a bottom sheet, so the course detail popup did not appear centered.
- Change: Centered `#scheduleModal` on mobile and constrained the card to the viewport with internal scrolling when needed.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added a rendered-template assertion for the centered mobile modal rule. Full suite: 112 tests passed. `compileall`, `check`, `makemigrations --check --dry-run`, and `git diff --check` passed. `check --deploy` retains five existing warnings.
- Remaining risk: Visual confirmation on a physical mobile browser remains outstanding.

## Reduce timetable grid height on mobile (2026-11-22)

- Finding: The mobile reader grid stretched its rows to fill the available viewport, making the schedule look vertically distorted.
- Change: On reader views at mobile widths, the grid now uses its natural height and rows are capped between 38 and 46px based on viewport height; lesson cards and sheet padding were tightened to match.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added reader-render regression assertion for the mobile row sizing. Full suite: 112 tests passed. `compileall`, `check`, `makemigrations --check --dry-run`, and `git diff --check` passed. `check --deploy` retains five existing warnings.
- Remaining risk: Mobile browser visual confirmation remains outstanding.

## Simplify public timetable view (2026-11-22)

- Finding: The public timetable popup spent vertical space on Find/Class controls and repeated read-only instructions that public visitors do not need.
- Change: Removed those controls and both read-only notice messages from reader views; owner controls and the timetable itself remain available. Guarded optional control lookups so the shared timetable script initializes without reader controls.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Reader rendering regression verifies no topbar, Find/Class elements, or read-only notice. Full suite: 112 tests passed. `compileall`, `check`, `makemigrations --check --dry-run`, and `git diff --check` passed. `check --deploy` retains five existing security warnings.
- Remaining risk: Visual browser verification remains outstanding.

## Allow same-origin timetable popup embedding (2026-11-22)

- Finding: Django sent `X-Frame-Options: DENY` on the timetable route, so Firefox refused to render it inside the dashboard popup.
- Change: Set `X-Frame-Options: SAMEORIGIN` on the timetable view only. Other application pages keep the existing deny policy.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Confirmed the prior response header was `DENY`; added a regression test for `SAMEORIGIN`. Full suite: 112 tests passed. `compileall`, `check`, and migration drift checks passed. `check --deploy` reports the five existing HTTPS/HSTS/DEBUG warnings.
- Remaining risk: Browser verification on Firefox remains outstanding.

## Public timetable popup presentation (2026-11-22)

- Finding: The public/member timetable duplicated the branded top navigation inside the timetable view, and the system shortcut occupied more horizontal space than its label.
- Change: Public/member timetable rendering now omits the branded `.topbar` while keeping Find/Class controls in a compact reader toolbar. The system shortcut is a small, left-aligned, text-width button that opens a dismissible timetable popup with an X close button. Owner timetable navigation remains direct.
- Files touched: `templates/timetable.html`, `templates/system_index.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Reader template rendered without `.topbar` and retained both Find/Class controls. `compileall`, `check`, template render, `git diff --check`, and the full 111-test suite passed. `check --deploy` completes with five existing deployment warnings; migration drift check reports no changes.
- Remaining risk: Browser visual verification remains outstanding.

## Shared timetable and venue management (2026-11-22)

- Finding: The standalone timetable component had no project routes or persistence, and its local browser storage could not share founder updates across owner tenants. Public timetable users also had no enforced read-only path.
- Change: Added a founder-only shared Excel source stored in the public schema, tenant-scoped schedule/venue JSON state, owner-only writes, and a timetable route that renders the existing timetable component. Founder dashboard now uploads/replaces/deletes the source workbook. Owner dashboard has Schedule and Venue Management plus compact cohort navigation; public/member views support Find/Class and show an informational read-only popup. When the founder replaces the workbook, each tenant view merges the new baseline with matching owner status/venue overrides by cohort, day, slot, course code, and title. Added PostgreSQL/Supabase schema guidance.
- Files touched: `mysite/core/models.py`, `mysite/core/migrations/0007_timetable_state_and_shared_source.py`, `mysite/core/views.py`, `mysite/core/urls.py`, `mysite/core/tests.py`, `templates/timetable.html`, `templates/admin_only/founder_SAAS_system_control.html`, `templates/system_index.html`, `docs/TIMETABLE_SUPABASE_SCHEMA.sql`, `docs/REMEDIATION_LOG.md`.
- Evidence: `compileall`, `git diff --check`, Django template compilation, `manage.py check`, and `makemigrations --check --dry-run` passed. Full test suite: 111 tests passed, including `assertNumQueries` coverage for the timetable read and founder-source endpoints. `check --deploy` completed with five existing DEBUG/HTTPS cookie/HSTS warnings. Database-backed tests used the isolated Django test database.
- Remaining risk: Live browser rendering and a real Cloudinary upload/replace/delete cycle were not verified. The founder workbook contents are parsed in the browser with the project’s existing SheetJS asset. Run the new core migration in public and every tenant schema during deployment; the SQL file is the equivalent schema reference.

## Owner dashboard bulk clear and user table footer spacing (2026-11-21)

- Finding: User table zoom used `transform: scale()`, shrinking the visible table while leaving its unscaled height in document layout. The combined clear action issued one DELETE request per user and group, did not show a spinner, and left integer-ID membership rows behind.
- Change: Removed the table transform so zoomed font and cell sizing determine its actual layout height, tightened the footer action spacing, and changed the combined action to one owner-scoped bulk request with a visible loading overlay. The bulk endpoint atomically deletes scoped membership rows, groups, and users while preserving the existing user-only clear behavior.
- Files touched: `templates/system_index.html`, `mysite/core/views.py`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: `python3.12 -m compileall -q .`, `manage.py check`, and `makemigrations --check --dry-run` pass; the deployment check exits 0 with five existing security warnings. The focused tenant-scope/query-count regression passes at 14 queries (including django-tenants search-path setup), and the full suite passes all 108 tests. Browser visual verification was not run.
- Remaining risk: Large tenants still require database time proportional to rows deleted, but the operation no longer incurs one HTTP round trip per row.

## Full-suite failure follow-up and groups serialization query (2026-11-21)

- Finding: The first verification run exposed stale test assumptions for current `TenantLive` behavior, Redis-gated readiness, django-tenants search-path statements, logger names, and plain `JsonResponse` objects. It also exposed a real extra query per serialized group because `assignment_mode` was read after being deferred by `.only()`.
- Change: Selected `assignment_mode` with the group list; updated affected tests to assert the current implementation and count schema-switch statements; explicitly enabled the Redis readiness probe in its failure test; and decoded the direct `JsonResponse` body correctly.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`, `mysite/customers/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: All 7 formerly failing tests pass; full `manage.py test` passes all 108 tests. The existing query-count assertion for group member summaries now passes at 10 queries after removing the deferred-field lookup.
- Remaining risk: The test suite does not replace live browser confirmation of the dashboard footer spacing.

## Owner table overflow and group sort clarity (2026-11-07)

- Finding: Long owner names could overflow the constrained Full Name cell, and Group Management sort choices did not clearly communicate direction.
- Change: Let the owner table size columns naturally, allow long names to wrap within a bounded readable column, preserve registration numbers on one line, and add explicit ascending/descending group-name, group-size, and leader-priority choices.
- Files touched: `templates/system_index.html`, `templates/groups.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Template JavaScript syntax and diff checks passed.
- Remaining risk: Responsive behavior should still be confirmed in a deployed browser at narrow widths.

## Owner user total badge (2026-11-06)

- Finding: The owner User Database showed the Add User control but did not expose the total number of users in the table.
- Change: Added a total-users badge beside the green Add User button. The badge uses the complete `userData` collection, so filtering does not change the account total.
- Files touched: `templates/system_index.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Template structure and JavaScript syntax checks passed.
- Remaining risk: Live browser verification is recommended after deployment.

## Groups member data overwrite protection (2026-11-06)

- Finding: After the public member directory loaded, the later groups response replaced it with group-detail members. This could clear the visible user list after the spinner had already disappeared.
- Change: Preserve non-empty authoritative member-directory data and use group-detail members only when the member directory returned no users.
- Files touched: `templates/groups.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Template syntax and focused overwrite-protection checks passed.
- Remaining risk: If both endpoints return empty data, the page correctly shows an empty directory.

## Groups spinner pageshow race (2026-11-06)

- Finding: The normal `pageshow` event immediately called `hidePageLoader()`, hiding the member-loading spinner before the initial users request completed.
- Change: Only hide the page loader on `pageshow` after the initial member load has completed; normal refreshes now keep the spinner visible until users are rendered or an error is shown.
- Files touched: `templates/groups.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Template syntax and focused pageshow lifecycle checks passed.
- Remaining risk: Live browser verification on a cold refresh remains recommended.

## Groups stable initial loading and spinner state (2026-11-06)

- Finding: Repeated page actions could start overlapping initial data loads, while the page gave no clear loading state and visibility refreshes could compete before the first member page was ready.
- Change: Serialize the initial `loadData()` call, track completion of the first member response independently from groups loading, show the page spinner during that phase, and allow visibility refresh only after the member table is ready.
- Files touched: `templates/groups.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Template syntax, single-flight loading, spinner lifecycle, and visibility-guard checks passed; live refresh verification remains recommended.
- Remaining risk: API failures still depend on the existing retry/error UI.

## Groups initial refresh paint isolation (2026-11-06)

- Finding: The initial member response could be followed by a synchronous full render of groups and flagged rows, blocking the browser from painting the member table. Returning to the tab triggered a visibility refresh and made the data appear.
- Change: Defer the final secondary render after initial loading and delay visibility-triggered refreshes until initial member loading is complete.
- Files touched: `templates/groups.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Template syntax, scheduling, and focused first-render checks passed; live browser refresh verification remains recommended.
- Remaining risk: Very large group/flagged datasets can still consume resources after the member table is visible.

## Groups header and owner navigation load stability (2026-11-06)

- Finding: The groups header included extra Top and Flagged controls, while repeated User Management navigation could overlap full initialization and user refresh requests. Owner mobile search also lacked the groups page's focused sticky behavior, and full names could wrap.
- Change: Keep only Other Sign Ups and Back in the groups header, add focused sticky owner search behavior and non-wrapping names, and serialize dashboard initialization/user loads to prevent competing requests.
- Files touched: `templates/groups.html`, `templates/system_index.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Template syntax and focused single-flight/layout checks passed; live navigation and mobile keyboard verification remain recommended.
- Remaining risk: Network/server latency can still affect first load, but duplicate initialization requests are prevented.

## Mobile search visibility and owner actions width (2026-11-06)

- Finding: On mobile, focusing the member search field could leave the keyboard covering the table, while the owner dashboard Actions column was too narrow for the final flag/unflag button.
- Change: Make the member filter container sticky on narrow screens and scroll the focused search field into view after the keyboard opens. Widen the owner Actions column and keep its action buttons on one line.
- Files touched: `templates/groups.html`, `templates/system_index.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Template checks and focused DOM/CSS assertions passed; physical mobile keyboard verification remains recommended.
- Remaining risk: Browser keyboard viewport behavior varies by mobile operating system.

## Groups refresh scheduling and owner table structure (2026-11-06)

- Finding: Background-tab throttling could postpone the deferred groups/flagged rendering task until the tab regained focus. The owner user table also lacked a row-number column and allowed registration numbers to wrap.
- Change: Use a normal short timer for deferred secondary groups rendering, add a numbered column to the owner user table, and keep registration numbers on one line with horizontal scrolling preserved.
- Files touched: `templates/groups.html`, `templates/system_index.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Template JavaScript syntax and diff checks passed; live browser refresh and responsive verification remain recommended.
- Remaining risk: Browser background throttling can still delay network responses, but rendering no longer depends on idle-callback execution.

## Groups member table priority (2026-11-06)

- Finding: The groups page rendered the full groups cards and flagged table during the first member response, blocking the browser while large tenants were being processed and delaying search interaction.
- Change: The first member page now prioritizes the member table and defers secondary groups and flagged-table rendering until the browser is idle.
- Files touched: `templates/groups.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Template JavaScript syntax and focused rendering-path checks passed; live tenant interaction timing remains recommended.
- Remaining risk: Rendering many group cards can still consume resources after the member table becomes interactive.

## Groups member data fast initial loading (2026-11-06)

- Finding: The groups page fetched paginated users and groups sequentially and waited for every page before rendering the member table, delaying search availability for large directories.
- Change: The first user page now renders immediately, remaining pages load concurrently, and the complete result is merged after background loading finishes.
- Files touched: `templates/groups.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Focused pagination and template JavaScript checks passed; live tenant timing remains recommended.
- Remaining risk: Very large responses still require browser memory and rendering time after all pages arrive.

## Groups member filter field normalization (2026-11-05)

- Finding: The member filter assumed one exact field shape, while different existing member-loading paths can expose group, registration, email, phone, and name values under equivalent aliases. This made selected search modes return no results for refreshed member data.
- Change: Added a small shared member-search value helper and normalized status comparison so all existing member payload shapes use the same case-insensitive partial-match filtering.
- Files touched: `templates/groups.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: JavaScript syntax, filter-mode, alias-field, empty-search, and status checks passed.
- Remaining risk: Browser verification against a live tenant remains recommended.

## Countdown card mobile time picker consistency (2026-11-05)

- Finding: Flatpickr automatically switched the countdown end-time field to a native mobile picker on phones and tablets, bypassing the desktop picker state synchronization and allowing a stale/default time to be restored.
- Change: Disabled Flatpickr's mobile fallback for the countdown end-time field so desktop, mobile, and tablet use the same synchronized picker behavior.
- Files touched: `templates/system_index.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Template JavaScript syntax and diff checks passed; the end-time picker now explicitly uses `disableMobile: true`.
- Remaining risk: Live verification on physical mobile/tablet devices remains recommended.

## Countdown card edit-time picker synchronization (2026-11-05)

- Finding: Editing a countdown card updated the visible end-time input but not Flatpickr's internal selected date, so the picker could retain the create-form default time and submit/display that stale value.
- Change: Synchronize the Flatpickr instance whenever the default or existing card end time is written to the form.
- Files touched: `templates/system_index.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Template JavaScript syntax and diff checks passed; the edit path now updates both the input value and Flatpickr state.
- Remaining risk: Live browser verification against the deployed tenant and the full Django test suite remain pending.

## Countdown card timezone-preserving end time (2026-11-05)

- Finding: Countdown card create and update requests converted the selected local end time directly to a UTC ISO string, making the selected wall-clock time vulnerable to timezone reinterpretation at the API boundary.
- Change: Countdown card requests now send the selected end date/time with the browser's explicit timezone offset while retaining strict local input validation.
- Files touched: `templates/system_index.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: JavaScript syntax and focused local-time serialization checks passed.
- Remaining risk: Live browser verification against the deployed tenant and the full Django test suite remain pending.

## Countdown card selected time persistence (2026-11-05)

- Finding: Countdown card creation and editing passed the selected local date/time through the browser's string date parser before saving, which could reinterpret the selected time and cause posted cards to display a different end time.
- Change: Added strict local date/time parsing that constructs the selected date and time explicitly before converting it to the API's ISO timestamp for create and update requests.
- Files touched: `templates/system_index.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: `git diff --check` passed; the create and update paths now use the same validated local parser and preserve the selected end date/time before API serialization.
- Remaining risk: Browser-level verification against a live tenant and the full Django test suite remains pending.

## User Excel import/export and explicit group assignment (2026-10-23)

- Finding: The User Database had CSV export only, and group assignment actions did not provide the requested Excel workflow or a safe add-to-another-group path. The existing group move helper removes a user's other memberships; automatic reformat deletes and recreates groups and memberships.
- Change: Added owner-scoped four-column Excel export/import, row validation and duplicate skipping, a session-and-tenant-scoped two-hour latest skipped-row report, and import summary/count UI. Added an add-membership helper that preserves other memberships and used it in the existing add-member endpoint. The groups page now labels automatic assignment and warns that it deletes/recreates groups/memberships, and has a searchable, review-and-confirm manual assignment flow. Follow-up UI polish moved Excel actions above the user filters, adopted the Groups page's compact filter hierarchy, and matched the supplied workbook's mint header fill and green header text. The latest User Database layout places status/group filters inline, search below, Excel actions together beneath search, and a compact green person-plus action below; removed the unused CSV and text Add New User controls. The status/group selects and labels were reduced in width, padding, and text size, and the add-user circle is anchored at the control panel's left edge in normal document flow. On mobile, the filter selects now use 3px vertical/7px horizontal padding and the filter pair uses two tracks capped at 162px. Table zoom controls sit outside the filter panel below it, aligned to the right. The group detail card's Add Member action now offers Automatic (the previous first-unassigned-user flow) or Manual search. Manual search filters by all/name/registration number, displays existing group names without IDs, shows an add action only when the user is absent from the selected group, and keeps the search card open after successful adds until Done is clicked. Added matching search/select styling locally in `system_index.html`; the previous classes were unstyled there because their rules belong to the separate Groups template. Manual adds use the existing owner-authorized group-members endpoint so other memberships remain intact.
- Files touched: `mysite/core/views.py`, `mysite/core/urls.py`, `mysite/core/tests.py`, `templates/system_index.html`, `templates/groups.html`, `requirements.txt`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added regression tests for duplicate import continuation, multi-group membership, skipped report values, four-column export formatting, manual membership preservation, and tenant owner scope. `check` and `makemigrations --check --dry-run` passed using cached Django packages and temporary local settings. `check --deploy` exited successfully with five security warnings. Tests could not run because the Python 3.14 runner lacks a compatible PostgreSQL driver and local PostgreSQL server. Feature commit `66053e5` was pushed to the requested branch before this styling follow-up.
- Latest layout follow-up evidence: `python3 -m compileall -q .` and `git diff --check` passed. Django check, deploy check, migration check, and tests could not start because Django is not installed in the active interpreter (`ModuleNotFoundError: No module named 'django'`). The controls retain the existing filter/search IDs and `openAddUserModal()` action; the mobile filters use the requested compact dimensions, and zoom controls now render below the filter panel at its right edge. The group-card search UI uses the existing tenant-scoped `/api/group-members/` endpoint and does not introduce a new API or schema change.
- Group-card Add Member mode evidence: `node --check` passed for the extracted add-member flow, as did `python3 -m compileall -q .` and `git diff --check`. Django checks, migration check, and tests remain unavailable because the active interpreter has no Django installation. The UI reuses the existing scoped group-members POST endpoint; no views, URLs, models, or migrations changed. Latest follow-up keeps the modal open after success and rerenders membership badges; CSS provides explicit dark input/select surfaces and focus states. The manual card is dismissed only through its Done button.
- Remaining risk: The feature tests still need to run in the project's supported Python 3.12/PostgreSQL environment. This styling follow-up has not been committed or pushed.

## Spinner lifecycle and external-table registration (2026-09-21)

- Finding: several system/external-table actions did not show progress, while
  navigation or failed async actions could leave the full-screen overlay active.
  Public External Table Mode also attempted owner-only `/api/users/` and
  owner-only record creation, so a connected table was not a reliable public
  signup target.
- Change: added a 60-second spinner failsafe and operation feedback for table
  create/delete/member actions; public signup now uses registration validation
  plus the public external-table signup endpoint, preserves table-specific
  fields, and persists the owner’s selected table connection through tenant
  system settings. Owner add-member forms continue to use the selected table’s
  framework schema.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`,
  `templates/system_index.html`, `templates/external_tables.html`.
- Evidence: focused external/template tests pass (7 tests), full suite found
  120 tests and passed, compile/check/deploy/migration checks pass; deploy check
  has only the expected placeholder-secret warning.
- Remaining risk: cross-device browser verification of the public signup flow
  remains manual; the configured table must be active and visible.

## Public realtime WebSocket Phase B (2026-09-21)

- Finding: public visitors could only discover cross-device changes through
  30-second polling; the authenticated socket intentionally rejected anonymous
  sessions.
- Change: added an opt-in anonymous notification route with exact ready-tenant
  path resolution, same-origin validation, allowlisted public resource groups,
  per-IP/tenant/global capacity limits, idle/attempt limits, minimal payloads,
  and client reconnect/catch-up integration. Existing ETag polling remains the
  fallback and the flag defaults off.
- Files touched: `mysite/realtime.py`, `mysite/realtime_routing.py`,
  `mysite/mysite/settings.py`, `mysite/core/views.py`, `mysite/service/views.py`,
  `static/js/tenant-live.js`, four tenant templates, realtime tests,
  `docs/DEPLOY_RENDER_FREE.md`, `docs/PUBLIC_REALTIME_REPORT.md`.
- Evidence: 12 focused public socket/capacity tests pass; JavaScript is 2,999
  bytes and syntax-valid. The full 119-test suite passes in normal, reverse,
  and two shuffled orders; compile/check/deploy/migration gates pass.
- Remaining risk: no 100/300 idle-socket RSS/CPU/latency numbers are available,
  so Render enablement is NO-GO until measured. Keep the feature flag false.

## Slider realtime regression follow-up (2026-09-21)

- Finding: the shared TenantLive slider adapter treated the public slider as
  inactive unless its overlay or admin section was open, so an open tenant
  page could remain stale after an image was posted on another device.
- Change: kept the slider resource active whenever the visible tenant page is
  loaded; TenantLive still enforces visibility pause, single-flight requests,
  ETags, and backoff.
- Files touched: `templates/system_index.html`.
- Evidence: targeted template tests (2) and full suite (107) pass; compileall
  and Django check pass.
- Remaining risk: cross-device browser verification remains manual; polling
  delay is normally up to 30 seconds.

## Live updates: mutation reconciliation (2026-09-21)

- Finding: update/delete mutations invalidated only some cache families and
  often published no tenant notification; cached JSON lacked explicit
  revalidation/session variance headers; client refreshers could clear good
  state on transient errors or leave deleted records rendered.
- Change: centralized post-commit cache-version invalidation and resource
  publication in `core.views`; mapped user/group/table mutations to the
  affected live families; added `Cache-Control: no-cache` and `Vary: Cookie`;
  made system, groups, external-table, and properties adapters reconcile full
  successful lists and preserve state on failures; owner writes now refresh
  their TenantLive resource immediately.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`,
  `templates/system_index.html`, `templates/groups.html`,
  `templates/external_tables.html`, `templates/properties.html`,
  `docs/LIVE_UPDATES_FIX_REPORT.md`.
- Evidence: fail-first matrix recorded five pre-fix failures; focused mutation
  tests pass; full normal/reverse/shuffle suites pass with 107 tests; checks,
  compileall, migration check, and TenantLive Node tests pass.
- Remaining risk: browser two-device verification was not available; polling
  remains eventual (normally up to about 30 seconds), not instantaneous.

## STEP 0 — Baseline (2026-09-19)

- Finding: Baseline required before remediation.
- Change: Created the Python 3.12 virtual environment, installed the pinned requirements, copied the root performance review into this source-of-truth document location, and initialized Git metadata.
- Files touched: `.gitignore`, `docs/PERFORMANCE_REVIEW.md`, `docs/REMEDIATION_LOG.md`, `.git/` (uncommitted Git metadata), `.venv/` (ignored).
- Evidence: `.venv/bin/python --version` reports `Python 3.12.14`; Django reports `4.2.11`. `compileall` and `manage.py check` exited 0. `manage.py check --deploy` exited 0 with one warning caused by the deliberately short, command-scoped baseline secret.
- Remaining risk: `psql -d uni_cot_dev` and Django database operations fail with `FATAL: role "malochief" does not exist`. `makemigrations --check --dry-run` exited 0 but emitted that database-connection warning; the test suite found 13 tests but exited 1 before running them because it could not create the test database. Git has no configured author identity, so the required baseline commit and `perf/bottleneck-remediation` branch have not been created.

### Baseline rerun after local database setup

- Evidence: `psql -d uni_cot_dev` returned `uni_cot_dev | malochief`. `compileall`, `manage.py check`, `manage.py check --deploy`, and `makemigrations --check --dry-run` exited 0. The deploy check warning is solely from the deliberately short command-scoped secret.
- Test result: `manage.py test` ran 13 tests and exited 1 with 9 pre-existing errors. `mysite.service.tests` imports the missing `customers.models.get_public_tenant_domain`; core tenant tests fail while rendering because Cloudinary has no configured `cloud_name`. Django created and destroyed its temporary test database successfully.
- Remaining risk: the test suite is not green at baseline. These failures must be isolated and corrected before any remediation item can be marked verified.

## Founder dashboard hero overflow (2026-09-19)

- Finding: The founder dashboard hero must not expand beyond its page viewport.
- Change: Constrained `.fc-hero` to the available inline width and made its padding/border participate in that width calculation. Removed the explicit `overflow: hidden` rule at the request of the dashboard owner.
- Files touched: `templates/admin_only/founder_SAAS_system_control.html`.
- Evidence: `box-sizing: border-box`, `min-width: 0`, and `max-width: 100%` prevent the hero element itself from producing horizontal overflow in its flex/page container.
- Remaining risk: Browser/device visual testing is still required; the existing baseline suite has unrelated failures (missing Cloudinary test configuration and stale service-test import).

## P0-1 — Per-request session writes (2026-09-19)

- Finding: Read-only requests refreshed and persisted the session on every response, and production could fall back to a per-worker local cache.
- Change: Disabled `SESSION_SAVE_EVERY_REQUEST`, configured cache-backed sessions with an explicit one-week lifetime, and made `REDIS_URL` mandatory outside debug mode. Redis failures are no longer silently treated as cache misses.
- Files touched: `mysite/mysite/settings.py`, `mysite/core/tests.py`.
- Evidence: `SessionConfigurationTests.test_sessions_are_cache_backed_and_not_saved_on_every_request` asserts the configured session backend, alias, expiry, and disabled per-request saves.
- Remaining risk: Redis availability must be supplied and monitored in production. The full suite has pre-existing failures unrelated to this settings change.

## P0-2 — Polling storms (2026-09-19)

- Finding: countdown cards, properties, registration fields, users, and groups repeatedly downloaded full collections every 3–15 seconds.
- Change: Added ETag/`If-None-Match` support to cached JSON responses. Updated the polling clients to retain ETags, accept `304 Not Modified`, and use a 30-second visible-page interval instead of 3, 10, or 15 seconds.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`, `templates/system_index.html`, `templates/properties.html`, `templates/groups.html`.
- Evidence: `CachedJsonResponseTests.test_matching_etag_returns_not_modified_without_building_payload` passed; it confirms the response is 304 and skips the payload builder.
- Remaining risk: polling uses a fixed 30-second fallback interval; exponential retry backoff remains to be added before this item can be marked fully fixed.

## P0-3 — Tenant provisioning in web requests (2026-09-19)

- Finding: Tenant signup ran schema creation and migrations during the owner-signup transaction. A disabled synchronous flag only wrote a log line, leaving tenants without a provisioning path.
- Change: Added a durable database-backed provisioning queue and a tenant lifecycle (`pending`, `provisioning`, `ready`, `failed`). New tenants enqueue exactly one provisioning job and are not routable until the worker has completed schema provisioning and its migration-table health check. The `provision_tenants` management command atomically claims jobs, retries failures with bounded exponential delay, and recovers stale worker locks after a crash.
- Files touched: `mysite/customers/models.py`, `mysite/customers/migrations/0007_tenant_provisioning_lifecycle.py`, `mysite/customers/management/commands/provision_tenants.py`, `mysite/customers/tests.py`, `mysite/mysite/tenant_middleware.py`.
- Evidence: focused `customers.tests` provisioning suite covers queued creation, no schema work in the request, a worker success transition, retry state, and rejection of a pending tenant path.
- Remaining risk: production must run one dedicated worker process using `python manage.py provision_tenants`; until it does, newly registered tenants intentionally remain pending rather than receiving unsafe public-schema traffic.

## P0-4 — Cross-schema member login scan (2026-09-19)

- Finding: A member login without a tenant context loaded every active tenant and checked member credentials in each tenant schema.
- Change: Member authentication now requires a resolved tenant workspace. The login helper returns immediately for a public/no-tenant request and only opens the one resolved tenant schema; public member login retains its established tenant-URL guidance.
- Files touched: `mysite/service/views.py`, `mysite/service/tests.py`.
- Evidence: `CrossDeviceLoginTests.test_public_member_login_lookup_does_not_query_tenants` asserts that a public-context lookup executes zero database queries.
- Remaining risk: Members must use their tenant URL (the intended existing flow). A future public identity registry could support tenant-independent member login without reintroducing cross-schema scans.

## Test blocker — Public tenant host helper (2026-09-19)

- Finding: `service.tests` imported a removed `customers.models.get_public_tenant_domain` helper, preventing the whole test module from loading.
- Change: Restored the helper with explicit URL parsing so a configured public host is returned without scheme, port, or path.
- Files touched: `mysite/customers/models.py`.
- Evidence: `TenantDomainConfigTests.test_public_tenant_domain_strips_protocol` exercises the required normalization.
- Remaining risk: Database-backed test execution is still required.

## P0-5 — Founder dashboard tenant fan-out (2026-09-19)

- Finding: Founder dashboard rendering performed tenant-local aggregation and extra public-schema queries for every tenant.
- Change: Added a public metrics snapshot table and an offline refresh command. The dashboard now loads 25 tenants per page with bulk public metadata, domains, subscriptions, and metric snapshots; it performs no tenant schema switch during rendering.
- Files touched: `mysite/customers/models.py`, `mysite/customers/migrations/0008_tenantdashboardmetric.py`, `mysite/customers/management/commands/refresh_tenant_dashboard_metrics.py`, `mysite/core/views.py`, `templates/admin_only/founder_SAAS_system_control.html`.
- Evidence: `core.tests.FounderDashboardQueryTests` passed with 10 SQL statements for a 25-tenant page: five bounded public data queries plus django-tenants' five required `SET search_path` statements. The count does not grow with tenant count.
- Remaining risk: Production must schedule `python manage.py refresh_tenant_dashboard_metrics` so metrics remain current; snapshots are intentionally eventually consistent.

## P1-2 — External-table record counter scans (2026-09-19)

- Finding: Every external-table record create, update, or delete recalculated `record_count` with a full `COUNT(*)` scan.
- Change: Creates now increment and deletes decrement the stored counter atomically with database `F()` expressions; record updates no longer alter the count. Decrements are floored at zero. Added a reconciliation command for existing drift.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`, `mysite/core/management/commands/reconcile_external_table_counts.py`.
- Evidence: Pending focused counter tests.
- Remaining risk: Run `python manage.py reconcile_external_table_counts` once after deployment and periodically as an integrity check.

## P1-3 — Path tenant lookup overhead (2026-09-19)

- Finding: Every path-routed tenant request queried the tenant registry before application handling.
- Change: Added a 60-second cache for exact, validated path tenant tuples. A per-tenant cache version is bumped on tenant save/delete, invalidating old route entries without cache key scans.
- Files touched: `mysite/customers/models.py`, `mysite/mysite/tenant_middleware.py`, `mysite/customers/tests.py`.
- Evidence: Pending focused cached-resolution test.
- Remaining risk: The legacy host resolver and django-tenants middleware remain active; consolidation requires an integration-tested routing decision and is deliberately not bundled into this cache change.

## P1-4 — Tenant-key generation race (2026-09-19)

- Finding: Tenant-key generation loaded every existing key and could still fail under a concurrent unique-key collision.
- Change: Replaced the full-table key read with fixed-length cryptographic generation. Tenant creation now retries bounded database unique-constraint collisions inside a savepoint, preserving the caller's signup transaction.
- Files touched: `mysite/customers/models.py`, `mysite/customers/tests.py`.
- Evidence: Pending focused collision-retry test.
- Remaining risk: Concurrent identical program names also use the bounded retry path; a sustained collision beyond five attempts is surfaced rather than silently misrouting a tenant.

## P1-1 — Unbounded collection responses (2026-09-19)

- Finding: List APIs accepted up to 1,000 rows and the external-table list endpoint scanned records for every returned table.
- Change: Capped all shared list pagination at 100. Updated user/group/table clients to follow paginated responses. External-table metadata no longer embeds records; clients fetch records through the dedicated paginated records endpoint.
- Files touched: `mysite/core/views.py`, `templates/system_index.html`, `templates/groups.html`, `templates/external_tables.html`.
- Evidence: `core.tests.PaginationTests.test_page_size_is_capped_at_one_hundred` passed. `compileall` and `git diff --check` also passed.
- Remaining risk: The affected screens still assemble all pages in browser memory for their existing all-record interfaces; a follow-up UI redesign should add visible-page rendering and explicit load-more controls.

## P2-1 — Internal exception text in API responses (2026-09-19)

- Finding: Core API exception handlers returned `str(e)` to clients, exposing database, schema, and provider details.
- Change: Replaced unexpected-exception response bodies with one stable generic 500 response. Existing `logger.exception()` calls retain full stack traces in server logs; expected validation and not-found messages are unchanged.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`.
- Evidence: `core.tests.ApiErrorResponseTests.test_unexpected_api_error_does_not_include_exception_details` passed. `compileall` and `git diff --check` also passed.
- Remaining risk: Founder HTML form messages and service APIs need a separate error-contract review.

## P2-2 — Session-local rate limiting (2026-09-19)

- Finding: Login and public API abuse limits were stored in browser sessions, allowing cookie resets and adding session writes.
- Change: Replaced both app-local limit helpers with a shared cache-backed fixed-window limiter keyed by scope, client IP, and normalized account identifier where supplied. Login now passes its identifier explicitly; no limiter state is written to the session.
- Files touched: `mysite/mysite/rate_limit.py`, `mysite/core/views.py`, `mysite/service/views.py`, `mysite/core/tests.py`.
- Evidence: `core.tests.SharedRateLimitTests.test_limit_is_not_stored_in_the_session` passed. `compileall` and `git diff --check` also passed.
- Remaining risk: Correct client IP requires Render/proxy forwarding configuration; production Redis remains required by settings.

## Correctness — Concurrent external-table signups (2026-09-19)

- Finding: External-table signup checked JSON data for an existing application and then inserted a row, so two simultaneous requests could both pass the check and create duplicates.
- Change: Added a dedicated `registration_number` column, synchronized from record JSON on every model save, and enforced a conditional PostgreSQL unique constraint on `(table, registration_number)` when a registration number is present. The signup endpoint now converts a race-triggered constraint error into the established duplicate-application response. Owner record create/edit endpoints return a stable validation error on the same constraint. New migration `core.0005` backfills only the first unambiguous legacy value per table; it leaves existing duplicate legacy rows intact and does not delete or rewrite their JSON data.
- Files touched: `mysite/core/models.py`, `mysite/core/migrations/0005_external_table_record_registration_number.py`, `mysite/core/views.py`, `mysite/core/tests.py`.
- Evidence: `compileall`, `manage.py check`, `manage.py check --deploy`, and `makemigrations --check --dry-run` passed (the deploy check reports the expected development-environment security warnings). The focused registration suite applies `core.0005` to a fresh PostgreSQL test database and verifies duplicate rejection, unconstrained non-signup records, and a bounded signup endpoint query count.
- Remaining risk: The full suite ran 43 tests but remains pre-existing non-green: 11 errors require Cloudinary `cloud_name` test configuration, and two service tests have stale response/status expectations. These failures are unrelated to this migration and were not changed here.

## Production incident — Founder dashboard 502 (2026-09-19)

- Finding: A successful founder login redirected to a dashboard request that could never complete when at least one tenant existed. The dashboard iterated over `tenants` while appending each current tenant back into that same list, creating an unbounded loop until the Gunicorn worker timed out or was terminated.
- Change: Removed the erroneous append. Added a dashboard rendering regression test with an authenticated founder, owner, tenant, and dashboard metric.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`.
- Evidence: `core.tests.FounderDashboardQueryTests` passed: the rendering test completes with a tenant and the existing bounded-query test remains green.
- Remaining risk: Render must deploy this commit before the public 502 is resolved. The app currently uses one Free-tier Gunicorn worker, so any other slow request can still block concurrent requests; production sizing and worker configuration need a separate deployment task.

## Founder dashboard hero layout (2026-09-19)

- Finding: The positioned hero and its absolutely positioned decorative pseudo-element produced an unwanted visual result.
- Change: Removed `position: relative` from `.fc-hero` and disabled the dependent decorative pseudo-element. The hero retains its width constraints, padding, and requested `overflow: auto` behavior.
- Files touched: `templates/admin_only/founder_SAAS_system_control.html`.
- Evidence: The CSS no longer establishes `.fc-hero` as a positioning context or renders its out-of-flow decorative circle.
- Remaining risk: Visual verification after Render deploy is still required across desktop and mobile widths.

## Free-tier tenant provisioning fallback (2026-09-19)

- Finding: New owner registration safely queued a tenant provisioning job, but the Render Free web service runs Gunicorn only. No worker claimed the job, leaving the tenant `pending` and its owner unable to access its path-routed workspace.
- Change: Added `provision_tenants --drain`, which processes all currently due jobs and exits. Render's existing `bootstrap_render` deploy command now invokes this mode instead of directly creating schemas without updating the provisioning lifecycle. A manual Render deploy therefore provisions queued owners and transitions successful tenants to `ready`.
- Files touched: `mysite/customers/management/commands/provision_tenants.py`, `mysite/customers/management/commands/bootstrap_render.py`, `mysite/customers/tests.py`.
- Evidence: Pending focused test run.
- Remaining risk: This is a Free-tier fallback, not real-time provisioning. A newly registered owner remains pending until the next manual deploy. Paid production should run a dedicated `python manage.py provision_tenants` worker.

## Owner and tenant isolation validation (2026-09-19)

- Finding: The final owner, tenant, and member isolation checks were blocked by an overlong test tenant key and a fixture that retained the pending state/session from registration. One provisioning test also asserted the old behavior that rejected pending tenant paths before public page handling.
- Change: Corrected the isolation fixture to use a valid 20-character key, normalize its tenant to ready, and restore the authenticated owner session. Updated the pending-path test to verify public path resolution while owner-only APIs remain protected.
- Files touched: `mysite/core/tests.py`, `mysite/customers/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: `mysite.core.tests.TenantSystemIsolationTests` passed all 8 tests. The focused owner registration/login and provisioning run passed the service suite and reached only the stale pending-path assertion before this test correction; rerun is required after the correction.
- Remaining risk: Full project verification commands remain to be run before deployment.

## Test cache isolation (2026-09-19)

- Finding: Registration tests shared the default cache-backed rate-limit keys, so test order could consume the registration limit before the rollback assertion ran.
- Change: Added test-only settings that force the default cache to `LocMemCache`, plus a reusable per-test cache cleanup mixin for registration, login, external signup, tenant registration, and owner-admin login tests. Production limiter behavior and limits were unchanged.
- Files touched: `manage.py`, `mysite/test_settings.py`, `mysite/tests/helpers.py`, `mysite/core/tests.py`, `mysite/service/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: 49 tests passed in normal, reverse, and two shuffled orders. The previously failing rollback test passes alone and the service module passes all 17 tests. `manage.py check` reports no issues and `makemigrations --check --dry-run` reports no changes.
- Remaining risk: Existing non-failing warnings remain for the missing staticfiles directory, unordered external-table pagination, and naive property datetime input.

## Render free-tier health and worker contract (2026-09-19)

- Finding: Render free-tier deploys need a lightweight, always-available health probe and a dedicated worker for queued tenant provisioning. The app was already serving `healthz/` and `readyz/`, but the repository still lacked the documented contract and explicit coverage for the provisioning tick endpoint.
- Change: Added focused Django coverage for the health and provisioning probes, documented the Render-free deployment model, and kept the in-process wake-up + 120s polling fallback plus the optional `internal/provision-tick/` tokenized safety net.
- Files touched: `mysite/core/tests.py`, `mysite/health.py`, `mysite/customers/provisioning.py`, `mysite/customers/models.py`, `docs/DEPLOY_RENDER_FREE.md`, `docs/REMEDIATION_LOG.md`.
- Evidence: `healthz/` performs zero database queries and sets no session cookie; `readyz/` validates the database and cache before returning `503` when either check fails; `internal/provision-tick/` requires a matching token when enabled and accepts a valid token with HTTP 202.
- Remaining risk: Render free-tier resources are intentionally limited, so Postgres sleep, cold starts, and background worker restrictions must still be monitored in production. The app should remain paired with a dedicated worker service and a UptimeRobot healthcheck for real deployment availability.

## Release gate — tenant lifecycle routing and local verification (2026-09-20)

- Finding: Path-based tenant routing resolved active tenants in `pending`, `provisioning`, and `failed` states, then activated their schemas. This could expose an unfinished workspace or cause a schema-selection failure. The release gate also had stale HTTP/CSRF test setup that did not exercise the enabled HTTPS protections.
- Change: Path routes now return a generic public setup page (`202`) for pending/in-progress tenants and a generic public error page (`503`) for failed tenants before schema activation. Ready tenants retain normal schema routing. Test clients use HTTPS, CSRF tests send a same-origin referrer, and cache-sensitive tests use the test-only LocMemCache isolation mixin.
- Files touched: `mysite/mysite/tenant_middleware.py`, `mysite/customers/tests.py`, `mysite/tests/helpers.py`, `mysite/service/tests.py`, `mysite/core/tests.py`, `docs/RELEASE_READINESS.md`, `docs/PROJECT_STATUS.md`, `docs/REMEDIATION_LOG.md`.
- Evidence: Local PostgreSQL test database only (`DATABASE_HOST=(local socket)`, `DATABASE_NAME=uni_cot_dev`). The focused lifecycle/operational suite passed 27 tests; `PathTenantProvisioningTests.test_existing_tenants_are_marked_ready_by_provisioning_migration` passed. Full suite passed 59 tests in normal, reverse, and shuffled orders with seeds `20260920` and `20260921`. Compile, system, deploy, and migration-drift checks exited 0.
- Remaining risk: The deploy check reports the expected `security.W009` for its intentionally short command-scoped placeholder secret. Non-failing warnings remain for a missing local `staticfiles/` directory, unordered external-table pagination, and a naive datetime fixture. Production deployment, Redis availability, and tenant worker operation still require an environment-specific review.

## Company showcase sections (2026-09-20)

- Finding: The public company pages had no shared, maintainable presentation for the supplied product and collaboration content.
- Change: Added two static, scoped sections immediately before each blog section. They share two partials and one 4.9 KB stylesheet whose palette, type scale, card treatment, shadows, spacing, hover behavior, and focus treatment are extracted from the saved `js-hub-2.html` reference. No page-global styles, data queries, browser fetches, polling, or remote images were added.
- Files touched: `static/css/showcase.css`, `templates/partials/showcase_vision.html`, `templates/partials/showcase_collab.html`, `templates/index.html`, `templates/welcome.html`, `mysite/core/tests.py`, `docs/SHOWCASE_REPORT.md`, `docs/REMEDIATION_LOG.md`.
- Evidence: Focused `CompanyShowcaseTemplateTests` passed for both templates, asserting both sections precede the blog, each required external link has `target="_blank"` plus `noopener noreferrer`, and template rendering performs zero database queries. The full verification results are recorded in the showcase report.
- Remaining risk: The supplied raw-IP HOTBANDO HTTPS endpoint timed out during a read-only reachability check and may have certificate issues. Visual screenshots could not be taken because Playwright is unavailable locally; manual desktop and phone-width review remains required.

## Correctness — member, group, external-table, and property screen integration (2026-09-20)

- Finding: User management represented a member's group in both `User.group_name` and `UserGroupMember`. Several write paths updated only one representation, while the system-index member action sent both writes concurrently. This could leave group counts and screens inconsistent or show a duplicate-membership error. External-table signup re-rendered an old in-memory table, and a public property claim PUT could include owner-managed property fields.
- Change: Centralized group assignment/removal in scoped helpers that synchronize membership rows, the legacy display field, group counts, and former leaders. User create/update/delete, direct membership create/update/delete, and member moves use those helpers. The system-index action now makes one authoritative user-group request rather than two racing requests. Successful external-table signup reloads API data before rendering. Public property claims accept and persist only claim evidence; the client sends only those fields.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`, `templates/system_index.html`, `templates/external_tables.html`, `templates/properties.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: `TenantSystemIsolationTests` passed all 10 tests, including creation, move, update, and removal of a member group relationship plus a public claim overwrite attempt. Full local-only verification passed 63 tests. `compileall`, system check, deploy check, and migration-drift check all exited 0 with `DATABASE_HOST=(local socket)` and `DATABASE_NAME=uni_cot_dev`.
- Remaining risk: The three large client templates still need manual owner/member browser testing at the tenant URL. Non-failing existing warnings remain for the missing local `staticfiles/` directory, unordered external-table pagination, and a naive property-date fixture.

## Realtime updates — Phase 0 design (2026-09-20)

- Finding: Existing pages retain browser-local API results, so another user's committed change is not visible until a reload or periodic poll. The project has ETag cache versions and path tenant routing but no WebSocket routing, channel layer, or socket authorization.
- Change: Documented the constrained Channels/Redis design, minimal no-PII event contract, path-derived tenant resolution, custom-session authorization, connection limits, catch-up behavior, and phased rollout in `docs/REALTIME_DESIGN.md`. The document also records that this checkout has no `gunicorn.conf.py`, so the provisioning hook must be added and verified in Phase 1 rather than assumed.
- Files touched: `docs/REALTIME_DESIGN.md`, `docs/REMEDIATION_LOG.md`.
- Evidence: Design inspection found the existing ETag version source in `core.views._cache_version_key`/`_invalidate_api_cache`, exact path routing and ready-state checks in `mysite.tenant_middleware.TenantMiddleware`, and custom `service_user` session fields in service login flows.
- Remaining risk: No socket server, dependency, or benchmark harness exists yet. Socket memory and ASGI latency measurements are NOT RUN; Phase 1 must provide infrastructure and isolation tests before client or business events are added.

## Realtime updates — Phase 1 infrastructure (2026-09-20)

- Finding: The project had no ASGI WebSocket routing or channel layer. Its in-process tenant provisioner started from `AppConfig.ready()`, which could run during inappropriate command paths, and no Gunicorn fork hook existed.
- Change: Added a Channels ASGI router, origin/session stack, exact ready-tenant resolver, custom-service-session authorization, resource-scoped channel groups, heartbeat/idle handling, access rechecks, rate and socket caps, in-memory test layer, Redis production layer, layer readiness probe, and no-PII post-commit publishing primitive. Added `gunicorn.conf.py`; its opt-in post-fork runner takes a PostgreSQL advisory lock and drains due provisioning jobs before polling. Removed the `AppConfig.ready()` runner. No client scripts or business event publishers were added. Channels disallows colon group names, so physical names use the documented equivalent `t.<tenant_key>.<resource>`.
- Files touched: `requirements.txt`, `gunicorn.conf.py`, ASGI/realtime/settings/provisioning/health modules, realtime tests, `docs/REALTIME_DESIGN.md`, `docs/DEPLOY_RENDER_FREE.md`, `docs/REALTIME_REPORT.md`, and this log.
- Evidence: local ASGI Gunicorn/Uvicorn-worker startup passed. The focused realtime suite passed 12 tests. Full local-only suite passed 75 tests in normal, reverse, and shuffled orders (`20260922`, `20260923`); compile, checks, and migration-drift check passed. The deployment check's only warning is expected `security.W009` for a short placeholder secret.
- Remaining risk: 200 authenticated idle-socket RSS and controlled WSGI-vs-ASGI latency are NOT RUN, so the documented deployed command remains WSGI. Redis limits/restarts, at-most-once delivery, and single-worker provisioning contention remain deployment risks. Phase 2 client catch-up and fallback behavior is required before any deployment decision.

## Correctness — public group member display (2026-09-20)

- Finding: `groups.html` loaded group memberships from the public `groups/?include_members=1` API, but resolved each member name through the owner-only `users/` API. A public/member session therefore received group IDs without usable names and displayed `User <id>` placeholders.
- Change: The group API now adds only `display_name` to each already-assigned member summary, using one bulk scoped query. It does not expose email, phone, registration number, or directory fields. The groups page uses that safe summary when the owner-only directory is unavailable; owner sessions retain the full directory view. New members are still unassigned until an owner explicitly selects a group.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`, `templates/groups.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: The focused tenant suite passed 11 tests. The new regression test asserts the public group member response has exactly `id`, `user_id`, `is_leader`, `joined_at`, and `display_name`, and executes a bounded 10 queries including django-tenants schema switches, pagination, memberships, and one bulk name lookup.
- Remaining risk: This deliberately displays group member names to visitors of the tenant's public groups page, matching the page's existing intended UI. If names must be private, the product should make the groups page owner/member-authenticated instead.

## Correctness — owner directory access and member polling (2026-09-20)

- Finding: The groups page treated a rejected owner-only `users/` directory request as an empty database. A tenant-path `POST /api/users/` can also be a public member registration, so a successful POST did not establish that the browser held an owner session. Repeated polling amplified the misleading message.
- Change: Added an end-to-end ready-tenant owner regression test: owner-admin login, user creation, and both paginated and unpaginated directory requests return success. The API retains its owner-only GET guard; member/anonymous requests remain forbidden. Groups and system user polling now run at least 30 seconds apart, avoid duplicate resource timers, pause while hidden, back off after temporary errors, and stop with an accurate message on 401/403. A 429 respects `Retry-After` before retrying. Rate-limit client IP now accepts `X-Forwarded-For` only from a configured proxy peer, and JSON rate-limit responses carry `Retry-After`.
- Files touched: `mysite/mysite/rate_limit.py`, `mysite/mysite/settings.py`, `mysite/core/views.py`, `mysite/service/views.py`, `mysite/core/tests.py`, `mysite/service/tests.py`, `templates/groups.html`, `templates/system_index.html`, `docs/DEPLOY_RENDER_FREE.md`, `docs/REMEDIATION_LOG.md`.
- Evidence: Focused local PostgreSQL suite passed 18 tests, including the owner-login/create/list regression, anonymous/member/other-owner guard regressions, trusted/untrusted forwarded-IP checks, and owner-admin rate-limit `429` with `Retry-After: 60`. The complete 81-test suite then passed in normal and reverse order and in shuffled orders with seeds `20260924` and `20260925`; compile, system, deployment-settings, and migration-drift checks completed successfully. The deploy check emits only the expected warning for its command-scoped placeholder secret.
- Remaining risk: The owner’s browser must complete the tenant owner-admin login before accessing the protected directory. Render must set `DJANGO_TRUSTED_PROXY_IPS=127.0.0.1` for its local proxy hop; deployments with a different proxy topology need the actual proxy peer IPs configured rather than trusting client networks.

## Correctness — public system startup and missing slider fallback (2026-09-20)

- Finding: `system_index.html` rendered a stale `static/time_table.jpg` fallback that does not exist in the static tree, causing a 404 before API slider images loaded. It also requested the owner-only user directory during every system-page initialization. Public/member requests correctly received 403, but the client reported that expected access denial as a page-wide loading failure.
- Change: Removed the missing local image fallback and stale legacy image array; the slider starts empty and is populated only from its API records. System startup now loads the user directory only when the server-rendered owner-admin session is authenticated. Public cards, images, groups, registration settings, and navigation continue loading for public/member visitors. Updated stale browser text that referred to MySQL.
- Files touched: `templates/system_index.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Template regression coverage asserts no `time_table.jpg` fallback request and verifies the directory startup call is behind the owner-authentication guard. Local `compileall`, system/deployment checks, migration-drift check, and full Django suite passed in normal, reverse, and shuffled orders (`20260926`, `20260927`) using the local `uni_cot_dev` database only.
- Remaining risk: A browser that already has the old deployed HTML will continue requesting the deleted fallback until Render deploys this commit and the user hard-refreshes. The owner directory remains intentionally unavailable to members and public visitors.

## Correctness — system-to-groups tenant data synchronization (2026-09-20)

- Finding: `groups.html` tried to load the owner-only user directory even for public/member sessions. The resulting deliberate `403` looked like missing data. The page did not explain that groups are public summaries while the all-member directory requires the matching tenant owner's session.
- Change: The groups page now receives an explicit server-derived `owner_directory_access` flag. It requests the full directory only for the authenticated owner of the resolved ready tenant; otherwise it loads safe group/member summaries and displays a persistent route back to the tenant system owner sign-in. The tenant path and API prefix remain unchanged. Members are not automatically assigned to a group—owners must choose a group explicitly.
- Files touched: `mysite/core/views.py`, `templates/groups.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Focused local PostgreSQL tenant suite passed 14 tests. The new end-to-end test creates a group and assigned user through the tenant system APIs, then proves the owner groups page has directory access and the groups endpoint returns that member's display name. Public, member, and other-tenant-owner directory requests remain forbidden. Compile, system/deployment checks, migration-drift check, and the full local suite passed in normal, reverse, and shuffled orders (`20260928`, `20260929`) against local `uni_cot_dev` only.
- Remaining risk: Render must deploy this branch. Owners should open Groups through the tenant system link (`/t/<slug>/<id>/<key>/groups/`); manually opening `/groups/` uses the public schema and cannot show tenant records.

## Correctness — explicit groups member load states (2026-09-20)

- Finding: A failed private users request was rendered as an empty member directory.
- Change: Added loading, successful-empty, data, and error states; 401/403, 429, and network/server failures now show distinct guidance without clearing prior member data.
- Files touched: `templates/groups.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Template state branches are source-checked; runtime browser verification remains pending.
- Remaining risk: The owner must still authenticate on the matching tenant path for private directory data.

## Correctness — same-browser tenant synchronization (2026-09-20)

- Finding: Separate owner tabs retained stale users/groups data until a refresh.
- Change: Added a small BroadcastChannel/localStorage tenant resource notifier. Successful owner users/groups mutations publish only `{resource, ts}`; the receiving page refetches its ETagged resource when visible and defers while editing.
- Files touched: `static/js/tenant-sync.js`, `templates/system_index.html`, `templates/groups.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Static notifier is 1.3 KB; source-level mutation hooks and subscriptions are present. Browser two-tab verification is NOT RUN.
- Remaining risk: Other devices still depend on the existing 30-second polling path until the later WebSocket phase.
- Follow-up: The publisher and user-directory refresh also recognize an owner who authenticates through the in-page owner-admin modal after initial render.

## Correctness — visible-page ETag polling contract (2026-09-20)

- Finding: The system groups resource used a repeating interval and did not perform an immediate ETag check when a hidden tab became visible.
- Change: Groups polling now uses one recursive timeout with a 30-second floor, exponential error backoff, hidden-tab pause, and visible-tab checks. Users/groups refreshes are triggered immediately on visibility return.
- Files touched: `templates/system_index.html`, `templates/groups.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Source inspection shows no `setInterval` in the users/groups resource schedulers; browser timing verification is NOT RUN.
- Remaining risk: Existing unrelated clock/slider/card animation timers remain intervals; the tenant resource schedulers are the ones converted.

## Verification — owner groups synchronization (2026-09-20)

- Finding: The state, public-load guard, tab notifier, and resource polling needed regression coverage.
- Change: Added template/static assertions covering explicit states, owner-only startup, notifier size, and tab subscriptions.
- Files touched: `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Local PostgreSQL suite passed 84 tests in normal, reverse, and shuffled orders (seeds `9369198075` and `24680`). Compile, `check`, `check --deploy`, and migration-drift checks passed. Browser two-tab verification is NOT RUN because no browser tool is available.
- Remaining risk: A member registering from another device is visible through ETag polling within about 30 seconds; WebSocket phases remain separate.

## Correctness — public system owner-directory guard (2026-09-20)

- Finding: Public registration completion could call the private users loader because the user table exists in the shared system template.
- Change: `loadUserData` and post-registration refresh now return without requesting `/api/users/` unless the server-provided owner-admin flag is true.
- Files touched: `templates/system_index.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Existing initialization guard plus the new function guard prevent public/member 403 calls; browser verification remains pending.
- Remaining risk: Owner-admin state is evaluated when the page is rendered; an owner must complete the in-page admin login before private management actions.

## Correctness — public grouped-member visibility (2026-09-20)

- Finding: The public groups page depended on the private owner users endpoint, so visitors saw a 403 and an owner sign-in notice instead of members already assigned to groups. Missing summary fields also rendered as `undefined`.
- Change: Created `fix/groups-public-member-visibility` from `fix/groups-member-display` and merged `fix/groups-owner-data-sync`. The public `include_members=1` group response now includes tenant-scoped name, registration number, phone, group, case, and status for assigned members only. The groups page builds its public member table from those summaries, removes the owner-directory notice, and uses fallbacks for missing values.
- Files touched: `mysite/core/views.py`, `templates/groups.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Local PostgreSQL tests passed 84 tests in normal, reverse, and shuffled orders. Focused public groups tests passed. `check` and `makemigrations --check --dry-run` passed; `check --deploy` passed with the expected placeholder-secret warning. Browser verification and production deployment were not run.
- Remaining risk: This intentionally makes contact and case fields public to members assigned to a group. Unassigned registrations remain private. Review the tenant’s privacy policy before deployment.

## UI — compact public member table (2026-09-20)

- Finding: The public members table used wide cell padding and truncated full names with ellipses.
- Change: Reduced table cell spacing and minimum width; the full-name column now wraps instead of truncating.
- Files touched: `templates/groups.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: CSS source check completed; browser viewport verification remains NOT RUN.
- Remaining risk: Instant cross-device card/image updates are not provided by polling alone. They require publishing tenant-scoped change events and subscribing public pages through the existing realtime infrastructure, with ETag GET fallback.

## Realtime — public card and image invalidation hooks (2026-09-20)

- Finding: Image/card writes invalidated HTTP caches but did not notify open tenant pages.
- Change: Added tenant-scoped realtime resources for slider images and countdown cards. Successful owner writes schedule post-commit notifications; same-browser tenant tabs consume the event and refetch only the changed public resource. Events contain no record data.
- Files touched: `mysite/realtime.py`, `mysite/core/views.py`, `templates/system_index.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Realtime-focused tests (15) and Django checks passed locally. Browser and cross-device WebSocket verification are NOT RUN.
- Remaining risk: The current realtime consumer still requires an authenticated service session. Cross-device anonymous visitors continue using ETag polling until a separately reviewed public-notification WebSocket policy is approved.

## Correctness — public member signup synchronization (2026-09-20)

- Finding: The groups page only consumed grouped summaries, so newly registered unassigned members did not appear in its members table; the owner add-user form also merged hard-coded fields instead of using the saved framework.
- Change: Added tenant-scoped `GET /api/public-members/` with ETag caching, wired groups-page polling and same-browser tenant events to it, published `members` after successful signup/owner writes, and made the owner add-user form use the configured framework with case-field mapping.
- Files touched: `mysite/core/views.py`, `mysite/core/urls.py`, `templates/groups.html`, `templates/system_index.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Full local suite passed 85 tests; focused public-member and template tests passed; compile, check, and migration checks passed. Cross-device WebSocket timing is NOT RUN because anonymous public sockets are not enabled by the current security policy.
- Remaining risk: A different device sees a new member through the existing ETag polling interval (at least 30 seconds), not instantaneously. Same-browser tabs receive the `members` event immediately.

## UI — showcase card scroll reveal (2026-09-20)

- Finding: The Our vision and Company & collaborations cards were static while scrolling.
- Change: Added a scoped IntersectionObserver reveal animation to both shared showcase partials through `static/js/showcase.js`; reduced-motion users retain an immediate visible layout.
- Files touched: `static/css/showcase.css`, `static/js/showcase.js`, `templates/index.html`, `templates/welcome.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Static source and template checks completed; browser visual verification is NOT RUN.

## Documentation — public realtime scope clarification (2026-09-21)

- Finding: The realtime diagnosis needed to distinguish the four connected tenant templates from the public showcase pages.
- Change: Updated `docs/PUBLIC_REALTIME_DIAGNOSIS.md` with a per-template matrix for `system_index.html`, `groups.html`, `external_tables.html`, and `properties.html`, including their current polling/same-browser paths and cross-device limitations.
- Files touched: `docs/PUBLIC_REALTIME_DIAGNOSIS.md`, `docs/REMEDIATION_LOG.md`.
- Evidence: Source line references verified with `rg`; no application or production behavior changed.
- Remaining risk: Cross-device public updates remain unavailable until a reviewed public notification policy or accepted polling implementation is added.

## Realtime — shared tenant live polling Phase A (2026-09-21)

- Finding: The four tenant pages used separate timers and could remain stale on another device; some resource timers skipped inactive sections or used intervals.
- Change: Added `TenantLive`, a shared ETag-aware single-flight recursive poller with visibility pause/resume, jitter, backoff, `Retry-After`, same-browser event integration, and edit-safe updates. Adopted it independently in the system, groups, external-tables, and properties templates. No anonymous WebSocket or authentication change was made.
- Files touched: `static/js/tenant-live.js`, `static/js/tenant-live.test.js`, `templates/system_index.html`, `templates/groups.html`, `templates/external_tables.html`, `templates/properties.html`, `mysite/core/tests.py`, `docs/LIVE_UPDATES_REPORT.md`, `docs/REMEDIATION_LOG.md`.
- Evidence: Baseline suite contained 85 tests; the final suite contains 87 tests. Final normal, reverse, and shuffle seeds `20260930`/`20260931` all passed. Node timer tests passed. Browser cross-device verification is NOT RUN.
- Remaining risk: Visible pages may lag up to about 30 seconds; anonymous WebSocket Phase B remains deferred. WSGI remains the deployed command.

## Render Free tenant provisioning recovery (2026-10-09)

- Finding: The durable queue is only kicked by an in-process `transaction.on_commit()` callback. A sleeping/restarted Free web instance can leave due jobs queued, and a tenant whose schema is missing remains blocked by the path middleware.
- Change: Added a bounded `process_provisioning_jobs` command that recovers ten-minute stale locks, claims due rows with `select_for_update(skip_locked=True)`, persists capped exponential retries, and reuses `run_job`. It now verifies the schema namespace and tenant migration history before setting `ready`. Due workspace requests launch one throttled subprocess per tenant and return a 202 page with `Retry-After` and a five-second refresh; terminal failures are logged without refresh. Render Free startup applies shared migrations and starts the bounded drain in the background. Management DDL commands select `PROVISIONING_DATABASE_URL` when configured and refuse port 6543 otherwise.
- Files touched: `manage.py`, `render.yaml`, `README.md`, `docs/DEPLOY_RENDER_FREE.md`, `mysite/customers/models.py`, `mysite/customers/provisioning.py`, `mysite/customers/management/commands/provision_tenants.py`, `mysite/customers/management/commands/process_provisioning_jobs.py`, `mysite/mysite/tenant_middleware.py`, `mysite/customers/tests.py`.
- Evidence: `compileall`, Django `check`, `makemigrations --check --dry-run`, and `git diff --check` pass. `check --deploy` reports the repository's existing middleware/host/temporary-test-key security warnings. Focused database tests are added but could not execute because this environment has no local PostgreSQL server; only a dummy localhost test URL was used.
- Remaining risk: The real Supabase URL/port and current `bci` database state cannot be verified from this environment. Set `PROVISIONING_DATABASE_URL` if runtime `DATABASE_URL` uses port 6543, and verify the tenant registry/schema after deploy.

## Render Free tenant provisioning pinger (2026-10-09)

- Finding: Render Free has no durable worker or cron service, so provisioning can remain idle after the web process sleeps; request kicks alone do not cover periods without tenant traffic.
- Change: Added a public-schema operational pinger endpoint protected by constant-time token comparison. It starts the existing one-shot management command in a daemon thread, caps each pass at three jobs, and uses a per-process launch lock while database job claims remain the cross-worker lock. Tenant requests exclude `/internal/` paths, retain the 30-second throttle, and recover stale running locks after ten minutes.
- Files touched: `mysite/customers/provisioning.py`, `mysite/operational_middleware.py`, `mysite/mysite/urls.py`, `mysite/urls.py`, `mysite/mysite/tenant_middleware.py`, `mysite/mysite/settings.py`, `mysite/customers/tests.py`, `render.yaml`, `README.md`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added tests for token auth, process-level launch lock, request throttling/Retry-After, and stale-lock recovery. Test suite and Django checks are run for this change and results will be recorded after verification.
- Remaining risk: The external pinger must be configured with the secret held in Render; this value is not stored in the repository.

## Signup and login provisioning recovery (2026-10-10)

- Finding: The signup `on_commit` callback only set a wake event; when the optional in-process runner was not already running, that did not start provisioning. Public owner login also displayed the pending message without kicking the due job, and missing queue rows could remain pending indefinitely.
- Change: The commit callback now wakes the optional runner and starts the existing throttled tenant-scoped provisioning process, with launch errors logged and swallowed. Login, owner dashboard, and tenant middleware share a best-effort helper that creates a missing queued job and schedules due or ten-minute-stale work. Added the explicit `--retry-failed` command flag to reset terminal failures for a bounded retry pass.
- Files touched: `mysite/customers/models.py`, `mysite/customers/provisioning.py`, `mysite/mysite/tenant_middleware.py`, `mysite/service/views.py`, `mysite/customers/management/commands/provision_tenants.py`, `mysite/customers/management/commands/process_provisioning_jobs.py`, `mysite/customers/tests.py`, `mysite/service/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added coverage for login throttling, missing-job recreation, safe signup/login launch failures, and explicit failed-job reset. `python3 -m compileall -q .` and `git diff --check` passed. Django check, migration-drift check, and tests could not run because Django is not installed in the environment (`ModuleNotFoundError`).
- Remaining risk: Request and commit-triggered background subprocesses remain subject to Render Free process sleep/restart; the existing external pinger can provide another trigger when configured.

## Founder tenant dashboard usability (2026-10-10)

- Finding: Tenant environments were shown as tall cards, which made a growing owner list difficult to scan; founders had no direct owner password reset action from the tenant list.
- Change: Replaced the tenant cards with a searchable/filterable compact table. Added per-tenant Environment and Actions dialogs, including a founder-only password reset POST that validates the confirmation and stores a Django password hash. Added spacing around the gallery title so it does not collide with the fullscreen control.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`, `templates/admin_only/founder_SAAS_system_control.html`, `templates/system_index.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Python compileall, `git diff --check`, Django `check`, template compilation, and migration drift check pass. `check --deploy` completes with six deployment security warnings under the local DEBUG/dummy-key environment. The focused PostgreSQL tests are added, including a four-query reset endpoint assertion, but could not run because no PostgreSQL server is available at localhost.
- Remaining risk: Browser visual behavior and database-backed endpoint tests require a running PostgreSQL test database and browser environment.

## Compact founder subscription table (2026-10-10)

- Finding: The subscription ledger already used a table, but seven columns and inline edit/delete forms made it wide and tall, especially on small screens.
- Change: Reduced each record to owner, tenant/plan, status, and action columns. Status opens a per-record details card; Manage opens a dialog with the existing update and delete actions. The existing mobile table rules render each compact row responsively.
- Files touched: `templates/admin_only/founder_SAAS_system_control.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Pending verification for this follow-up.
- Remaining risk: Responsive appearance has not been checked in a live browser.

## Tenant timetable source, owner publishing, and PDF output (2026-11-23)

- Finding: Real tenant timetable views fell back to demo schedules when the founder workbook was missing, and there was no tenant owner review/publish gate. Tenant schedule previews also opened directly in setup mode, so the owner dashboard was bypassed. Timetables had no print-ready output.
- Change: Real tenants now show provider-not-yet-available or owner-review notices instead of demo data. The founder workbook is loaded into the owner-only setup view, tenant edits are version-checked and saved per schema, and members receive the timetable only after the owner publishes it. The tenant schedule preview sends owners to their owner dashboard; its review link opens the authenticated owner workflow. Members do not receive the source workbook URL. Added browser print/PDF output with an office-style landscape layout that excludes temporary/yellow, HAKIPO, and conflicting schedules while retaining green and purple schedules. The public demo path remains unchanged.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`, `mysite/service/views.py`, `mysite/service/tests.py`, `templates/timetable.html`, `templates/owner_dashboard.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added endpoint tests with query-count assertions for timetable reads/saves and owner-dashboard status, plus visibility/publishing and workbook-URL privacy assertions. `compileall`, `manage.py check`, `manage.py check --deploy`, `makemigrations --check --dry-run`, and `git diff --check` completed; deploy check reported five existing DEBUG/SSL security warnings, and migration drift reported no changes with a database-history connectivity warning. `manage.py test` discovered 118 tests but could not create its test database because PostgreSQL at `/var/run/postgresql/.s.PGSQL.5432` is not accessible in this environment.
- Remaining risk: Database-backed tests and live browser/print verification remain unrun. PDF output uses the browser print dialog’s “Save as PDF” option; no separate PDF-generation dependency was added. Existing deployment security warnings from local DEBUG/SSL settings remain.

## Live tenant timetable status and next-period badges (2026-11-23)

- Finding: Owner timetable changes were stored for the tenant, but open member pages had no refresh path, so they could continue showing an earlier KIPO/HAKIPO or venue state. Cohort navigation also did not show the next period’s status or room.
- Change: Added revision/source-version ETags to timetable reads and a five-second visible-page live poll for read-only tenant timetable views. Owner saves are serialized to prevent overlapping writes from restoring an older state. Cohort buttons now show today’s active/next period: green for scheduled/present with venue, yellow for changed/temporary venue with venue, red for HAKIPO without venue, and no badge when that cohort has no remaining period today. Badges recalculate each minute and update immediately after a live state refresh.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`, `templates/timetable.html`, `static/js/tenant-live.js`, `static/js/tenant-live.test.js`, `docs/REMEDIATION_LOG.md`.
- Evidence: Node tests pass (3), including the short interval option; the focused timetable template suite passes (5). JavaScript syntax, Python compile, Django `check`, migration drift, and `git diff --check` pass. Deploy check reports the same five DEBUG/SSL warnings. The full Django suite discovers 118 tests but cannot start its PostgreSQL test database because the local PostgreSQL socket is inaccessible. The timetable endpoint tests assert query counts and conditional 304 behavior but remain unexecuted for that reason.
- Remaining risk: Live updates are near-real-time, with a five-second base interval and at most about half a second of polling jitter; verification on multiple real tenant devices is still pending. The poll is ETag-conditional but still checks database revision/source state on each request. Browser timezone determines which period is considered today.

## Venue picker search and availability ordering (2026-11-23)

- Finding: The venue selection step showed every open room in one list, making the owner scan long lists without searching or narrowing by availability.
- Change: Added a compact search icon that opens a venue-name field and a status dropdown for `Free - HAKIPO` and `No kipindi`. Results filter by both controls. Open venues are ordered with HAKIPO venues from the selected cohort first, free HAKIPO venues from other cohorts next, and unused `no kipindi` venues after them. Current-cohort options receive a recommended label; existing open/occupied checks remain in force.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Focused timetable template tests pass (6); Python compile, Django checks, migration drift, and diff checks are reported for this task. Full Django tests require PostgreSQL, which is inaccessible in this environment.
- Remaining risk: The ordering is inferred from existing venue states: a venue marked HAKIPO for the selected cohort is treated as its highest-priority free option. Live browser interaction has not been visually checked.

## Timetable change review fixes (2026-11-23)

- Finding: The review found that tenant state sanitization discarded swap restoration fields and `isActivity`, so saved swaps could not be reliably reverted and temporary activities could reappear as subjects. Founder deletion removed the version row, allowing a later replacement upload to reuse a source version. A retained empty source row also needed to remain unavailable in the owner dashboard. Live refresh could replace an administrator's in-progress edit, and the next-period badge could choose a HAKIPO lesson hidden by an active temporary class.
- Change: Preserve and validate swap/activity fields, retain a versioned empty founder-source row when deleting a workbook, and assign replacement uploads a monotonically newer version (using the current date as a lower bound when there is no retained row). Owner dashboard availability now requires an actual file; published state also requires at least one schedule. Source-version merging retains matched swaps and unexpired temporary additions. Live refresh now runs only in read-only views, and badges ignore HAKIPO entries hidden by temporary classes. Added regression tests for swap fields and source delete/reupload versioning.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`, `mysite/service/views.py`, `templates/timetable.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: Focused timetable tests pass (6), Node poller tests pass (3), rendered timetable inline JavaScript passes `node --check`, Python compile, Django `check`, migration drift, and diff checks pass. `check --deploy` reports five existing DEBUG/SSL warnings. Full test discovery finds 120 tests, but test database creation is blocked by the inaccessible local PostgreSQL socket; database-backed regression tests and their query-count assertions have not executed.
- Remaining risk: Multi-device browser checks and database-backed tests need an available PostgreSQL test database. The new upload version lower bound invalidates older tenant snapshots after a delete/reupload even if the earlier deletion removed the version row; no old upload history is reconstructed.

## Make the timetable PDF action clear (2026-11-23)

- Finding: A print action existed beside the cohort heading, but its `Print / PDF` label did not clearly tell members they could save a PDF.
- Change: Labeled the header action `Download PDF`, added an accessible name and title, and retained the print stylesheet and browser print flow so users can choose Save as PDF.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Template regression assertions verify the visible label and accessible name. Browser print/download behavior still needs a live browser check.
- Remaining risk: The browser opens its print dialog; it does not silently download a PDF file.

## Compact the cohort period status badges (2026-11-23)

- Finding: The cohort badge repeated period time and status beside the cohort name and became too wide.
- Change: Show only the venue name for scheduled/present/alternate periods, and `NOT HELD` for cancelled periods. Keep full time, status, and venue in the accessible label and hover title. Reduce badge font, padding, and maximum width with ellipsis for unusually long venue names.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Template regression assertions cover the concise visible text, badge width cap, and full accessible description.
- Remaining risk: Long venue names are visually truncated but remain available through the title and screen-reader label.

## Remove repeated cohort label and shrink PDF control (2026-11-23)

- Finding: The current cohort appeared in both the selected-week pill and its cohort-navigation button; the PDF control was larger than the compact admin actions.
- Change: Restored the cohort and week in the selected pill and hide the selected cohort's repeated label in its active navigation button, leaving its venue/status badge visible. Other cohort buttons retain their labels for switching. Buttons retain accessible cohort labels. Reduced the PDF action's height, padding, font size, and gap.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Template regression assertions verify the week-only heading and compact PDF button dimensions.
- Remaining risk: The PDF control invokes the browser print dialog; users must select Save as PDF.
# Simplify public demo examination download panel (2026-11-27)

- Finding: The public demo panel showed a synthetic disclaimer and SAMPLE badge, while Test 02 and UE were absent. The supplied Test 1 workbook contains BAE (65) and Bridge Course BAE (121); it does not contain BAE (54), so it cannot support the requested BAE (54) showcase.
- Change: Kept the panel title and placed Test 01, Test 02, and UE buttons directly below it. Test 01 retains its fixed browser-demo PDF download; Test 02 and UE are disabled until sample workbooks are available. Removed the inline note and badge.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: Added template regression assertions for the three buttons and absence of the badge/note. `compileall`, `manage.py check`, `manage.py check --deploy`, and migration drift check completed; deploy check reports five existing security warnings. The targeted `core.tests` run could not connect to PostgreSQL, and `git diff --check` identified trailing whitespace, which was then cleaned up.
- Remaining risk: The Test 01 demo PDF is still synthetic and does not show actual BAE (54) data. The supplied workbook has no BAE (54) section; Test 02 and UE source workbooks were not provided.

## Use the supplied BAE (65) Test 1 timetable in the public demo (2026-11-27)

- Finding: After confirming BAE (54) was absent from the supplied workbook, the user selected BAE (65) for the demo. The existing preview still contained invented courses, venues, and dates.
- Change: Replaced the synthetic preview contents with the fixed BAE (65) section from the supplied Test 1 workbook, preserving its source dates, time grid, five course entries, and venues. The route continues to render this fixed sample without reading tenant or database data. The PDF filename identifies BAE (65) as a sample.
- Files touched: `mysite/exams/views.py`, `mysite/exams/tests.py`, `mysite/core/tests.py`, `templates/timetable.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: `.venv/bin/python manage.py test exams.tests` passes (26 tests); `manage.py test core.tests.TenantLivePollingTemplateTests` passes (8 tests). Coverage asserts BAE (65) source dates/courses/venues, the zero-query PDF response, and all three panel buttons. `compileall`, `manage.py check`, migration drift check, and `git diff --check` pass. `check --deploy` exits 0 with five existing security warnings. The full 134-test run could not connect to PostgreSQL to create the isolated test database.
- Remaining risk: Test 02 and UE demo files are still unavailable; their buttons remain disabled. The public Test 1 demo now exposes the actual BAE (65) schedule from the supplied 2025/2026 workbook.
- Remaining risk: Test 02 and UE demo files are still unavailable; their buttons remain disabled. The public Test 1 demo now exposes the actual BAE (65) schedule from the supplied 2025/2026 workbook.

## Polish the Test 01 sample PDF heading and public demo popup (2026-11-27)

- Finding: The sample PDF repeated a long spreadsheet title with underscores. The public system's normal-user popup loaded `/timetable/` without `?demo=1`, while the manager demo loaded `/timetable/?demo=1`; consequently the popup did not load the same browser-local demonstration state. For tenant URLs, readers remain subject to existing published-state checks.
- Change: Rendered the PDF heading as `NATIONAL INSTITUTE OF TRANSPORT`, followed by a bold `FIRST SEMESTER / TEST I / YEAR 2025/2026` line. The public, non-tenant popup now opens the same `?demo=1` browser-local demo; tenant popup URLs continue to point at their own tenant timetable without demo mode.
- Files touched: `mysite/exams/services.py`, `mysite/exams/views.py`, `mysite/exams/tests.py`, `templates/system_index.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: `manage.py test exams.tests` passes (26 tests), and `manage.py test core.tests.TenantLivePollingTemplateTests` passes (9 tests), including the demo popup URL assertion. `compileall`, `manage.py check`, `makemigrations --check --dry-run`, and `git diff --check` pass. `check --deploy` exits 0 with five existing warnings. The full 135-test suite could not connect to PostgreSQL to create its test database.
- Remaining risk: A tenant reader correctly sees no timetable until its owner publishes a current source version; this change does not bypass that publication gate. Test 02 and UE samples remain unavailable.
- Remaining risk: A tenant reader correctly sees no timetable until its owner publishes a current source version; this change does not bypass that publication gate. Test 02 and UE samples remain unavailable.

## Show full timetable text in the read-only reader (2026-11-27)

- Finding: The reader displayed ellipses because shared lesson styles clamp course titles to one or two lines and force codes, lecturers, and venues into single-line ellipses. The admin layout already expands lesson cards to their full text. Reader rows and iframe viewport were also height-constrained.
- Change: Let read-only rows/cards grow to fit full lesson text, allow codes, titles, lecturers, and venues to wrap, and enable vertical page scrolling plus horizontal grid scrolling on narrow screens. The reader remains non-editable and continues using its existing tenant-scoped published-state API.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: `manage.py test core.tests.TenantLivePollingTemplateTests` passes (9 tests), including full-text reader styles and a zero-query template render. `compileall`, `manage.py check`, migration drift check, and `git diff --check` pass. `check --deploy` exits 0 with five existing security warnings. The full 135-test suite could not connect to PostgreSQL to create its test database.
- Remaining risk: Long lesson text can make a day row taller; narrow screens may scroll the grid horizontally.

## Replace reader scrolling experiment with the admin table layout (2026-11-27)

- Finding: The first reader text fix added horizontal grid scrolling, which did not match the admin timetable's page-level flow and non-scrolling table.
- Change: Matched the admin's natural page/table/card sizing for readers. Reader lesson text wraps in full, rows grow as needed, and the table itself has no separate scroll area. Read-only permissions and tenant publication rules remain unchanged.
- Files touched: `templates/timetable.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: `manage.py test core.tests.TenantLivePollingTemplateTests` passes (9 tests), including full-text wrapping and no-inner-scroll assertions. `compileall`, `manage.py check`, migration drift check, and `git diff --check` pass. `check --deploy` exits 0 with five existing security warnings. The full 135-test suite could not connect to PostgreSQL to create its test database.
- Remaining risk: Long course details can increase page height, matching the admin layout behavior.

## Fit examination timetable PDFs to A4 and exclude downloads from class printouts (2026-11-27)

- Finding: Grid exam PDFs placed up to 15 time columns on one landscape page, making the printed text too small and requiring horizontal panning on phones. The class timetable print stylesheet also included the examination download controls.
- Change: Render exam PDFs on portrait A4 pages in groups of five time columns, repeating the timetable heading/date rows for each time band; converted row-table exam PDFs to portrait A4 with fitted column widths. Hide the exam download panel in class-timetable print media.
- Files touched: `mysite/exams/services.py`, `mysite/exams/tests.py`, `mysite/core/tests.py`, `templates/timetable.html`, `docs/REMEDIATION_LOG.md`.
- Evidence: `manage.py test exams.tests` passes (27 tests), including portrait A4 media-box and three-band page-count checks; `manage.py test core.tests.TenantLivePollingTemplateTests` passes (9 tests), including the print-panel exclusion assertion. `compileall`, `manage.py check`, migration drift check, and `git diff --check` pass. `check --deploy` exits 0 with five existing security warnings. The full 135-test suite could not connect to PostgreSQL to create its test database.
- Remaining risk: Long exam schedules may span additional portrait pages; phone PDF readers still scroll vertically between pages, but no landscape horizontal panning is required.

## Keep the full exam grid together on compact landscape A4 (2026-11-27)

- Finding: Splitting one exam grid into separate time-band pages did not match the compact class timetable layout and made each page look like a partial timetable.
- Change: Removed horizontal time-band pagination. Render all source time columns together in a compact landscape A4 grid, matching the class timetable's orientation; schedules that span many dates continue vertically with the full time grid intact. Keep row-oriented exam PDFs portrait A4. The class print view still excludes its examination download panel.
- Files touched: `mysite/exams/services.py`, `mysite/exams/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: `manage.py test exams.tests` passes (27 tests), including checks that the real 15-slot BAE (65) sample and a three-week, 15-slot fixture fit as complete landscape A4 grids. `manage.py test core.tests.TenantLivePollingTemplateTests` passes (9 tests) and verifies the exam download panel is excluded from print. Compile, `manage.py check`, migration drift check, and `git diff --check` pass; deploy check reports five existing security warnings. The full 135-test suite could not connect to PostgreSQL to create its test database.
- Remaining risk: Five-point text is dense on paper; users can view the PDF at page width on a phone but may zoom to read dense cells.

## Add breathing room to exam grid cells (2026-11-27)

- Finding: The compact landscape A4 grid's cell text and vertical padding were too tight.
- Change: Increased exam cell text from 5.3pt to 5.5pt and top/bottom cell padding from 1.5pt to 3pt, retaining the full-width grid.
- Files touched: `mysite/exams/services.py`, `mysite/exams/tests.py`, `docs/REMEDIATION_LOG.md`.
- Evidence: `manage.py test exams.tests` passes (27 tests), including the assertion that the actual BAE (65) sample remains one landscape A4 page and multi-week timetables retain all rows. Compile, `manage.py check`, migration drift check, and `git diff --check` pass; `check --deploy` reports five existing security warnings.
- Remaining risk: Dense entries can wrap to additional lines; the one-page fit is verified for the BAE (65) demo sample.

## Preserve the full source time axis in the office exam PDF (2026-11-27)

- Finding: Removing empty time columns changed the workbook grid and did not match the normal class timetable print layout.
- Change: Restored every source time column, including empty periods, in the compact landscape A4 day/time grid, matching the regular class timetable print style. Kept office heading normalization, increased grid text to 6pt, and retained all original exam data.
- Files touched: `mysite/exams/services.py`, `mysite/exams/tests.py`, `docs/EXAM_TIMETABLES.md`, `AI_MISSION_REVIEW_TIMETABLE_EXAMS.md`, `docs/REMEDIATION_LOG.md`.
- Evidence: `manage.py test exams.tests` passes (29 tests), including full 15-slot BAE (65) source-axis and all-five-exams checks, office heading formatting, and one-page landscape A4 output. Regenerated and visually inspected `print_previews/test1-bae65-office-preview.pdf`; it is a single landscape A4 page with all 15 periods. Compile, `manage.py check`, migration drift check, and `git diff --check` pass; `check --deploy` reports five existing warnings. The full 135-test suite could not connect to PostgreSQL to create its isolated test database.
- Remaining risk: The complete time axis is denser than a filtered grid; verify readability at actual A4 print size.

## Keep the exam PDF aligned with the normal timetable print process (2026-11-27)

- Finding: Filtering blank time periods or splitting the exam day into separate bands changed the source timetable structure. The demo description also called the BAE (65) source data synthetic.
- Change: Keep the complete source time axis, including all 15 time columns, on one compact landscape A4 timetable grid using the same color and print process as the normal class schedule. Correct the demo description to identify the fixed BAE (65) workbook sample and remove a duplicate parser import.
- Files touched: `mysite/exams/services.py`, `mysite/exams/views.py`, `mysite/exams/tests.py`, `templates/timetable.html`, `docs/EXAM_TIMETABLES.md`, `docs/REMEDIATION_LOG.md`, `AI_MISSION_REVIEW_TIMETABLE_EXAMS.md`.
- Evidence: The 29-test exam suite passes, asserting 15 source periods, all five BAE (65) exam entries, and one landscape A4 page. A generated PDF preview is one landscape A4 page; source content and layout were visually inspected. Focused reader tests, Django checks, compile checks, and migration drift checks pass; deploy checks report five existing warnings. The full suite cannot create its PostgreSQL test database in this environment, so full tenant publication and browser-to-download E2E behavior is not verified here.
- Remaining risk: Actual printer/device legibility still needs office acceptance at A4 size. The compact full-width grid uses small text. Test 02 and UE samples were not provided. Do not treat this as a production-readiness sign-off until the separate AI review verifies the tenant publication/download path and reports the PDF usability verdict.

## Direct the pre-production AI review to the GitHub production branch (2026-11-27)

- Finding: The review mission asked the reviewer to inspect the current working tree without naming the GitHub branch containing the latest timetable/PDF commit, leaving room to audit stale or unrelated code.
- Change: Specified `malocollective5core18-hue/uni-cot` on `admin-controller-fix`, required verification that commit `68a75fe` is included, and required the reviewer to stop with an explicit access/ref limitation instead of silently substituting another branch.
- Files touched: `AI_MISSION_REVIEW_TIMETABLE_EXAMS.md`, `docs/REMEDIATION_LOG.md`.
- Evidence: The prompt now names the GitHub repository, branch, expected implementation commit, read-only checkout guidance, and report fields needed to identify the reviewed ref. No remote review was performed by this documentation change.
- Remaining risk: The AI reviewer must have GitHub access and independently verify the live branch head before it can assess the code.

## Repair timetable popup states and dashboard empty states (2026-12-01)

- Finding: The public tenant timetable popup embedded the full timetable page in an iframe. Cross-origin tenant deployments could be blocked by the page's existing `X-Frame-Options: SAMEORIGIN`; missing or unpublished schedules then left the popup with a page-level empty/owner setup view. The shortcut was positioned in normal flow under a sticky header and could scroll away. Owner dashboard copy did not distinguish a missing source, unselected cohort, and a selected cohort with no entries; founder source upload failures had no retry action.
- Change: Removed the timetable iframe and linked readers to the existing same-tenant timetable page in a new tab (`noopener noreferrer`), preserving the existing full grid, cohort controls, lesson cards, status display, live updates, and interactions without weakening `X-Frame-Options`. Kept the public demo's `?demo=1` browser-local route. Added no-cohort/no-entry states and a retry button to the existing timetable status notice; made the shortcut sticky below the measured header. Added distinct founder and owner dashboard empty-state copy plus retry for failed founder upload/delete requests. Owner dashboard status derivation now distinguishes a selected cohort with entries from one with none without adding database queries.
- Files touched: `mysite/service/views.py`, `mysite/service/tests.py`, `mysite/core/tests.py`, `templates/system_index.html`, `templates/timetable.html`, `templates/owner_dashboard.html`, `templates/admin_only/founder_SAAS_system_control.html`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the tenant reader used an iframe and had no retry on timetable load failure. After, `core.tests.TenantLivePollingTemplateTests` passes 10/10; changed templates compile with Django's template loader; `node --check` passes for the remaining shortcut-positioning script; `python -m compileall -q .`, `manage.py check`, and `makemigrations --check --dry-run` complete (the latter cannot check migration history because PostgreSQL is unavailable). `check --deploy` exits 0 and reports five existing local DEBUG/HTTPS security warnings. The full database-backed suite discovers 197 tests but cannot create its PostgreSQL test database: `18/main` is stopped and sandbox restrictions reject both TCP and Unix socket binds for a disposable cluster. Headless Firefox is installed through Snap but refuses to run because snap confinement is unavailable. The application X-Frame-Options setting remains `DENY` globally with `SAMEORIGIN` only on the existing timetable view; production was not accessed.
- Remaining risk: Browser viewport and real API interaction have not been verified in Firefox or Chromium, and DB-backed tenant/API regression tests could not run. The link uses the existing timetable page as the supported full-feature experience; no production verification, commit, push, or deployment was performed.

## Fix production timetable 500 caused by an undiscovered demo asset (2026-12-01)

- Finding: Render logs show HTTP 500 for both `/service/timetable/?demo=1` and the tenant `/t/.../timetable/` route. `templates/timetable.html` references `js/public-timetable-demo.js`, but the file was under `mysite/static/js/` and `STATICFILES_DIRS` registered only the repository-level `static/` directory. The staticfiles finder returned `None`; production uses strict `CompressedManifestStaticFilesStorage`, so rendering the `{% static %}` tag without a collected manifest entry raises an exception. Local test settings use non-manifest static storage, which masked the deployment failure. The supplied log does not contain the exception traceback, so the code path is confirmed and is the likely cause of these 500s, but the exact production exception text was not supplied.
- Change: Registered `BASE_DIR / 'mysite' / 'static'` in `STATICFILES_DIRS`, making the existing browser-local demo script discoverable to `collectstatic` without moving or duplicating it. Added a regression test that asserts the configured finder resolves that script.
- Files touched: `mysite/mysite/settings.py`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, `finders.find('js/public-timetable-demo.js')` returned `None`; after, it returns `/home/malochief/Downloads/UNICOT/uni-cot/mysite/static/js/public-timetable-demo.js`. Focused timetable static/template tests pass 11/11. A disposable local `collectstatic` run using `CompressedManifestStaticFilesStorage` and `DEBUG=False` succeeds and returns `/static/js/public-timetable-demo.65728371669f.js`. Compileall and `git diff --check` pass. Production was not queried and no credentials or database were accessed.
- Remaining risk: The exact Render exception traceback and post-fix live request are not available yet. Run the full production-configured `collectstatic`/manifest build and verify both public demo and tenant timetable routes after deploy; full DB-backed suite remains blocked by local PostgreSQL socket restrictions.

## Integrate timetable into the system dashboard (2026-12-01)

- Finding: The dashboard timetable shortcut navigated to a separate page (and opened a new tab for readers), while the owner management card loaded a separate timetable page in an iframe and relied on `postMessage` height synchronization. This split the dashboard experience and made the timetable dependent on frame behavior.
- Change: Extracted the existing timetable into reusable style, content, and script partials. `system_index.html` now renders the component natively, activates it through the dashboard shortcut and owner management card, and returns to the prior dashboard view without a page reload. The original `/timetable/` route remains available and uses the same partials. The existing API, revision checks, owner gate, tenant-scoped URLs, polling and browser-local demo storage remain in use. The demo is explicitly labeled as local preview data. Loading, no-source, unpublished, no-cohort/no-entry, unavailable, and owner-permission states appear inside the component; Retry re-fetches state without reloading the dashboard. Timetable CSS is scoped to the component; print mode isolates the timetable. Removed only the timetable iframe, its height message listener, and its cache-busting navigation.
- Files touched: `templates/system_index.html`, `templates/timetable.html`, `templates/timetable/_styles.html`, `templates/timetable/_content.html`, `templates/timetable/_scripts.html`, `mysite/service/views.py`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, timetable reader navigation opened another page and owner management rendered in `scheduleManagementFrame`. After, the public system dashboard renders the integrated section in-place; focused `TenantLivePollingTemplateTests` pass 12/12, including a rendered public dashboard test with zero database queries and browser-local demo checks. The component and dashboard inline scripts pass `node --check`. `manage.py check` passes; `makemigrations --check --dry-run` reports no changes but cannot confirm DB history because PostgreSQL is unreachable. `manage.py check --deploy` exits 0 with five existing local DEBUG/HTTPS warnings. The full suite discovers 199 tests but cannot create its PostgreSQL test database and executes no tests. Python compileall passes. No production database, GitHub push, or deployment was used.
- Remaining risk: Owner-authenticated tenant flows and published API state were not exercised against a working PostgreSQL database. Browser viewport and interaction testing was not completed because the PostgreSQL-backed application could not start in this sandbox. Full database-backed regression coverage must pass before treating this integration as deployment-ready. Unrelated registration-form iframe functionality remains untouched.

## Audit UI/UX instructions and store a reduced student workbook (2026-12-01)

- Finding: The founder upload selected and validated a sheet name, but the endpoint stored the complete original workbook. The chooser also exposed no manual fallback when the workbook had no sheet named Student, despite the user's earlier request to choose the student sheet. The upload interface reported no measured source/reduced size comparison. Other production UI journeys cannot be confirmed from repository source alone.
- Change: Added an OOXML-based `student_workbooks` transformer that keeps the selected sheet, compacts shared strings, removes other worksheets and their orphaned parts plus their workbook metadata, rejects sheet dependencies that cannot survive removal, and returns measured byte/sheet counts. The existing founder API stores the reduced bytes and returns those measurements. The UI excludes Lecturer sheets, allows explicit non-Lecturer selection only when no Student-named sheet exists, shows actual XHR transfer progress, reports server reduction after response, and supports best-effort abort/retry. Added an owner-only course catalogue search using existing imported timetable state; selecting a course switches to its cohort and opens the existing lesson editor. Added a recoverable 62-row instruction matrix. No schema or migration change.
- Files touched: `mysite/core/student_workbooks.py`, `mysite/core/views.py`, `mysite/core/tests.py`, `templates/admin_only/founder_SAAS_system_control.html`, `templates/timetable/_content.html`, `templates/timetable/_scripts.html`, `templates/timetable/_styles.html`, `docs/UI_UX_INSTRUCTION_COMPLIANCE_MATRIX.md`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: On the supplied `First Semester Teaching Timetable_2026_2027_Second Draft.xlsx`, direct local conversion reads 1,306,244 bytes and writes a valid one-sheet workbook of 386,920 bytes (students retained, Lecturer removed; 919,324 bytes / 70.38% saved). The archive has one worksheet part and no `Lecturer` text remaining in any ZIP member. Focused database-free workbook and template tests pass 10/10 in the combined run (9 workbook tests pass independently). `compileall`, `manage.py check`, rendered Founder template JavaScript `node --check`, and `git diff --check` pass. `makemigrations --check --dry-run` reports no model changes but cannot verify DB history. `check --deploy` exits 0 with five existing DEBUG/HTTPS warnings. The full suite discovers 223 tests but cannot connect to the isolated PostgreSQL database, so it executes none. Browser verification is blocked: `/snap/bin/chromium` exits because snap-confine refuses to continue while AppArmor confinement is unavailable. No production system was accessed, pushed or deployed.
- Remaining risk: Actual Cloudinary persistence, API transaction/query count, owner parser consumption of stored reduced workbook, request-abort race, course search/save browser flow, responsive layout, and all founder/owner/member end-to-end journeys remain unverified. The matrix lists 62 requirements: 10 PARTIAL, 52 BLOCKED, and none PASS. Do not treat this branch as deployment-ready.

## Continue UI/UX compliance verification on isolated PostgreSQL and Firefox (2026-12-01)

- Finding: The previous audit stopped before the full suite and browser could run because the installed PostgreSQL service was down and Snap Chromium could not start under the local AppArmor setup. Two assertions were also stale: the timetable wrapper gained a `timetable-component` class and the query-count helper began counting tenant schema switches explicitly.
- Change: Kept the existing branch and user files. Corrected those two assertions to the current rendered markup and measured query accounting (including schema switches). Recovered a disposable PostgreSQL 18 test environment under `/tmp`, downloaded official Mozilla Firefox/geckodriver binaries to `/tmp`, reran the full test suite, and updated every row of the 62-row compliance matrix without deleting or combining requirements. The matrix now distinguishes incomplete verification from actual failures and retains blockers for the uncompleted six-size responsive audit and performance baseline.
- Files touched in this continuation: `mysite/core/tests.py`, `docs/UI_UX_INSTRUCTION_COMPLIANCE_MATRIX.md`, `docs/REMEDIATION_LOG.md`. Pre-existing untracked `ignore.md` and `print_previews/` were left untouched.
- Before/after evidence: Before, full suite had 2 stale test failures and DB/browser were unavailable. After, `manage.py test` passes 223/223 on isolated PostgreSQL 18; focused tests pass 2/2. `python -m compileall -q .`, `manage.py check`, and `manage.py makemigrations --check --dry-run` pass. `manage.py check --deploy` reports the same five local DEBUG/HTTPS warnings (W004, W008, W012, W016, W018). Firefox opened the real local `/system/` route with normal tenant middleware against the fully migrated test database: the visible browser-local demo notice appeared, the shortcut opened the integrated timetable section with `#timetable`, and `/system/` plus the background public API requests returned 200/304. The browser viewport attempt recorded no document horizontal overflow at measured widths 500, 768, 1024, 1366 and 1920; Firefox reported a 500px minimum for requested 360px and 390px windows, and four offscreen dashboard controls need manual interpretation. A complete mobile viewport audit and tenant-owner/member browser journey were not verified. One database-backed upload test substitutes a capture function for Cloudinary storage; no external storage service was contacted.
- Remaining risk: Founder upload/selection, owner course search and timetable editing/publishing, member publication/polling, user/group CRUD, exam download/print, permissions across actual tenant schemas, keyboard/focus behavior, and responsive/visual review still lack complete browser E2E evidence. No production database or production assets were accessed; no push, deploy, merge or commit was made. The local branch is not approved for deployment.

## Prevent long workbook filenames from overflowing the timetable source record (2026-12-01)

- Finding: Founder upload reference `cd4a5fb5cld1461f89961f3d2f04828d` is returned by the endpoint's `DatabaseError` handler while saving `FounderTimetableSource`. The private Cloudinary storage key previously included `private_workbooks/<32-char-UUID>/<original-filename>` plus the `media/` prefix. The supplied 61-character filename `First Semester Teaching Timetable_2026_2027_Second Draft.xlsx` therefore produced a 118-character key, exceeding Django's default `FileField(max_length=100)`. PostgreSQL rejects the record update; the existing transaction and cleanup behavior preserve the previous workbook. The reference itself was not present in local logs, so the exact production traceback could not be inspected; the source-level length mismatch reproduces the failure condition.
- Change: New private Cloudinary keys now use `media/private_workbooks/<UUID>.xlsx` (61 characters with the configured prefix). The original user filename remains in `original_filename` and is used for authorized download names. Existing stored asset IDs and legacy assets remain readable/deletable. No model or migration change is required.
- Files touched: `mysite/core/storage.py`, `mysite/core/tests.py`, `docs/UI_UX_INSTRUCTION_COMPLIANCE_MATRIX.md`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, a 61-character upload name yielded a predicted storage key of 118 characters against the field's 100-character limit. After, a focused PostgreSQL run passes 4/4 tests, including the actual long-name founder API reupload while retaining the original filename and reduced student-only workbook. The complete suite passes 224/224 against disposable PostgreSQL 18. `compileall`, `manage.py check`, and `makemigrations --check --dry-run` pass; `check --deploy` reports the same five local DEBUG/HTTPS warnings; `git diff --check` passes.
- Remaining risk: Cloudinary was mocked in regression tests, so actual production asset upload was not attempted. The supplied production reference was not available in local application logs and no production service or database was queried. No commit, push, or deployment was performed.

## Make the owner course catalogue load uploaded student courses reliably (2026-12-01)

- Finding: The owner catalogue reads the parsed timetable state. The timetable component only attempted to parse a founder workbook when the external SheetJS CDN had loaded; when it had not, the source branch was skipped and an empty `schedules` array appeared as a normal “0 courses” state. Opening the dialog could also render before the component's asynchronous initialization completed. Its sparse styling had selectors that did not match the nested search markup.
- Change: Serve SheetJS locally for the founder dashboard, owner timetable dashboard, and standalone timetable page; explicitly fail with a retryable error if the parser is unavailable; wait for timetable initialization before rendering the catalogue; distinguish loading, missing source, parse/load failure, no matches, and source-present empty states; add retry behavior and restyle the dialog with responsive search/results, focus, status, and empty-state treatment. Keep course selection connected to existing cohort selection and lesson editor behavior.
- Files touched: `mysite/static/vendor/xlsx.full.min.js`, `mysite/static/vendor/SheetJS-LICENSE.txt`, `mysite/core/tests.py`, `templates/admin_only/founder_SAAS_system_control.html`, `templates/system_index.html`, `templates/timetable.html`, `templates/timetable/_content.html`, `templates/timetable/_scripts.html`, `templates/timetable/_styles.html`, `docs/UI_UX_INSTRUCTION_COMPLIANCE_MATRIX.md`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, a missing CDN script silently skipped workbook parsing and displayed a misleading zero-course result. After, parser asset is local and finder-visible, initialization is awaited, and failures are surfaced with retry. Running the existing parser from the supplied `First Semester Teaching Timetable_2026_2027_Second Draft.xlsx` produces 2,858 lessons, 1,535 distinct cohort/course entries, and 199 cohorts; first entry is AEU 08101 in BAE (54). Focused template tests pass 2/2; compileall, `manage.py check`, `makemigrations --check --dry-run`, vendor `node --check`, and `git diff --check` pass. `check --deploy` reports the same five local DEBUG/HTTPS warnings. Full `manage.py test` discovers 225 tests but cannot connect to local PostgreSQL (`127.0.0.1:5432` has no response), so DB-backed tests do not run. A populated-tenant browser search and save journey has not been run.
- Remaining risk: The actual owner's stored workbook and tenant state were not inspected, and no production database/service was accessed. Browser verification of search, course selection, edit/save, and publish remains required before marking the full workflow PASS.

## Fix timetable navigation permission scope (2026-12-02)

- Finding: The integrated system page referenced `CAN_MANAGE` outside the `UniCotTimetable` closure where it is declared, causing timetable entry clicks to fail with a JavaScript `ReferenceError`.
- Change: Exposed a read-only permission getter from the existing timetable component and made both navigation entry points use it. Public access stays read-only, the owner session gate remains in place, and backend edit authorization remains authoritative.
- Files touched: `templates/system_index.html`, `templates/timetable/_scripts.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Focused navigation tests execute the actual opener functions for public, owner, and platform-admin cases. The full test suite and live deployment have not been verified in this environment.
- Remaining risk: Owner timetable write access remains governed by the existing backend policy. Production deployment must be verified by its actual deployed SHA and live navigation behavior.

## Restore the examination source type migration omitted from the production branch (2026-12-02)

- Finding: `admin-controller-fix` included exams migrations 0001 and 0002 but omitted `0003_alter_founderexamtimetablesource_type.py`, which exists on `feature/full-ui-ux-instruction-compliance` in commit `940426f`. That migration depends on exams.0002 and alters `FounderExamTimetableSource.type` to include Supplementary and use `max_length=20`. During recovery, `_migration_state_models()` passes recorded applied migration nodes to `MigrationLoader.project_state()`. Reproducing a recorded core.0007 history plus exams.0003 on the production branch raised the reported `NodeNotFoundError` because that applied node was absent from its migration graph. No migration-recovery code incorrectly names exams.0003; the recovery path exposed the branch's missing historical migration.
- Change: Restored the original exams.0003 migration and synchronized the model field choices/length with that migration. Added a graph/recovery regression test that reconstructs the applied timetable and exam migration history and verifies the exam model state. No data deletion, fake migration, migration-history edits, or recovery bypass was used.
- Files touched: `mysite/exams/migrations/0003_alter_founderexamtimetablesource_type.py`, `mysite/exams/models.py`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the production branch graph omitted exams.0003 and the migration-recovery model-state path reproduced the exact missing-node exception when given that recorded applied node. After, `MigrationLoader` includes exams.0003, its dependency plan includes exams.0002, and the recovery-state test passes 3/3; `makemigrations --check --dry-run` reports no changes, `manage.py check` passes, and `check --deploy` reports only the expected warning for the local dummy SECRET_KEY. `showmigrations`, `migrate --plan`, and `reconcile_timetable_migrations` could not query PostgreSQL because no local PostgreSQL server is available; no migration was run against a database.
- Remaining risk: Clean-database execution, existing-history execution, tenant-schema behavior, and Render startup remain unverified until PostgreSQL and Render deployment evidence are available. The exact production recorder row was not queried; its presence is inferred from the supplied NodeNotFoundError and reproduced against the recovery function.

## Investigate exam PDF failures, owner timetable entry, and responsive user-table zoom (2026-12-02)

- Finding: The tenant exam PDF view could return an uncorrelated generic HTTP 500 if an unexpected exception escaped the covered processing stages. Render's production traceback and the affected BCIT stored workbook are unavailable in this environment, so the underlying production exception is not identified. `PrivateWorkbookCloudinaryStorage` overrides `_get_url()` but inherits the pinned storage backend's `_open()`; that implementation downloads the returned URL with an HTTP GET. The normal timetable shortcut explicitly redirected an authenticated owner to `openScheduleManagement()`. Mobile CSS overrode the table's zoom-based font size and padding with fixed values, and wide fixed column minima caused excessive horizontal overflow.
- Change: Added a JSON error ID and server traceback context for exam PDF storage, parse/render, database, and unexpected failures while preserving tenant schema, exam type, source version, and optional client request ID. Changed the ordinary timetable shortcut to always enter the read-only timetable; the separate admin card still uses its existing access gate, logout now clears client edit state before requesting server invalidation, and history restoration returns the reader. Reworked user-table sizing into zoom-scaled font, padding, action, status, and column dimensions; removed the fixed mobile table-cell overrides and constrained the scroller to its parent width. Added PDF error/success, navigation/history, and zoom persistence regression tests.
- Files touched: `mysite/exams/views.py`, `mysite/exams/tests.py`, `mysite/core/tests.py`, `templates/system_index.html`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Source inspection confirmed each reported navigation/zoom cause; after the edits, the shortcut no longer checks owner session state, history restores read-only mode, and mobile cell dimensions inherit zoom-scaled CSS. The storage backend source confirms `_open()` reads through the storage URL; this confirms the code path supports reads but does not verify access to the production asset. `python3 -m compileall -q .`, isolated Node execution of the changed navigation/logout/zoom functions, and `git diff --check` pass. `manage.py check`, `check --deploy`, `makemigrations --check --dry-run`, and `manage.py test` could not start because Django is not installed in this worktree. Browser viewport verification remains unrun because the installed Firefox/geckodriver Snap is blocked. Render access/logs are unavailable, so production checks remain unrun.
- Remaining risk: The exact cause of the reported production HTTP 500 and whether the affected private asset is readable remain unknown. Do not deploy or report resolution until the Django regression suite, six viewport browser checks, exact Render commit/startup, and BCIT PDF/user journeys are verified. No commit or push has been made.

## Add correlated examination PDF diagnostics and remove the timetable duplicate search (2026-12-02)

- Finding: The deployed PDF view's prior `UNI-EXAM` ID was generated only when a view-level error response was returned, and the frontend did not send a client ID. Its logs did not have one request-scoped ID across stages, source row ID, or elapsed time. The global HTTP 500 handler handled catalogue requests only and cannot receive the original exception from Django. The timetable control partial also duplicated the owner dashboard's student course search button, dialog, client-side handlers, and styles.
- Change: Added a dedicated `mysite.exams.pdf` logger and request-scoped `EXAM-PDF-<UUID>` context, strict `UNI-EXAM-CLIENT-<UUID>` validation, key/value stage events, component/source/version/status/elapsed fields, sanitized exception text with traceback frames, safe JSON diagnostics and response headers. Instrumented tenant state/schema/source/storage/read/parser/matching/extraction/render/cache/response stages; cache failures now log and fall back to generation, and invalid cached PDF bytes are ignored. Added service stage callbacks without changing parser results. Routed examination PDF global 500 responses through a JSON fallback while retaining catalogue diagnostics and normal HTML fallback; the global handler itself has no exception parameter, so its fallback cannot log the traceback. The PDF download client sends a client ID and displays the server ID. Removed the duplicate search button, dialog, handlers, and styles from the timetable partial; owner dashboard search remains in `owner_dashboard.html`.
- Files touched: `mysite/exams/views.py`, `mysite/exams/services.py`, `mysite/exams/tests.py`, `mysite/core/views.py`, `mysite/core/tests.py`, `mysite/mysite/settings.py`, `templates/timetable/_content.html`, `templates/timetable/_scripts.html`, `templates/timetable/_styles.html`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: The old view generated separate date-based IDs only on its own diagnostic paths; the new context is created once at view entry and reused by every stage event and response. Source inspection confirms the owner dashboard catalogue remains while its duplicate timetable control and dialog are absent. `python3 -m compileall -q .`, `git diff --check`, `node --check` on the timetable script after template-tag substitution, and a Node execution check of client-ID header transmission/server-ID display pass. Django checks, migration consistency, and `manage.py test` were attempted but cannot start because Django is not installed. Browser acceptance and Cloudinary integration remain untested; Render logs, branch configuration, deployed SHA, BCIT workbook and live failure are inaccessible in this environment.
- Remaining risk: The original production exception has not been identified, and exceptions caught only by Django's global `handler500` cannot provide traceback data because Django passes only the request to that handler. The view boundary now captures full tracebacks for failures inside PDF processing; if the next failure occurs before the view, logs will show the correlated fallback ID and tenant-resolution stage but not the underlying exception. No Render configuration, production data, migration, commit, or push was changed here.

# Improve examination PDF request correlation and reuse its response builder (2026-12-02)

- Finding: The supplied production error ID does not include its Render traceback, and the current global 500 handler invents `EXAM_PDF_TENANT_RESOLUTION` even when the exception happened elsewhere. The ordinary class timetable's PDF action is browser `window.print()`; there is no existing server PDF renderer or downloadable PDF response to reuse. The exam demo and tenant exam endpoints independently built their PDF attachment responses.
- Change: Add request-scoped exam PDF diagnostic context before operational/tenant routing, preserve its ID and last recorded stage through Django's 500 handler, and log escaping exam PDF exceptions from Django's synchronous exception signal using the original traceback with exception messages redacted. Keep exam-specific source parsing and ReportLab rendering unchanged. Share a small PDF attachment response builder between the demo and tenant exam endpoints while preserving their separate cache policies and response headers. Add focused tests for correlation, redaction, traceback presence, PDF response headers, and caching defaults.
- Files touched: `mysite/exam_pdf_middleware.py`, `mysite/exams/apps.py`, `mysite/exams/views.py`, `mysite/exams/tests.py`, `mysite/mysite/settings.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, a pre-view 500 received a newly generated ID and a hardcoded tenant-resolution stage, with no link to the failing request's existing ID/stage. After, PDF requests receive one ID before tenant middleware; the fallback reuses it and the active traceback frames are logged with the original exception type while omitting exception text and source-code lines (a focused test confirmed a synthetic signed URL is not logged). The 42-test examination module passes, including valid PDF generation and response headers; the class timetable page regression passes 1/1. `compileall`, `manage.py check`, `makemigrations --check --dry-run`, and `git diff --check` pass. `check --deploy` reports five security warnings. The broad 19-test timetable template class has two failures outside this change (one assertion mismatch and one missing JavaScript function); the full test suite discovers 271 tests but cannot create its isolated local PostgreSQL test database because PostgreSQL is unavailable. The exact original production exception and successful BCIT download remain unverified without Render logs and a live retry.
- Remaining risk: The provided ID alone cannot reveal the original exception; no Render log access is available in this workspace. The regular class PDF action is browser printing and cannot provide a reusable server-side PDF pipeline without changing its design. No production deployment or live BCIT verification is claimed.

## Identify tenant exam PDF dispatch TypeError (2026-12-02)

- Finding: The tenant URL prefix captures `tenant_slug`, `tenant_id`, and `tenant_key`; Django passes those keyword arguments through the `require_http_methods` decorator, but `api_tenant_exam_timetable_pdf(request, exam_type)` rejected them with `TypeError` before entering its body. Reproduced by resolving and dispatching the exact tenant-prefixed production path. The owner catalogue code returns 403 only when `_has_owner_admin_access()` rejects the supplied session/tenant; no production owner session or request-correlated traceback was supplied to determine why the two displayed server error IDs differ. The existing general Reset handler overwrites tenant schedules with hard-coded `INITIAL_SCHEDULES` and discards switch markers, so it cannot satisfy the requested tenant-source reset while preserving permanent switches. Dashboard templates share a common structure, while catalogue and timetable values are sourced per request/tenant; no evidence was provided for a specific cross-tenant/dashboard mismatch.
- Change: Expanded the examination PDF view signature to accept route kwargs without using them for authorization or tenant selection. Added a URL-resolver dispatch regression test for the exact tenant path. No owner permission bypass or reset implementation was added.
- Files touched: `mysite/exams/views.py`, `mysite/exams/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, resolved route dispatch raised `TypeError: api_tenant_exam_timetable_pdf() got an unexpected keyword argument 'tenant_slug'`. After, the resolved URL arguments reach the view and the expected tenant-required 400 is returned in the isolated test. Owner authorization, dashboard isolation, and reset behavior still require production session/request evidence and dedicated tenant tests. No production deployment was tested.
- Remaining risk: Fixing dispatch removes the reproduced pre-view TypeError, but a successful BCIT Test 1/2/UE download is not yet verified. The exact cause of the reported catalogue response/error-ID mismatch and reported dashboard inconsistency is not determined; production logs/sessions are unavailable. Reset remains the existing hard-coded default-data reset and is unsafe for tenant timetable operations because it does not preserve permanent switches.

## Capture pre-view owner catalogue exceptions (2026-12-02)

- Finding: Production reports `UNHANDLED_CATALOGUE_SERVER_ERROR` for the BCIT tenant-prefixed catalogue route, but the provided production record has `exception_type=None` and no traceback. The failure boundary and underlying exception therefore remain unconfirmed.
- Change: Added request-scoped catalogue diagnostics before tenant/session middleware, stage markers through tenant resolution and catalogue processing, and a `got_request_exception` logger that records the original exception class and traceback with correlated IDs. The browser response keeps its generic error and receives the same diagnostic IDs. Logged context excludes cookies, authorization headers, session contents, workbook data, and signed URLs; data-processing exception messages are omitted. Added a real Django test-client request through the tenant-prefixed route with an injected pre-view failure to verify correlation and redaction. This is instrumentation only; no root-cause repair is claimed.
- Files touched: `mysite/catalogue_diagnostic_middleware.py`, `mysite/core/apps.py`, `mysite/core/views.py`, `mysite/core/tests.py`, `mysite/mysite/settings.py`, `mysite/mysite/tenant_middleware.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the generic 500 handler had no original exception context. After, the focused injected-exception test returns HTTP 500 with the same error ID and client ID and logs the actual test exception type and traceback while redacting its signed URL. Python compile, `manage.py check`, and migration drift check pass. `check --deploy` reports five existing local configuration warnings. The full test command found 273 tests but could not initialize its PostgreSQL test database because PostgreSQL at `127.0.0.1:5432` is unavailable. The catalogue failure test class ran 20 tests: 19 passed; one unrelated existing exam-PDF expectation failed (`EXAM_PDF_REQUEST_RECEIVED` vs `EXAM_PDF_TENANT_RESOLUTION`).
- Remaining risk: The production error `UNI-TT-20261202-10867590E0C54190B32C701C144F7F86` still has no original traceback available in this workspace, and the injected test does not reproduce that production exception. Render access and live BCIT verification are unavailable. Do not deploy or claim the catalogue is fixed until the captured production exception identifies the cause and a regression test proves its correction.

## Accept tenant route kwargs on timetable endpoints (2026-12-02)

- Finding: The production traceback for `UNI-TT-20261202-96A924140A9747EDB80E6391D5779DC6` confirms `TypeError: api_owner_timetable_catalogue() got an unexpected keyword argument 'tenant_slug'`. The tenant URL prefix resolves `tenant_slug`, `tenant_id`, and `tenant_key` and Django passes those kwargs to the included view. The catalogue and several sibling endpoints did not accept them, so the request failed before authorization or catalogue code ran.
- Change: Updated only confirmed tenant-route signature mismatches to accept and ignore extra positional/keyword route arguments, following the existing exam-PDF dispatch fix. The catalogue still uses `request.tenant` and `_has_owner_admin_access`; route kwargs do not select tenants or affect authorization. Audited timetable configuration, state, source-file, founder source, exam PDF, and other core tenant routes. Confirmed `api_owner_timetable_configuration`, `api_tenant_timetable_source_file`, external-table visibility, founder exam source, and demo exam PDF also rejected tenant prefix kwargs; state, founder timetable source, tenant exam PDF, and other audited core/service views already accept them. Added exact BCIT catalogue resolve/dispatch tests for authorized owner with `with_state=1`, `q=cict`, and unauthorized access, plus sibling route dispatch checks. Existing state-schema isolation coverage remains unchanged.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`, `mysite/exams/views.py`, `mysite/exams/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, dispatching the resolved BCIT route kwargs raised the reported TypeError. After, the exact resolved route dispatch returns the mocked CICT course and configured tenant state for an authorized owner, returns 403 for an unauthorized request without reading the catalogue, and search avoids state reads. Configuration and source-file routes continue to enforce owner authorization. The selected catalogue/timetable/exam suite ran 34 tests: 33 passed; one unrelated existing diagnostic test failed because it expected `EXAM_PDF_TENANT_RESOLUTION` while the current handler reports `EXAM_PDF_REQUEST_RECEIVED`. Compile, `manage.py check`, and migration drift check pass; `check --deploy` reports five existing local configuration warnings. The full 276-test suite could not initialize its PostgreSQL test database because `127.0.0.1:5432` is unreachable.
- Remaining risk: Database-backed BCIT schema isolation and real workbook/source reads were not exercised locally. Render deployment and live catalogue results require Render access; no Render integration is connected in this environment. The pushed fix alone does not prove that real course records load.

## Restore cohort-level owner course suggestions (2026-12-02)

- Finding: Owner dashboard results rendered one row per parsed module (`code — module title`) and placed the cohort below it. The parser intentionally indexes individual modules, but the dashboard failed to group matching modules into a cohort suggestion. The earlier cohort-grouping implementation (`e5db5fd`, `526ac79`) is not present at the active branch tip after a later branch snapshot, which caused the UI to regress.
- Change: Keep searching indexed module codes, module titles, and cohort names, then return one suggestion per matching cohort with every module and timetable-entry count. Render the cohort name as the card title and list its module codes/names beneath it. Selecting a cohort now submits a cohort-only configuration request and publishes all validated modules for that tenant cohort; legacy requests that specify one module continue to publish that module. Existing owner access validation, public source locking, tenant-schema state writes, revision checks, and schedule preservation remain in place.
- Files touched: `mysite/core/views.py`, `templates/owner_dashboard.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, a `DCIT (75)` record appeared as a separate `GST 06101 — Development Studies` suggestion. After, module code, module-name and cohort searches return one `DCIT (75)` suggestion with all DCIT modules, and the cohort-save regression test confirms all cohort schedules publish together. Four focused API/configuration/template tests pass, and their query-count assertions report zero unexpected application queries. `compileall`, `manage.py check`, and migration drift check pass; `check --deploy` reports five existing local settings warnings. The full 279-test suite could not initialize because PostgreSQL at `127.0.0.1:5432` is unreachable. A separate existing template restoration test fails on its unrelated expectation for `Configure academic timetable`.
- Remaining risk: No real workbook or browser session was used, and the grouped publication/save flow has only fixture-based tests. Tenant schema integration coverage requires local PostgreSQL. This change is local to `admin-controller-fix`; the feature branch tip has not been synchronized in this change and production deployment is not verified.

## Repair examination PDF grid parsing and cache ordering (2026-12-02)

- Finding: The supplied Test 1 workbook has one `A1:P4272` grid sheet with 224 timetable sections. Cohort labels, including `BCIT(100)`, are in column A; `_find_grid_sections()` only read column B. The grid scan therefore found no sections and fell back to the row-oriented parser. Before changes, `extract_exam_timetable(workbook, 'BCIT')` took 140.447 seconds and raised `ExamCohortNotFound`. The supplied file is representative evidence; it has not been verified as the exact public source ID 1/version 3 involved in the production requests.
- Change: Replaced grid-sheet list materialization with a streaming row scan, detecting cohort names in the existing A/B positions and preserving day/detail rows, time slots, venues and stream matching. Added configurable worksheet count/row/column/cell limits that return a clear validation error instead of truncating. Row-table header detection now reuses its already-expanded rows. The PDF view now checks cache after tenant schema/state and public source identity are established, but before opening Cloudinary storage. Cache identity includes tenant schema/ID, count-preserving cohort identity, exam type, source ID/version and file name. Added safe log fields for selected cohort and cache hit/miss. The existing five-minute TTL remains bounded and versioned source replacement makes prior keys unreachable.
- Files touched: `mysite/exams/services.py`, `mysite/exams/views.py`, `mysite/mysite/settings.py`, `mysite/exams/tests.py`, `docs/PERFORMANCE_REVIEW.md`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: The same supplied workbook now extracts `ExamGrid(cohort='BCIT(100)')` with 8 days and 6 occupied exam cells (previously 140.447 seconds and a false not-found). In the final local endpoint harness, with database/cache/storage calls mocked, cold returned HTTP 200 and a 4,659-byte PDF in 5.858 seconds; simulated warm returned the same bytes in 0.0025 seconds and made zero storage opens. These are local code-path timings, not Render measurements. The warm-cache endpoint regression and key-isolation tests pass. The focused examination suite ran 48 tests successfully. `compileall`, `manage.py check` and `makemigrations --check --dry-run` pass. `check --deploy` emits six warnings under deliberately local test settings (DEBUG and dummy key, plus HTTPS/session security settings); these are not deployment settings evidence. The full 283-test suite could not start because PostgreSQL at `127.0.0.1:5432` is unavailable. Migration checking reported no model changes, but could not verify database migration history because the same PostgreSQL service is unavailable.
- Remaining risk: The representative workbook's equality with production source ID 1/version 3 and the saved BCIT cohort value are unverified. Render access is unavailable, so production deployment, real BCIT Test 1/Test 2/UE downloads, Redis cache behavior, full request duration, and live PDF contents remain unverified. No migrations or production data were changed.

## Show examination PDF loading progress (2026-12-02)

- Finding: The download handler disabled the exam button and changed its label, but exposed no busy state or animated spinner. Users had no persistent, accessible progress feedback while the cold PDF request processed for several seconds.
- Change: Set `aria-busy` for the complete fetch, PDF validation and browser-download setup; added a button spinner, reduced-motion behavior, and a live status message for loading, success and errors. Support references now use the server error ID when supplied and the existing client request ID as fallback. Added the supplementary exam button because the backend already supports that source type. No artificial wait was added.
- Files touched: `templates/timetable/_content.html`, `templates/timetable/_scripts.html`, `templates/timetable/_styles.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: The rendered timetable regression test now checks the busy-state lifecycle, status region, spinner selector and supplementary button; it passed. The rendered inline timetable script passes `node --check`. The backend examination suite passed 48 tests in the preceding verification. Cold and warm timing evidence is recorded in the previous remediation entry.
- Remaining risk: No browser session or live mobile/desktop interaction was available to visually inspect the spinner. The UI changes are committed locally on `admin-controller-fix`; production deployment and live download behavior still require Render verification.

## Align feature branch code snapshot with admin controller (2026-12-02)

- Finding: The feature branch and `admin-controller-fix` had diverged substantially, and their tracked trees differed across timetable, diagnostics, and examination code. The feature head was preserved at `backup/feature-before-admin-sync-20261202` before preparing this alignment.
- Change: Prepared a merge that keeps both branch histories as parents and sets the feature branch code tree to the `admin-controller-fix` snapshot. The admin snapshot already contains the prior examination PDF parsing, workbook limits, cache improvements, supplementary download support, and accessible loading spinner.
- Files touched: `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, remote feature head was `5c9429b` and admin head was `0d6a937`, with separate commits after their merge base. After alignment, the merge tree matches admin head `0d6a937` except for this remediation entry. The original feature head remains reachable from the backup branch and the merge's second parent.
- Remaining risk: This records and prepares the branch alignment only. Django checks and live production deployment verification are still required after the merge is pushed.

## Repair first-time timetable publication and changed cohort-size matching (2026-12-02)

- Finding: A first owner publication inserts `TenantTimetableState` with revision `0`, violating the tenant schema's `revision >= 1` check and becoming `TIMETABLE_SAVE_FAILED`. Separately, the supplied exam workbook identifies the CICT exam section as `CICT (148)` while the saved tenant cohort is `CICT (140)`; exact matching rejected that sole CICT section.
- Change: Create new timetable state rows with the valid persisted revision `1`, treat the absent-row client revision `0` as the in-memory baseline, and advance the successful save to revision `1`. Apply the same invariant to the manager timetable state endpoint. For exam extraction, permit a class-size suffix mismatch only when exactly one exam section shares the normalized cohort code; preserve ambiguity errors when multiple candidate sections exist.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`, `mysite/exams/services.py`, `mysite/exams/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: The previous first-save code attempted `get_or_create(defaults={'revision': 0})` despite the production tenant check `revision >= 1`; the new regression test adds that check and publishes two modules from an absent state row. The supplied workbook contains a CICT(148) section and the reported tenant cohort is CICT(140); new tests cover unique fallback and ambiguous multiple sections.
- Remaining risk: The production traceback for `UNI-TT-20261202-EFBCAC78B850435AB244D8107C92D3DC` was not available here, so the save root cause is confirmed from the violated schema/code invariant but not matched to its live exception log. The supplied workbook may differ from the currently uploaded production exam source. Django tests and live BCIT verification remain to be run.

## Stabilize timetable reset and tenant owner login (2026-12-02)

- Finding: The timetable Reset handler replaced real tenant data with demo fixtures and could discard permanent swaps. Permanent swaps had no direct restore action. Tenant admin login exposed an editable slug and selected the tenant from client-supplied tenant identifiers, which made tenant identity dependent on user input.
- Change: Real-tenant reset now fetches the owner-authorized source workbook, rebuilds the default schedule for the configured cohorts, preserves permanent swaps only when each original schedule can be matched uniquely, and persists the result before reporting success. It fails safely and restores the prior UI state if the source, matching, or save fails. The reset control is available to managers on real tenants and advertises its busy state. Added a popover action to revert a permanent swap and its paired lesson. Tenant login now resolves the active tenant through the authenticated owner relationship; concrete tenant routes must belong to that owner, and submitted slug/ID values can only be checked, never used to select another tenant. The slug field is readonly and the public login flow does not submit a client-selected tenant. Successful public login redirects to the owner’s returned tenant path.
- Tenant identity decision: The registered tenant name/subdomain remains the stable tenant identity. The timetable cohort/course selection is independent and must not rewrite a tenant slug or route, because published timetable selection can change while tenant URLs and tenant data isolation must remain stable.
- Files touched: `mysite/service/views.py`, `mysite/service/tests.py`, `templates/system_index.html`, `templates/timetable/_content.html`, `templates/timetable/_scripts.html`, `templates/timetable/_styles.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, real-tenant reset substituted demo schedules, the reset control was hidden for real tenants, permanent swaps had no restore button, and login required a client-entered slug for tenant selection. After, real-tenant reset reads the authorized uploaded source and checks unique permanent-swap matches before changing state; the paired revert and automatically resolved owner tenant are covered by focused regression assertions, including a one-query tenant-resolution assertion and rejection of a foreign tenant path. `python3 -m compileall -q .`, `node --check` on the Django-substituted timetable script, and `git diff --check` pass. `manage.py check`, `check --deploy`, `makemigrations --check --dry-run`, and `manage.py test` were attempted but all stop at startup because this environment has no installed Django package (`ModuleNotFoundError: No module named 'django'`). No Django check or test is marked passed.
- Remaining risk: This branch has not been pushed or deployed. A live browser/source workbook run and PostgreSQL-backed tests are needed to verify reset parsing, save conflict behavior, and tenant route behavior against the deployment database. A source layout that changes a switched module’s cohort/code/title/original slot causes reset to abort safely and report the unmatched module rather than silently dropping the permanent switch.

## Speed up course search and deliver tenant updates across devices (2026-12-02)

- Finding: Owner search sent a debounced catalogue HTTP request for every search term even though the initial owner response already contains grouped course suggestions and module metadata. Countdown-card notifications caused `TenantLive` to call a render function without replacing its stale `allPosts`, so another device could receive an event without showing the new card. The browser did not connect to the existing tenant-scoped WebSocket channel. Signup visibility used a separate 5-second polling loop, and the signup-setting, member-create, and external-table-signup endpoints did not publish matching realtime events.
- Change: Load the course catalogue once and filter course/cohort names, module codes, and module titles locally, retaining grouped course-name suggestions; show an animated accessible spinner while initial data or search filtering is in progress. The exam success message now says the PDF is ready and the browser download has started, instead of implying it is still downloading. Added a WebSocket client with reconnect/backoff, heartbeats, page-visibility handling, and the existing ETag polling fallback. Authenticated owners/members receive their existing tenant resources; anonymous connections are restricted to public countdown-card and signup-setting notifications after exact active/ready/subscription tenant resolution. Countdown rendering now consumes the received payload. Signup-setting, member creation/update, and external-table signup writes publish their resource after commit.
- Files touched: `templates/owner_dashboard.html`, `templates/timetable/_scripts.html`, `templates/system_index.html`, `templates/groups.html`, `templates/external_tables.html`, `templates/properties.html`, `templates/timetable.html`, `static/js/tenant-live-socket.js`, `mysite/core/views.py`, `mysite/realtime.py`, `mysite/core/tests.py`, `mysite/tests/test_realtime.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, every course query incurred a server round trip; the countdown event handler reused stale browser data; and only same-browser `TenantSync` was event-driven. After, keystrokes filter the already-loaded cohort/module index locally, public countdown and signup-setting events can reach other devices over a restricted tenant socket, and owner-only member/table-record changes publish only to authorized tenant groups. Regression assertions cover local filtering, the progress indicator, clear download-completion wording, cross-device resource publication, query budgets, and anonymous access limited to public event groups. `python3 -m compileall -q .`, `node --check` for the new WebSocket client and Django-substituted owner/timetable scripts, `git diff --check`, and a Node socket harness for tenant URL, event refresh, and heartbeat behavior pass. Django `check`, `check --deploy`, migration check, and the full tests were attempted but cannot start because Django is not installed (`ModuleNotFoundError: No module named 'django'`); no Django tests are claimed as passed.
- Remaining risk: Browser WebSocket delivery requires the deployed service to route ASGI WebSocket requests and a shared Channels layer (Redis in multi-worker production). The existing ETag pollers remain as fallback if the socket is unavailable; live browser, Render process configuration, and cross-device production delivery have not yet been verified.

## Confirm owner login session before dashboard navigation and reduce live-update latency (2026-12-02)

- Finding: After the login endpoint returned success, `system_index.html` immediately navigated to the tenant dashboard without confirming that the browser's session cookie was accepted by the tenant-scoped session endpoint. A cookie/path/session issue could therefore present as a successful login followed by a bounce back to login. Cross-device subscriptions also started one second after DOM readiness, and server realtime notifications were delayed an additional 300 ms for coalescing.
- Change: Before redirecting after successful credentials, verify the authenticated session through the resolved tenant's `owner-admin-session` endpoint; keep the login UI open with a clear message if the tenant session is not confirmed. Start tenant live subscriptions immediately at `DOMContentLoaded` and reduce the post-commit event coalescing interval to 50 ms.
- Files touched: `templates/system_index.html`, `mysite/realtime.py`, `mysite/core/tests.py`, `mysite/tests/test_realtime.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the login flow redirected solely on the login response and updates incurred a fixed 1,000 ms client startup wait plus a 300 ms server debounce. After, navigation is conditional on the tenant session endpoint confirming authentication; subscriptions start at DOM readiness and server coalescing is 50 ms. Added source-level regression tests for the login guard, immediate subscription startup, and timer interval. `python3 -m compileall -q .`, Python AST parsing for changed files, `node --check` on the extracted login function, a Node login success/rejected-session harness, `node --check static/js/tenant-live-socket.js`, and `git diff --check` pass. Required Django `check`, `check --deploy`, migration check, and tests were attempted but cannot start because Django is not installed (`ModuleNotFoundError: No module named 'django'`); those checks are not claimed as passed.
- Remaining risk: This prevents a silent redirect into a rejected tenant session but does not itself diagnose a production cookie policy, cache, or middleware defect if the session check fails; the displayed failure stays on the login form. WebSocket delivery still depends on production ASGI/Redis configuration; the polling fallback remains available. End-to-end browser and production verification are required before claiming the bounce or latency is fully resolved.

## Improve role-dashboard mobile navigation and shared text sizing (2026-12-03)

- Finding: Owner, member, and founder mobile navigation hid sidebars with transforms without removing hidden links from keyboard focus or exposing menu state to assistive technology. Escape closed the sidebar without returning focus. Shared `base.html` typography scaled all unstyled text and controls from 0.7 rem to 2 rem based on viewport width.
- Change: Added explicit `aria-controls`/`aria-expanded` menu state, inert closed mobile sidebars, close-on-navigation behavior, Escape focus return, and stale-state cleanup on desktop resize across owner/member/founder dashboards. Replaced viewport-dependent base text sizing with stable 1 rem body text and inherited unstyled control size. Added a stronger keyboard focus-visible outline to founder controls. The independent static audit and limitations are recorded in `docs/UI_UX_AUDIT_2026-12-03.md`.
- Files touched: `templates/base.html`, `templates/owner_dashboard.html`, `templates/member_dashboard.html`, `templates/admin_only/founder_SAAS_system_control.html`, `mysite/core/tests.py`, `docs/UI_UX_AUDIT_2026-12-03.md`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, mobile menu scripts toggled only a CSS class and buttons used a static label without expanded state; the sidebar links remained focusable offscreen. The base rule was `clamp(0.7rem, 1vw, 2rem)`. After, all three navigation scripts explicitly synchronize visibility, inert state, ARIA state, and focus return; base text/control size is no longer tied to viewport width. Source-level regression checks assert these changes.
- Verification: `python3 -m compileall -q .`, JavaScript syntax checks for extracted owner/member/founder navigation blocks and `static/js/tenant-live-socket.js`, a Node runtime harness exercising open/close/ARIA/inert/Escape-focus/desktop-resize behavior for all three menus, custom source assertions for responsive menu contracts and base text sizing, and `git diff --check` pass. Django `check`, `check --deploy`, `makemigrations --check --dry-run`, and `test` were attempted but cannot start because Django is missing (`ModuleNotFoundError: No module named 'django'`). Browser screenshots and real browser/assistive technology testing could not be performed because no browser-control tool is available; no visual browser checks are claimed.
- Remaining risk: Browser screenshots, real keyboard/screen-reader operation, 320 px reflow, and rendered color contrast could not be checked without browser control and Django runtime. The role-specific type systems remain different pending an explicit brand decision.

# Make timetable workbook ingestion flexible across institute layouts (2026-12-04)

- Finding: The owner catalogue parser assumed cohort labels were in column B and weekday cells contained only the weekday name. The supplied NIT teaching workbooks place cohort labels in column A and commonly use dated weekday labels such as `Monday 05/01/2026`. These assumptions caused valid timetable rows to be skipped, leaving owners with no searchable course options. The parser also loaded styled workbooks in non-streaming mode, capped the timetable at 14 columns, and fabricated a code from the first 14 title characters when a module code was absent.
- Change: Parse workbook rows in streaming mode; detect cohorts immediately before time-header rows from the leading worksheet cells; recognize weekday prefixes with optional dates; use the workbook's actual time-grid columns and merged ranges; tolerate missing lecturer/venue cells; recognize wider module-code shapes and preserve title-only modules without inventing a code. Apply the corresponding cohort, date-day, dynamic-column, and module-code parsing corrections to the browser timetable importer. Preserve the existing catalogue JSON fields and owner authorization/tenant-scoped request flow.
- Files touched: `mysite/core/timetable_catalogue.py`, `mysite/core/tests.py`, `templates/timetable/_scripts.html`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the Python and JavaScript implementations searched for the cohort only in column B and compared day cells against exact weekday strings. The supplied `First Semester Teaching Timetable_2026_2027_Second Draft.xlsx` has `BAE (54)` / `CICT (140)` in column A and weekday labels with/without dates. After the change, parsing that workbook produced 1,505 course/cohort records across 200 cohorts; searches against extracted fields returned 8 CICT records, 1 `ITT 05108` record titled `Computer Maintenance and Repair I`, and 1 title-name match. Parsing `First Semester Teaching Timetable Academic year _ 2025_2026_NEW_NEW.xlsx` produced 1,380 records across 189 cohorts and included `ITT 05108` under `CICT (210)` plus the title-only source value `ITT O4106 Office Applications`. A generated regression workbook confirms date-prefixed weekdays, column-A cohort labels, merged multi-slot duration, lecturer/venue details, and availability output.
- Verification: The 6 `StudentTimetableCatalogueParserTests` pass. `python -m compileall -q .`, `manage.py check`, `makemigrations --check --dry-run`, Node syntax check of the rendered timetable script, and `git diff --check` pass. `manage.py check --deploy` reports five warnings from the isolated dummy settings (missing middleware, short dummy key, empty test allowed-hosts). Full `manage.py test` discovered 297 tests but could not initialize its PostgreSQL database because the sandbox denied local PostgreSQL socket/TCP access; the request for temporary elevated test-database access timed out in automatic review. No full-suite pass is claimed.
- Remaining risk: Institute files that use a genuinely different cell arrangement may still need another adapter; the importer intentionally remains scoped to the selected student timetable worksheet and existing 07:00-based, hourly timetable state model. Two supplied workbooks were parsed and searched; the full sample set was not exhaustively imported. Full database-backed regression suite, browser interaction, and timetable save/publish behavior remain unverified. No production deployment or live tenant test was performed.
# Preserve the complete owner-published timetable when Reset is used (2026-12-06)

- Finding: Owner publication stored the configured course identity and an editable timetable state, but Reset reparsed the source workbook each time. That made Reset depend on the current parser result rather than the exact schedule records published for this tenant, so rows, lesson grouping, details, and merged-period durations could differ from what the owner had just configured. The timetable editor renders those records in its standard interactive grid.
- Change: Save a separate `default_schedules` snapshot with the owner configuration, along with source version and display titles. Reset now restores that exact snapshot, including all selected-cohort lesson records and their day/time spans, and still overlays uniquely matched permanent switches. If the source workbook changed after publication, Reset stops safely and asks the owner to republish. Older configurations without a snapshot retain the existing workbook-parse fallback. Remove the snapshot metadata from the owner catalogue summary and member timetable response; the full reset baseline is only returned in the owner-authorized timetable state response. Correct a stale template assertion that expected a heading no longer present in the owner dashboard.
- Files touched: `mysite/core/views.py`, `templates/timetable/_scripts.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, Reset always downloaded and reparsed the workbook. After, new owner publications persist the workbook-derived schedule list as a reset baseline; a Node harness confirmed all configured entries and fields survive snapshot cloning, including duration, venue, lecturer, and cohort, while edits to the restored copy do not mutate the saved baseline. Django regression assertions cover cohort and single-course publication snapshots, later timetable saves retaining the snapshot, and removal of reset data from catalogue/member responses.
- Verification: `python -m compileall -q .`, `manage.py check`, `manage.py check --deploy`, `manage.py makemigrations --check --dry-run`, and `git diff --check` were run. Compile, system check, migration check, the Node snapshot harness, and three focused non-database timetable/dashboard tests pass. `check --deploy` reports five local deployment warnings (HSTS, HTTPS redirect, secure session/CSRF cookies, and `DEBUG`). The publication/state regression tests and full 307-test suite could not start because PostgreSQL is unreachable in this environment; the database connection failed before test execution. The migration check found no model changes but could not inspect consistent migration history without a database.
- Remaining risk: The app continues rendering its established interactive timetable grid; it does not reproduce Excel-only styling such as font colors, borders, or worksheet sizing. Existing tenants without a saved baseline use the legacy workbook parser once per reset. No browser or live tenant verification was available, and this work is not deployed.

# Reset the complete configured cohort instead of a stale single module (2026-12-06)

- Finding: The user screenshot showed only two `ITT 06105` sessions after Reset. Parsing the supplied `FIRST SEMESTER TEACHING TIMETABLE 20262027_21_11_2026_Updated.xlsx` confirmed `DCIT (140)` contains 6 modules and 12 timetable entries. The reset selector filtered by legacy `configured_course.code/title`, narrowing the configured cohort to the saved module. A module-only snapshot also looked valid to Reset even though it did not represent the whole class.
- Change: Reset now treats the saved cohort as the timetable identity and selects every source schedule for that cohort, regardless of legacy module code/title fields. It accepts a saved default snapshot only when it represents the cohort and contains every configured module; otherwise it reparses the source and restores the full cohort. Permanent-switch preservation now matches all saved schedules in the configured cohort.
- Files touched: `templates/timetable/_scripts.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, `selectConfiguredSchedulesForReset()` could return only the saved module. After, its regression scenario gives a module-specific legacy selection a two-module cohort, rejects an incomplete single-module snapshot, and accepts a complete cohort snapshot. The source workbook confirms DCIT has six modules and 12 entries; the exact new browser parser scenario passes against synthetic workbook data.
- Verification: The focused `test_reset_parser_keeps_source_cohorts_but_selects_saved_course`, `python -m compileall -q .`, and `git diff --check` pass. Full Django tests and owner-database publication tests remain blocked because PostgreSQL is unavailable. No live deployment/browser run was available.
- Remaining risk: A stale module code/title may remain in the owner dashboard's configuration summary until the owner republishes the cohort. Reset itself now restores all modules without requiring that save. Excel-only styling is still represented by the interactive timetable grid, and production must run the pushed branch commit for this change to apply.

# Preserve every examination timetable subject through parsing, filtering, PDFs, and publication (2027-01-01)

- Finding: Examination timetables could lose subjects or misclassify cells when source workbooks contained misspelled weekday labels, Excel date values or serials, blank continuation dates, merged cells, multi-row day blocks, shared-cohort labels, notes, multiple subjects or venues in one cell, comma-form course codes, or venue-like room names such as `CLASS 201 - CIVIL BUILDING (36)`. The founder upload accepted a workbook after only a file-signature/shape check and published it without comparing source content to extracted entries or generated PDFs. Tenant PDF generation did not verify that the rendered PDF retained every source entry. The exact `Test 2 Timetable_2026_2027_Sem 1_Final_Draft.xlsx` workbook was not available locally; the closest real 2026/2027 Test 1 workbook was copied as the regression fixture and the limitation is recorded rather than fabricating source data.
- Change: Broadened grid and row parsing without cohort-specific hardcoding: robust date parsing (ISO, DMY, month names, Excel dates/serials, weekday-label toleration including `Wednesay`), blank-date/time continuation, merged ranges, multi-row day blocks, shared-cohort/notes/course/venue cell parsing, multi-line subjects and venues, venue classification for room names, duplicate line/cell/day removal, and exact cohort isolation. Added stable entry fingerprints and an independent raw-workbook scan that compares source sections, time axes, days, cell content, markers, and duplicates against extracted data; added PDF completeness checks for rendered grid and row PDFs; added upload pre-publish GREEN/AMBER/RED validation (preview endpoint and confirmation gate for AMBER, RED rejection), transactional source replacement with storage SHA-256 verification and rollback preservation of the previous source, and tenant PDF integrity checks before caching/returning a PDF. Updated the founder upload UI with a validation summary panel and preview/confirm publish flow.
- Files touched: `mysite/exams/services.py`, `mysite/exams/views.py`, `mysite/exams/tests.py`, `mysite/exams/test_data/regression_2026_2027_sem1_test1_workbook.xlsx`, `templates/admin_only/founder_SAAS_system_control.html`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: On the real regression workbook, the parser extracts 190 course-bearing sections with 1,301 course entries across 1,710 dated day rows; validation over the full workbook is GREEN with zero issues and fingerprint `58f96b7a4bdf3c0125e262f65b841839b853fe060a4689b68eb834bffae07a3c` (8.81s without PDF rendering; approximately 52s with full PDF rendering of all 190 sections). Representative checks preserve BAE shared cohort `BAE (60), BNMAR (48)`, the misspelled `Wednesay 09/12/2026` date, multi-subject/venue cells, `ERT 06104,Analogue Electronics Design`, and `CLASS 201 - CIVIL BUILDING (36)` as a venue. A 119-subject tall cell renders across multiple pages and validates all lines plus the final day/venue. Added 20 workbook/parser/PDF regression tests plus 10 API/upload transaction tests (80 total including the 50 existing `exams` tests).
- Verification: `python -m compileall -q .`, `manage.py check --settings=mysite.settings_test`, `manage.py check --deploy --settings=mysite.settings_test` (5 local DEBUG/HTTPS warnings), `manage.py makemigrations --check --dry-run --settings=mysite.settings_test` (no changes), and `git diff --check` pass. `manage.py test exams --settings=mysite.settings_test` passes 80/80 tests with local PostgreSQL `unicott_test`. The full suite ran 337 tests with 13 unrelated failures/errors in unchanged `core`/`service` tests (database-query assertions, health/tenant middleware, and owner login/dashboard expectations); none are in changed exam code paths and the same failure class was not introduced by this diff.
- Remaining risk: The exact requested Test 2 workbook was unavailable, so its distinct layout was not executed; validate it via the new founder preview before publishing. Full PDF validation of all 190 sections takes roughly 52s synchronously on the founder upload request (Gunicorn timeout is 300s locally documented, but live Render timing was not measured). No Render/Supabase production access or deployment verification was performed; production behavior remains unverified until the branch is committed/pushed and deployed separately. Duplicate line/day removal is reported as AMBER warnings and requires explicit confirmation; ambiguous or malformed source data fails closed.

# Restore supplementary examination upload card (2027-01-01)

- Finding: The founder dashboard built examination source cards from a hardcoded `test1`/`test2`/`ue` list in both its normal and database-error fallback paths, so the already-modeled `supplementary` source had no upload card. Examination PDF generation also hardcoded labels for only the original three source types, which raised `KeyError` for supplementary row workbooks and mislabeled supplementary grid/office PDFs. Exam-PDF diagnostic middleware and error handlers only recognized `test1|test2|ue` URLs.
- Change: Derive founder dashboard exam sources and its database-error fallback from `FounderExamTimetableSource.TYPE_CHOICES`, preserving exact labels `Test 1`, `Test 2`, `UE`, and `Supplementary`. Changed the upload-card grid to four wide columns while keeping the existing two-column (`<=1100px`) and one-column (`<=600px`) responsive rules and existing upload/preview/confirm/delete workflow. Derived exam labels and accepted types in examination services from the model choices so supplementary row and grid PDFs use the Supplementary label; extended exam-PDF middleware, signal logging, and fallback handler path matching to include `supplementary`.
- Files touched: `mysite/core/views.py`, `templates/admin_only/founder_SAAS_system_control.html`, `mysite/exams/services.py`, `mysite/exams/views.py`, `mysite/exams/apps.py`, `mysite/exam_pdf_middleware.py`, `mysite/exams/tests.py`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the founder dashboard could only render three exam cards and supplementary PDF generation/labeling and diagnostic correlation were incomplete. After, dashboard and database-failure fallback contexts contain four distinct source cards including `Supplementary Timetable`, including a supplementary row with no uploaded file; preview returns GREEN without publishing, confirmed publication advances version/metadata, AMBER requires confirmation, RED is rejected while preserving the current source, lifecycle tests cover upload/replace/versioning/deletion for all four types, failed supplementary replacement rolls back and preserves the prior file, student timetable metadata exposes supplementary with versioned ETag changes, and supplementary PDF generation/endpoints/middleware diagnostics are covered. Added regression tests across `exams` and `core`, including query-count assertions for changed endpoints and existing Test 1/Test 2/UE behavior.
- Verification: `python -m compileall -q mysite templates` passed; `python manage.py check` passed; `python manage.py check --deploy` reported only the five existing local DEBUG/HTTPS warnings; `python manage.py makemigrations --check --dry-run` reported no changes; `git diff --check` passed. `manage.py test exams --settings=mysite.settings_test` passed 90/90 tests. Focused `core` tests for founder dashboard cards/fallback and timetable state/metadata passed 15/15 tests. The full suite ran 351 tests with the same 13 pre-existing failures/errors in unchanged `core`/`service` tests (query-count, health/middleware, login, and existing exam-PDF stage expectation); all new/changed tests passed.
- Remaining risk: No browser visual inspection was performed for the four-column responsive grid. Real supplementary workbook content and Render/Supabase production deployment were not tested; deploy the pushed branch separately and validate a real supplementary .xlsx through the founder preview/confirmation flow.

# Add public landing floating cart button controls (2027-01-01)

- Finding: The public landing template had no floating cart button, and the Founder Dashboard had no Pro Button controls. An uncommitted backend implementation existed in `mysite/core/views.py`, but it had no URL routes or frontend integration.
- Change: Wired public read-only and founder-only config endpoints to the existing `SystemSetting` model in the public schema. Added a responsive, accessible, no-badge cart button to the public `/system/` landing page, with fail-closed async configuration loading and effect flags. Added compact visibility, HTTPS destination, global animation, and five individual effect controls to the existing Founder Dashboard Overview page. Added focused endpoint tests including query budgets.
- Files touched: `mysite/core/views.py`, `mysite/core/urls.py`, `mysite/core/tests.py`, `templates/system_index.html`, `templates/admin_only/founder_SAAS_system_control.html`, `static/css/floating-cart.css`, `static/js/landing-cart.js`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, only backend helper/view code was present and unreachable; there was no button, founder UI, or URL wiring. After, public GET and founder GET/PUT routes are registered, the public template renders a hidden-by-default cart element that only reveals itself after a valid enabled HTTPS config response, and the Overview contains persistent backend controls. Focused tests exercise public defaults, founder persistence, unsafe URL rejection, non-founder denial, and bounded query counts.
- Remaining risk: Browser-level visual/responsive/accessibility checks and the full project test suite are still pending. No database migration or live/production data access was performed. The supplied reference's randomized dash/charge gestures are intentionally not included; enabled visual effects are the independently configurable movement, colour ring, hover, and idle treatments requested for the production control surface.
- Verification: `.venv/bin/python -m compileall -q .` passed; `manage.py check` passed; `manage.py check --deploy` reported five deployment security warnings; `makemigrations --check --dry-run` reported no changes (database consistency-history check unavailable). Django test execution was blocked because `TEST_DATABASE_URL` is unset in this environment; the isolated test settings require the local `unicott_test` PostgreSQL database and reject remote/runtime DBs. A default-system test attempt also failed at startup because Cloudinary environment credentials are not configured; no real credentials were read or changed. `git diff --check` passed. No browser device preview or production deployment was run.

# Show floating cart across tenant landing pages and refine founder controls (2027-01-01)

- Finding: `system_index.html` wrapped the cart stylesheet, markup and loader in `if not is_tenant_system`, so tenant visitors could never see the button. The Founder Pro Button panel used unstyled native checkboxes and inline layout, which looked disconnected from the control dashboard.
- Change: Load the same public-schema configuration-backed cart component on both public and tenant `system_index.html` pages. The public GET endpoint explicitly switches to the public schema, so every tenant reads the same founder-controlled setting. Redesigned the Pro Button panel with dashboard-matched cards, accessible switch controls, responsive effect tiles and clearer saved-state feedback. Added regression checks for tenant-template availability and the control styling hooks.
- Files touched: `templates/system_index.html`, `templates/admin_only/founder_SAAS_system_control.html`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, tenant pages skipped all cart HTML and assets. After, cart markup and configuration loader are unconditional; the button itself remains hidden until the public config is enabled and contains a valid HTTPS destination. No database schema change is needed because configuration remains stored as a `SystemSetting` row.
- Verification: `git diff --check` and Python compilation passed. Automated Django tests and browser visual checks remain unrun because `TEST_DATABASE_URL` and an available browser session are not configured here.
- Remaining risk: Confirm the button in a deployed tenant and public page after deploying this branch; if the Founder setting is disabled or has no valid HTTPS destination, hiding is the intended behavior. No Supabase schema change or production data access was performed.

# Match the supplied futuristic floating cart reference (2027-01-01)

- Finding: The tenant-visible cart used a simplified icon and omitted the reference's aura, charge visuals, dash trail and animation controller. The requested visual was the supplied `.fpc` component, with its numeric count badge removed.
- Change: Replaced the simplified markup with the reference `.fpc` shell, aura paths, trail, cart SVG and tooltip; ported the reference CSS skin and full WAAPI shift/charge/dash sequence; wired the founder animation, movement, colour, ring, hover and idle switches into that behavior. Removed all count/badge markup and count-based accessible labels.
- Files touched: `templates/system_index.html`, `static/css/floating-cart.css`, `static/js/landing-cart.js`, `mysite/core/tests.py`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the deployed cart had a basic blue icon and CSS-only float/glow. After, it uses the reference violet/cyan sculpted button, animated ring, aura/bolt, charge treatment, directional dash trail, shifting movement, tooltip and configured automatic themes; no `fpc__badge` exists. All animation groups remain gated by the founder's global and individual settings and reduced-motion preference.
- Verification: `.venv/bin/python -m py_compile mysite/core/tests.py`, `node --check static/js/landing-cart.js`, and `git diff --check` passed. Django tests were not run because `TEST_DATABASE_URL` is unset and the isolated test settings require the dedicated local PostgreSQL test DB. Browser visual/device checks are unavailable in this session.
- Remaining risk: WAAPI presentation and overlap with page content should be confirmed at desktop and mobile widths after deployment. No database schema or production data was changed.

# Apply Founder cart settings on already-open landing pages (2027-01-01)

- Finding: Landing pages fetched the floating-cart configuration only once at load, so a Founder save could not update or hide the button in an already-open visitor page.
- Change: Added a stable config ETag and no-cache response to the public read endpoint. Landing pages now apply live config changes through the existing `TenantLive` five-second polling path, keep the current button state through transient request failures, and reinitialize/destroy the reference animation controller when settings change. Founder saves publish a `TenantSync` resource so same-browser tabs refresh immediately; loaded Founder pages now include the existing sync script.
- Files touched: `mysite/core/views.py`, `mysite/core/tests.py`, `static/js/landing-cart.js`, `templates/admin_only/founder_SAAS_system_control.html`, `docs/REMEDIATION_LOG.md`.
- Before/after evidence: Before, the visitor script made a single fetch and never observed subsequent settings. After, it does an initial fetch, registers the shared `landing-cart-button` live resource at the timetable reader's 5-second cadence, applies changed enabled/destination/effect values without page reload, and supports an immediate local sync event after Founder save. The endpoint returns 304 with the same ETag when unchanged.
- Verification: `.venv/bin/python -m py_compile mysite/core/views.py mysite/core/tests.py`, `node --check static/js/landing-cart.js`, `git diff --check`, and `manage.py check` passed. `manage.py check --deploy` returned the five pre-existing DEBUG/HTTPS security warnings. `makemigrations --check --dry-run` reported no changes; the migration-history database check was unavailable. Django DB tests remain blocked by missing `TEST_DATABASE_URL` for the isolated local PostgreSQL test database.
- Remaining risk: Cross-device tenant pages update on the live poll cadence (up to about five seconds); same-browser public tabs refresh immediately. No schema change or production data access was performed.
