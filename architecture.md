# Proposed end-state architecture

A user-facing web app that owns the workflow end-to-end. WXO becomes one of several callable subsystems, not the central runtime.

**User journey:**
1. User logs in via the frontend.
2. User creates a **project**. A project owns a deck, optional supporting files (PDFs, images, reference docs), and a **style guideline document** — the existing [`knowledge/specs.json`](Agentic-AI-Challenge/knowledge/specs.json) (Talentia brand spec: colors, logos, fonts, min sizes) is already this document. In the end-state it becomes per-project and editable from the UI rather than a static file in the repo.
3. User uploads a `.pptx` (or generates one from a brief). The deck is split into **per-slide JSON** and stored in COS, with metadata in Postgres.
4. The deck runs through a **data pipeline** that refactors each slide JSON against the style guideline, producing styled output JSONs. Each pipeline run is a new **version**.
5. The frontend has an **embedded chat panel** with two tools that operate on the deck:
   - `refactor_all_slides(prompt)` — injects an extra instruction and reruns the pipeline over every slide.
   - `edit_slide(slide_number, prompt)` — runs the model on one slide only.

   Additional context comes in by **two paths, neither requires its own tool**:
   - **Per-turn**: user drags a PDF/doc into the chat. It arrives as a `WXOFile` on the user's message, the agent extracts relevant content and forwards it as extra guidance into the next refactor / edit call.
   - **Project-persistent**: user uploads context files via the **frontend** (not the chat) into the project's `context_files`. The pipeline runner includes them on every run automatically.
6. Every pipeline run produces a new version, stored in COS. The UI lets the user **click through versions** like git history.
7. All state is scoped **by project, by user**.

### Infrastructure diagram

```
                         ┌────────────────────────────────────┐
                         │         User Browser               │
                         └──────────────┬─────────────────────┘
                                        │
                                        ▼
                         ┌────────────────────────────────────┐
                         │  Frontend (Next.js on Code Engine) │
                         │   - login / projects / deck viewer │
                         │   - embedded chat panel  ──────────┼──────► WXO chat (iframe / SDK)
                         │   - version timeline               │
                         └──────────────┬─────────────────────┘
                                        │ HTTPS  /api/...
                                        ▼
                         ┌────────────────────────────────────┐
                         │    Backend API (Code Engine)       │
                         │   - auth, sessions                 │
                         │   - project / deck / version CRUD  │
                         │   - kicks off pipeline runs        │
                         │   - serves presigned download URLs │
                         └──────┬──────────────┬──────────────┘
                                │              │
              ┌─────────────────┘              └────────────────┐
              ▼                                                 ▼
    ┌──────────────────┐                              ┌────────────────────┐
    │ Pipeline Runner  │                              │   Postgres         │
    │  (Code Engine    │                              │  (users, projects, │
    │   job or worker) │                              │   decks, versions, │
    │                  │                              │   slide_jsonb)     │
    │  for each slide: │                              └────────────────────┘
    │  ┌────────────┐  │                                       │
    │  │ watsonx.ai │  │ ──── direct API ────► watsonx.ai Runtime
    │  │  Granite / │  │                       (Granite, Llama, Mistral,
    │  │  Llama-70B │  │                        or custom on-demand deploy)
    │  └────────────┘  │
    │      OR          │
    │  WXO Flow call   │ ──── REST API ──────► WXO Flow
    │                  │                       (with prompt injected as variable)
    └──────┬───────────┘
           │ writes versioned outputs
           ▼
    ┌──────────────────┐
    │  IBM Cloud COS   │
    │  - input .pptx   │
    │  - per-slide JSON│
    │  - style guide   │
    │  - versioned     │
    │    rendered .pptx│
    └──────────────────┘

           ┌─────────────────────────────────────────────┐
           │   WXO Agent (separate runtime)              │
           │   - tools call back into Backend API:       │
           │     refactor_all_slides / edit_slide /      │
           │     add_context                             │
           │   - sees opaque project_id + deck_id        │
           └─────────────────────────────────────────────┘
```

### Data model (Postgres)

```sql
users         (id, email, brand, created_at)
projects      (id, owner_id, name, style_guide_id, created_at)
decks         (id, project_id, source_file_url, current_version_id)
versions      (id, deck_id, parent_version_id, prompt, model, created_at)
slides        (id, version_id, slide_number, slide_jsonb)
style_guides  (id, project_id, content_jsonb)  -- shape mirrors knowledge/specs.json; editable, versioned
context_files (id, project_id, cos_url, kind)  -- PDFs etc.
```

