# The supervisor UI's front end

React, TypeScript and Vite. `t2pbi ui` serves the built files from `ui/dist` and the JSON API
they call (`src/t2pbi/ui/server.py`).

```powershell
cd ui
npm ci            # once, and after package-lock.json changes
npm run build     # type-check, then build into ui/dist
```

While working on it: run `t2pbi ui --no-browser` (the API, on :8765), then `npm run dev` here and
open http://127.0.0.1:5173. Vite passes `/api` to the server.

The display logic lives in Python (`t2pbi.ui.runs`), where pytest covers it; the front end shows
what the API returns. `src/api.ts` mirrors the API's views by hand: change both together.
