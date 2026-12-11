# Branding Your Instance

Give a Trinity instance your organisation's name, logo, favicon, accent
colour and anchor colour. No image rebuild, no proxy rewrite, no custom CSS. With nothing
configured, Trinity looks exactly as it ships.

## What you can set

| Setting | Where it shows | Limit |
|---|---|---|
| Product name | Top bar, sign-in page, public chat header, Workspace corner ("<name> Workspace"), sign-in emails | 40 characters, one line of plain text |
| Short name | Browser tab titles ("<short> — Dashboard") | 16 characters; defaults to the product name |
| Sign-in tagline | Under the name on the sign-in page | 120 characters |
| Help link | "Get help" on the sign-in page | An absolute `https://` address |
| Sign-in footer | Foot of the sign-in page | 120 characters |
| Accent colour | Buttons, links and focus rings, in light and dark themes | `#rrggbb` |
| Anchor colour | The top bar, the sign-in page background and the Dashboard's department headers, in light and dark themes | `#rrggbb` |
| Logo for light backgrounds | Top bar, sign-in page, public chat, Workspace (light theme) | PNG, WebP, JPEG or SVG, ≤ 512 KiB, ≤ 4096 px a side |
| Logo for dark backgrounds | The same places in the dark theme; falls back to the light logo | as above |
| Favicon | Browser tab icon | as above, plus ICO |

The navbar subtitle (a small line under the name, for example "with Acme") is a
separate setting in the same place.

## Option 1: Settings

Sign in as an admin, open **Settings → General → Branding**, fill in what you
need and click **Save branding**. Changes apply right away for you; other
signed-in people see them on their next page load. Upload logos and the favicon
in the same panel. **Remove** deletes an uploaded image.

## Option 2: Files, for installs managed as code

Put a `branding.json` and your image files in a directory the backend
container can read, and point `TRINITY_BRANDING_DIR` at it (a path *inside* the
container):

```json
{
  "product_name": "Acme Agents",
  "short_name": "Acme",
  "tagline": "Agents for the Acme operations team",
  "support_url": "https://help.example.com",
  "footer_text": "Operated by Acme IT",
  "accent_color": "#0b6e4f",
  "anchor_color": "#002449",
  "logo_light": "logo.svg",
  "logo_dark": "logo-white.svg",
  "favicon": "favicon.png"
}
```

Every key is optional. The asset keys name files in the same directory (just a
file name, no path). For example, mount it read-only with a
`docker-compose.override.yml`:

```yaml
services:
  backend:
    volumes:
      - ./branding:/etc/trinity/branding:ro
```

and set `TRINITY_BRANDING_DIR=/etc/trinity/branding` in `.env`, then restart the
backend. Files are re-read on every request, so later edits to them apply
without a restart.

**Which wins?** For each field, a value saved in Settings wins over the file;
clear it in Settings to fall back to the file. Settings shows when a value
comes from the files.

## Accent colour and contrast

Trinity does not paint your exact hex onto buttons. It builds a palette with
your colour's hue and saturation at the brightness of each step of the default
palette, so text on buttons and links keeps the same contrast it has by
default, in both themes. A very light or very bright pick (a pale yellow, say)
will therefore look darker on buttons than the swatch. Settings tells you which
step your colour is closest to.

## Anchor colour

The anchor is your brand's ground colour, typically a deep primary used for
headers. Unlike the accent, it is used exactly as given: the top bar, the
sign-in page background (the sign-in panel itself stays white, or dark grey in
the dark theme) and the department headers on the Dashboard grid are filled
with it, in both themes. Trinity picks the text and icon colour on it for you:
white or near-black, whichever reaches WCAG AA contrast (4.5:1) on that
colour, plus a softer secondary shade that still does. Settings previews that
choice and its contrast ratio before you save. On a dark anchor the top bar
and sign-in page show your logo for dark backgrounds in both themes.

Leave it empty and these surfaces look exactly as they ship. Typical use is a
deep colour for the anchor and a brighter one for the accent.

## Logo files

- Raster images are checked to be what they claim to be.
- SVG logos must be plain drawings. A file is **refused** (not cleaned up) if it
  has scripts, event handlers, links to other files or sites, embedded images,
  `<style>` blocks, animation elements, a DOCTYPE or entities, or backslash
  (CSS) escapes in attribute values. Most design tools
  can export a "plain" or "optimised" SVG that passes.
- Upload separate logos for light and dark backgrounds if your mark does not
  read on both. A wide wordmark is fine: it keeps its aspect ratio.

## Not covered

Fonts, custom CSS or scripts, per-user or per-agent branding, the installable
mobile admin app's manifest, and the first-run setup page (it renders before an
admin exists).

## API

- `GET /api/branding`: the branding in force (no auth; the sign-in page uses it).
- `GET /api/branding/assets/{logo_light|logo_dark|favicon}`: the images (no auth).
- `GET` / `PUT /api/settings/branding`: admin read and replace of the text fields and the accent and anchor colours.
- `PUT` / `DELETE /api/settings/branding/assets/{slot}`: admin upload (multipart field `file`) and removal.

```bash
curl -s -X PUT http://localhost:8000/api/settings/branding \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"product_name": "Acme Agents", "accent_color": "#0b6e4f", "anchor_color": "#002449"}'
curl -s -X PUT http://localhost:8000/api/settings/branding/assets/logo_light \
  -H "Authorization: Bearer $TOKEN" -F "file=@logo.svg"
```

Agent API keys cannot change branding; these routes accept people with the
admin role only. Every change is recorded in the audit log.