### Pipelines

**Initial ingest pipeline** (`pptx → per-slide JSON`):
1. Frontend uploads `.pptx` to COS via presigned URL → returns `deck_id`.
2. Backend triggers the pipeline runner.
3. Runner extracts each slide using the existing Python tool (`siro_extract_pptx` logic, run as a library not a WXO tool).
4. Per-slide JSON is written to Postgres `slides` table; `version_id` = "v0 / source".

**Restyle pipeline** (`per-slide JSON + style guide → restyled JSON`):
1. For each slide, run a model call: prompt = style guide + current slide JSON + optional injected user prompt.
2. Run **in parallel** across slides — each call is small and independent.
3. Write outputs as a new `version` with all `slides` rows under it.
4. Render the new version's deck via the existing `siro_simple_render.js` and store the rendered `.pptx` in COS.

**Single-slide edit pipeline** (called by chat):
- Runs the same model call but only on slide N. Creates a new version where only that slide differs from its parent.

### watsonx.ai: what's available and what custom deploys look like

Verified live on group23's gateway:

```
watsonx/ibm/granite-4-h-small                            (long-context, IBM-native)
watsonx/meta-llama/llama-3-3-70b-instruct                (best general candidate)
watsonx/meta-llama/llama-4-maverick-17b-128e-instruct-fp8
watsonx/mistralai/mistral-medium-2505
watsonx/mistralai/mistral-small-3-1-24b-instruct-2503
watsonx/ibm/granite-3-1-8b-base                          (base, skip)
watsonx/meta-llama/llama-3-2-11b-vision-instruct         (vision, overkill)
```

Three integration paths from the pipeline runner:

1. **Direct watsonx.ai Runtime API** — what Group 28 / Zihao is using. Auth via IBM Cloud API key + `WATSONX_PROJECT_ID` + `WATSONX_URL=https://eu-de.ml.cloud.ibm.com`. Most flexibility, full control over `max_new_tokens`, parameters, parallelism. **Recommended for the pipeline runner.**
2. **Custom on-demand deployment** — for models not in the catalog or for a tuned/quantized variant with bumped output budget. Deploy in watsonx.ai Studio, point the runner at the deployment endpoint.
3. **WXO Flow API** — invoke a Flow over REST and pass the prompt + deck JSON as flow variables. Good if Talentia wants the pipeline visualized/editable in WXO's flow builder rather than as code. **Worth confirming whether arbitrary prompt strings can be injected as a flow variable at runtime** — the API exists; the parameterization details we should confirm.

### WXO's role in the end-state

Two viable patterns for the chat surface:

- **Pattern A: WXO embedded in the frontend.** Use WXO's chat widget/iframe in the frontend's chat panel. Agents have tools that call back into the Backend API by `project_id` and `deck_id`. WXO never holds deck content — only references.
- **Pattern B: Custom chat in the frontend, WXO only via Flow API.** Frontend implements its own chat UI; user prompts are converted into Flow API calls server-side. More control, more work, no WXO LLM involvement.

Pattern A keeps the existing investment in WXO agents alive. Pattern B treats WXO as a workflow engine only and uses watsonx.ai for the LLM directly. **Pattern A is the lighter migration; Pattern B is cleaner long-term.**

### Versioning + UX

Each pipeline run = new row in `versions`. The frontend renders a timeline; clicking a version loads its slides from `slides WHERE version_id = ?` and offers "View deck", "Download", "Restore", "Branch from this".

Rendered `.pptx` per version lives in COS at `cos://<bucket>/<project_id>/<deck_id>/<version_id>.pptx` with a presigned URL on demand.

### Open questions

1. Does the **WXO Flow API** accept a free-form prompt string as a runtime variable that gets passed into an LLM node?
2. What's the right pattern for embedding the WXO chat surface inside our own frontend? iframe, JS SDK, or full custom call to the agent API?
3. For the pipeline running on watsonx.ai Runtime directly: does our project have sufficient token quota for parallel per-slide calls at hackathon-demo scale (and beyond)? (Group 28 hit `403 token_quota_reached` until Lenny upgraded.)
4. Is there an officially preferred way to propagate **user identity** from WXO into a tool call so the Backend API can scope data correctly (Q4)?

