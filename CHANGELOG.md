# Changelog
## Unreleased

- `init` and `init --github` write a `.gitignore` that also covers the token files of the community and
  portability apps, the call counter (`.community-quota.*`) and `dma-data/`. The list is built from the
  default file names in the configuration. `init` never overwrites, so a folder made with 0.14.0 or earlier
  keeps its old `.gitignore`: add `.linkedin-community-tokens.json`, `.linkedin-portability-tokens.json`,
  `.community-quota.*` and `dma-data/` to it yourself. The repository's own `.gitignore` now covers the
  community token file too.
- README: what does not run in GitHub Actions, `format: image` for an image, a delayed comment needs a job
  that runs `publish --post`, the analytics scopes, the day counter only counts, exit codes of `publish`,
  `measure` and `status --fail-days`, `scheduled_comments` in `precheck --json`, and the other config keys.

## 0.14.0

- A day counter for every call with the community token, per UTC date and per kind (`[quota]` in the config); `quota --json`: today's count and what is left besides placing. No network.
