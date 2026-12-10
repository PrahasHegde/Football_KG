# Deploying Football KG for free

## Vercel (recommended, free Hobby plan)

How it runs there (Vercel "services", one project and one domain; see `vercel.json`):

| Service | Root | What | Public path |
|---|---|---|---|
| `web` | `web/` | Vite build of the React UI, static on Vercel's CDN | everything except `/api/*` |
| `app` | `.` | FastAPI (`server.main:app`), 1 vCPU / 2 GB, up to 300 s per request (chat stream) | `/api/*` (full path kept) |

- The browser calls the API with relative `/api/...` URLs on the same domain, so the services need no bindings.
- `app` builds the DuckDB during the deploy (`[tool.vercel.scripts] build` in `pyproject.toml`); `excludeFiles`
  in `vercel.json` keeps build inputs (graph pickle, CSVs, web/) out of the function.
- CDN caching: big views, entity pages, search results and images are sent with `s-maxage`, so the CDN can serve
  them until the next deploy without running Python.
- No server memory needed: the quiz answer travels encrypted in its token, and the browser sends the chat
  history back with each question, so any instance can answer.

### Steps
1. Push the repo to GitHub.
2. Sign in at https://vercel.com with GitHub -> **Add New... -> Project** -> import `Football_KG`.
3. Leave Framework Preset, Root Directory (`./`), Build and Output settings on their defaults: `vercel.json`
   defines both services (the import screen may show it as a project with services).
4. Under **Environment Variables** add:
   - `GROQ_API_KEY` = your Groq key
   - `FKG_SECRET` = any long random string (signs quiz tokens; e.g. output of
     `python -c "import secrets; print(secrets.token_urlsafe(32))"`)
5. **Deploy**. The first build takes a few minutes. Every push to `main` redeploys automatically.

If the build fails, open the deployment's **Build Logs** and copy the error.

Notes:
- Hobby is for personal, non-commercial projects.
- Player photos are looked up on demand and cached per instance, so a fresh instance may show a few without a
  photo for a moment. Flags, crests and club logos come from `deploy/media_seed.sqlite` instantly.
- Changing an environment variable needs a redeploy (Deployments -> ... -> Redeploy).

## Render (free) or any Docker host

`Dockerfile` + `render.yaml` (`plan: free`): Render -> **New -> Blueprint** -> pick the repo -> paste
`GROQ_API_KEY` (and `FKG_SECRET`). The free plan has 0.1 CPU and sleeps after 15 min idle (~1 min to wake); a free
UptimeRobot check on `/api/meta` every 10 minutes keeps it awake.

## Google Cloud Run (free tier, needs a billing account)

```
gcloud run deploy football-kg --source . --region europe-west1 --allow-unauthenticated --cpu 1 --memory 1Gi --max-instances 1 --cpu-boost --timeout 300 --set-env-vars GROQ_MODEL=openai/gpt-oss-120b
```
Then add `GROQ_API_KEY` and `FKG_SECRET` under Cloud Run -> football-kg -> Edit & deploy new revision ->
Variables & secrets. Set a budget alert first (Billing -> Budgets & alerts).