### Recommendation

Build toward Pattern A in stages:

1. Provision **COS** + **Postgres** (Q3, Q4).
2. Stand up the **Backend API** on Code Engine, port the existing Python tool logic into it as libraries.
3. Build a thin **Next.js frontend** with login + project + deck viewer + version timeline.
4. Embed the existing WXO agents as the chat surface, retool them to call `/api/...` by `deck_id`.
5. Move the heavy generation into a **pipeline runner** that calls watsonx.ai Runtime directly (parallel per-slide).

This converges everything — solves Q1 (output cap), Q2 (upload limits), Q3 (file storage), Q4 (user profiles) — into one coherent system.

### Example setup (v0 — minimum viable build)

A concrete walkthrough of the smallest version of the architecture above. Everything below uses resources already in group23's IBM Cloud account, plus one new COS bucket.

**1. IBM Cloud resources to provision**

| Service | Plan | Notes |
|---|---|---|
| IBM Cloud Object Storage | Standard | New — one bucket, e.g. `talentia-decks-eu-de`. Enable lifecycle: delete versions after 90 days. |
| IBM Cloud Databases for PostgreSQL | Standard | Use existing "Databases (1+)" entry if it's already Postgres; otherwise provision new. |
| watsonx.ai Studio + Runtime | Existing | `group28-wxai`-style project. Need an IBM Cloud API key + `WATSONX_PROJECT_ID`. |
| Code Engine | Existing | Two apps: `frontend` (Next.js) + `backend-api` (Express). MCP server stays as-is for now. |

**2. Environment variables (`backend-api`)**

```bash
WATSONX_URL=https://eu-de.ml.cloud.ibm.com
WATSONX_PROJECT_ID=<from watsonx.ai Studio>
WATSONX_APIKEY=<IBM Cloud IAM API key>
WATSONX_MODEL_ID=meta-llama/llama-3-3-70b-instruct

COS_ENDPOINT=https://s3.eu-de.cloud-object-storage.appdomain.cloud
COS_BUCKET=talentia-decks-eu-de
COS_API_KEY=<IBM Cloud IAM API key>

DATABASE_URL=postgres://<user>:<pass>@<host>:<port>/<db>?sslmode=require
SESSION_SECRET=<random-32-bytes>
```

**3. Postgres schema (single migration)**

```sql
CREATE TABLE users (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  email        text UNIQUE NOT NULL,
  password_hash text NOT NULL,
  created_at   timestamptz DEFAULT now()
);

CREATE TABLE projects (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id      uuid REFERENCES users(id) ON DELETE CASCADE,
  name          text NOT NULL,
  style_guide   jsonb NOT NULL,  -- mirrors knowledge/specs.json
  created_at    timestamptz DEFAULT now()
);

CREATE TABLE decks (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  project_id  uuid REFERENCES projects(id) ON DELETE CASCADE,
  source_cos_key text,           -- original .pptx upload
  current_version_id uuid,
  created_at  timestamptz DEFAULT now()
);

CREATE TABLE versions (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  deck_id      uuid REFERENCES decks(id) ON DELETE CASCADE,
  parent_id    uuid REFERENCES versions(id),
  prompt       text,
  model        text,
  rendered_cos_key text,         -- final .pptx for this version
  created_at   timestamptz DEFAULT now()
);

CREATE TABLE slides (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  version_id  uuid REFERENCES versions(id) ON DELETE CASCADE,
  slide_number int NOT NULL,
  slide_jsonb jsonb NOT NULL
);

CREATE TABLE context_files (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  project_id  uuid REFERENCES projects(id) ON DELETE CASCADE,
  cos_key     text NOT NULL,
  kind        text  -- 'pdf', 'docx', etc.
);
```

**4. Backend API surface (Express, minimum endpoints)**

```
POST   /auth/register          → create user, set session cookie
POST   /auth/login             → set session cookie
GET    /api/projects           → list projects for current user
POST   /api/projects           → create project (with style_guide JSON)
POST   /api/projects/:id/upload-pptx
       ↳ returns presigned COS upload URL → frontend PUTs file
       ↳ on completion, frontend POSTs back to trigger ingest
POST   /api/decks/:id/refactor    { prompt, slide_number? }
       ↳ kicks off pipeline run, returns version_id
GET    /api/decks/:id/versions    → list versions
GET    /api/versions/:id          → get slides + presigned download URL
```

