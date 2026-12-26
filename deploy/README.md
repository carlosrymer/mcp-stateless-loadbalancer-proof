# Deployment

The live site at <https://carlosrymer.github.io/mcp-stateless-loadbalancer-proof/> is built by
GitHub Pages from the **`docs/` folder on `main`**. That folder holds the built static site:
`index.html` plus a `data/` directory with a copy of the JSON artifacts from `results/`, which
stay the authoritative version.

## Publishing an update

From the repo root:

```bash
./publish-site-data.sh          # copy results/*.json into site/data/
rm -rf docs
cp -r site docs
touch docs/.nojekyll            # serve the files as they are, without Jekyll
git add -A docs
git commit -m "Publish site"
git push origin main
```

The `gh-pages` branch is left over from the first deploys. Pages doesn't build from it, so
pushing there doesn't update the site.

## Why not GitHub Actions

`github-pages-workflow.yml` in this directory is the workflow I would normally use —
`actions/configure-pages@v5` with `enablement: true`, `actions/upload-pages-artifact@v3` and
`actions/deploy-pages@v4`. It is kept here, outside `.github/workflows/`, deliberately and is
**not active**.

The credential available when I built this had `repo` scope but not `workflow` scope, so GitHub
rejects any push whose diff touches `.github/workflows/**`, and the REST API used for it sat
behind a proxy that blocks the `/repos/*/pages` endpoints. Branch-based publishing needs
neither: once Pages is set to build from `docs/` on `main`, pushing `main` is enough.

If you fork this and your token does have `workflow` scope, move the file to
`.github/workflows/deploy.yml` and delete the `docs/` folder — the workflow does the same
`results/` → `site/data/` copy at build time, which removes the duplicated artifacts.
