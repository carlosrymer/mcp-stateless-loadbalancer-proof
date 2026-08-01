# Deployment

The live site is published from the **`gh-pages`** branch, which holds the built static site
at its root: `index.html` plus a `data/` directory containing a copy of every JSON artifact
from `results/` on `main`.

- **`main`** — source, docker-compose topology, nginx config, benchmark harness, and the
  authoritative `results/*.json`.
- **`gh-pages`** — only the built site. GitHub Pages serves it at
  <https://carlosrymer.github.io/mcp-stateless-loadbalancer-proof/>.

## Publishing an update

```bash
./publish-site-data.sh          # copy results/*.json into site/data/
git worktree add --detach /tmp/ghp
cd /tmp/ghp
git checkout --orphan gh-pages
git rm -rf --cached . && rm -rf ./*
cp -r /path/to/repo/site/. .
touch .nojekyll
git add -A && git commit -m "Publish site" && git push -f origin gh-pages
```

## Why not GitHub Actions

`github-pages-workflow.yml` in this directory is the workflow I would normally use —
`actions/configure-pages@v5` with `enablement: true`, `actions/upload-pages-artifact@v3` and
`actions/deploy-pages@v4`. It is kept here, outside `.github/workflows/`, deliberately and is
**not active**.

The credential available when I built this had `repo` scope but not `workflow` scope, so GitHub
rejects any push whose diff touches `.github/workflows/**`, and the REST API used for it sat
behind a proxy that blocks the `/repos/*/pages` endpoints. Branch-based publishing needs
neither: pushing a `gh-pages` branch is enough for GitHub to serve it.

If you fork this and your token does have `workflow` scope, move the file to
`.github/workflows/deploy.yml` and delete the `gh-pages` branch — the workflow does the same
`results/` → `site/data/` copy at build time, which removes the duplicated artifacts.