**5. Pipeline runner (in-process for v0)**

For the hackathon, run the pipeline inline in the backend API request handler. Promote to a separate Code Engine **job** later if it gets slow.

```js
// services/backend-api/pipeline.js (sketch)
async function refactorDeck(deckId, userPrompt) {
  const slides = await db.slides.findByDeckCurrentVersion(deckId);
  const styleGuide = await db.projects.getStyleGuide(deckId);

  // Parallel per-slide calls — bypasses the per-turn output cap entirely
  const results = await Promise.all(
    slides.map(s => callWatsonxAi({
      model: process.env.WATSONX_MODEL_ID,
      messages: [
        { role: 'system', content: buildSystemPrompt(styleGuide) },
        { role: 'user', content: `Refactor this slide: ${JSON.stringify(s.slide_jsonb)}\n\nExtra: ${userPrompt}` }
      ],
      max_new_tokens: 2000,  // small per-call, no cap pressure
    }))
  );

  const versionId = await db.versions.create({ deck_id: deckId, prompt: userPrompt });
  await db.slides.bulkInsert(versionId, results);

  // Render final .pptx via existing renderer, upload to COS
  const pptxBuffer = await renderDeck(results, styleGuide);
  const cosKey = `${deckId}/${versionId}.pptx`;
  await cos.putObject(COS_BUCKET, cosKey, pptxBuffer);
  await db.versions.setRenderedKey(versionId, cosKey);

  return versionId;
}
```

**6. WXO agent (updated YAML)**

```yaml
# agents/talentia_deck_agent.yaml
spec_version: v1
kind: native
name: talentia_deck_agent
description: Edits a Talentia deck within an active project. Operates by deck_id only.
llm: watsonx/meta-llama/llama-3-3-70b-instruct   # swap from gpt-oss-120b (Q1)
tools:
  - mcp-pptx-v2:refactor_all_slides
  - mcp-pptx-v2:edit_slide
instructions: |
  You operate on the deck identified by {{ context.deck_id }}.
  Always pass the deck_id and project_id from session context into every tool call.
  Tools to use:
  - refactor_all_slides(deck_id, project_id, prompt) — apply a styling/content change to every slide.
  - edit_slide(deck_id, project_id, slide_number, prompt) — change one slide.
  Never emit deck content yourself; the backend pipeline does the generation.
```

The MCP server's two tools become thin wrappers that POST to `/api/decks/:id/refactor` on the backend. No more in-Orchestrate JSON emission.

**7. Frontend (Next.js, minimum pages)**

```
/login
/projects                           ← list, new project
/projects/[id]                      ← deck viewer + version timeline
                                      + embedded WXO chat panel (right side)
/projects/[id]/style-guide          ← editor for the JSON style guide
```

The WXO chat embed is initialized with context vars (Q4 Option 3):

```js
WatsonxOrchestrateChat.init({
  agentId: 'talentia_deck_agent',
  context: {
    user_id: session.user.id,
    project_id: project.id,
    deck_id: project.deck.id,
  },
});
```

**8. Deploy order**

```
1. Provision COS bucket + Postgres instance
2. Apply schema migration to Postgres
3. Build & push backend-api Docker image → Container Registry → Code Engine
4. Build & push frontend Docker image → Container Registry → Code Engine
5. Update MCP server tools to call backend-api by deck_id (instead of holding files locally)
6. Update WXO agent YAML (model swap + new tool names) → orchestrate agents import
7. Smoke test: register user, create project, upload .pptx, refactor in chat, click through versions
```

**9. What this v0 explicitly does NOT do (deferred)**

- No background worker — pipeline is inline in API request (acceptable for <30 slides).
- No multi-tenant isolation beyond `owner_id` checks.
- No real auth (use simple email/password + secure cookies; defer SSO / IBM AppID).
- No version diffing UI (just "view" and "download"; defer side-by-side comparison).
- No retries / quota handling for watsonx.ai calls (add after first quota error).
- No per-slide thumbnail generation (defer; just show slide number + title in the timeline).

**10. Estimated effort**

- Backend API skeleton: 1 day
- Pipeline runner + watsonx.ai integration: 1 day
- Frontend (login + projects + deck viewer + chat embed): 1.5 days
- WXO agent rewrite + MCP tool refactor: 0.5 day
- Glue, debugging, deploy, demo prep: 1 day

**~5 days for a single developer**, parallelizable across two.
