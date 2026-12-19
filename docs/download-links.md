# HERMES — Website Download Links (Linux & Windows)

Maintained by [@anshcodes22](https://github.com/anshcodes22).

Once you push this repository to `https://github.com/anshcodes22/hermes` and publish a
release via [`.github/workflows/deploy-desktop.yml`](../.github/workflows/deploy-desktop.yml)
(push `v1.0.0` or run **Actions → Deploy Desktop (Linux & Windows) → Run workflow**),
your external website can link permanently to these URLs:

| Setup | Permanent Download URL |
|---|---|
| **Linux (x86_64 AppImage)** | `https://github.com/anshcodes22/hermes/releases/latest/download/Hermes-linux-x86_64.AppImage` |
| **Windows (x64 MSI)** | `https://github.com/anshcodes22/hermes/releases/latest/download/Hermes-windows-x64.msi` |
| **Checksums** | `https://github.com/anshcodes22/hermes/releases/latest/download/SHA256SUMS` |
| **Update Manifest (JSON)** | `https://github.com/anshcodes22/hermes/releases/latest/download/latest.json` |

## Minimal HTML Snippet for Your Website

```html
<a href="https://github.com/anshcodes22/hermes/releases/latest/download/Hermes-linux-x86_64.AppImage">
  Download HERMES for Linux (.AppImage)
</a>
<a href="https://github.com/anshcodes22/hermes/releases/latest/download/Hermes-windows-x64.msi">
  Download HERMES for Windows (.msi)
</a>
```

## Connecting the In-App Updater

The built-in updater already defaults to `anshcodes22/hermes`. You can override it in
**HERMES UI → Settings → GitHub Update Repo**, or in `~/.config/hermes/config.toml`:

```toml
update_repo = "anshcodes22/hermes"
```

Whenever you bump `version` in `pyproject.toml` and publish a new release tag on GitHub,
installed copies automatically show an **Update available** banner pointing straight to the
new release notes and installers.
